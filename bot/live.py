"""Live execution for one desk (LIVE_DESKS, lab-4 by default) with real SOL, through Jupiter Ultra.

Order states:  intent -> quoted -> signed -> sent -> landed | failed | expired;  landed -> reconciled;
expired -> landed | failed once the chain has answered. Before any retry after a timeout the signature is looked up
on chain, and a retry re-sends the SAME signed transaction, so a buy can never land twice.

Fills are reconciled from what the transaction really did to the wallet (SOL and token balance changes), linked to
the paper trade (paper_trade_id) for the Live vs paper panel. Buys: one re-quote, skipped if the price moved more than
LIVE_MAX_PRICE_MOVE from the signal. Sells: slippage caps 15/25/40%, then halves, then "stuck" (phone alert) and
retried every LIVE_STUCK_RETRY_S. After a full sell the empty token account is closed to get its rent back.

Limits against the real wallet: LIVE_TRADE_SOL per buy, LIVE_MAX_OPEN open, LIVE_FEE_RESERVE_SOL kept for fees,
LIVE_DAILY_LOSS_SOL a day, and a hard stop (latched until re-armed) when the wallet's value falls under
LIVE_HARD_STOP_WALLET_SOL. The key lives in the macOS Keychain and only bot/signer.py reads it.
"""
import logging
import time

import httpx

from . import config, db, jup_ultra, quotes, signer, solana_rpc, watch
from .executor import _beat, _event, _kv, _midnight, _set_kv, create_order, transition

log = logging.getLogger("live")

LAMPORTS = 1_000_000_000
TOKEN_ACCOUNT_RENT = 0.00204  # SOL a new token account locks up; given back when it is closed
OPEN_STATES = ("signed", "sent", "landed", "expired", "reconciled")  # a buy in one of these may hold coins


NOTIFY_ON = False  # the running executor turns phone alerts on; tests and one-off commands never send any
_alert_q = []
_alert_thread = None


def _alert_worker():
    from .alerts import Push
    push = Push()
    while True:
        if not _alert_q:
            time.sleep(0.5)
            continue
        title, body, prio, tags = _alert_q.pop(0)
        try:
            push.send(title, body, tags=tags, priority=prio)
        except Exception:
            log.exception("alert failed")


def notify(title, body, priority=4, tags="moneybag"):
    """Phone alert through the bot's ntfy channel, sent from a background thread (never delays a trade)."""
    global _alert_thread
    if not NOTIFY_ON:
        return
    _alert_q.append((title, body, priority, tags))
    if _alert_thread is None:
        import threading
        _alert_thread = threading.Thread(target=_alert_worker, daemon=True)
        _alert_thread.start()


def _push_alert(title, body):
    notify(title, body, priority=5, tags="warning")


# ---------------- the live account ----------------
def positions(conn):
    """Live buys that may still hold coins (no final sell yet)."""
    return [dict(r) for r in conn.execute(
        "SELECT b.* FROM orders b WHERE b.side='buy' AND b.mode='live' AND b.state IN (%s) AND NOT EXISTS "
        "(SELECT 1 FROM orders s WHERE s.side='sell' AND s.mode='live' AND s.paper_trade_id=b.paper_trade_id "
        "AND s.pnl_sol IS NOT NULL)" % ",".join("?" * len(OPEN_STATES)), OPEN_STATES)]


def book(conn, balance_sol=None, now=None):
    now = now or time.time()
    ps = positions(conn)
    cost = sum((int(p["real_in_raw"]) / LAMPORTS) if p["real_in_raw"] else (p["size_sol"] or 0) for p in ps)
    realized = conn.execute("SELECT COALESCE(SUM(pnl_sol), 0) FROM orders WHERE side='sell' AND mode='live' "
                            "AND pnl_sol IS NOT NULL").fetchone()[0]
    day = conn.execute("SELECT COALESCE(SUM(pnl_sol), 0) FROM orders WHERE side='sell' AND mode='live' "
                       "AND pnl_sol IS NOT NULL AND ts_done>=?", (_midnight(now),)).fetchone()[0]
    pending = sum((p["size_sol"] or 0) for p in ps if p["state"] in ("intent", "quoted", "signed", "sent", "expired"))
    return {"open": len(ps), "cost": cost, "realized": realized, "day_pnl": day, "sol": balance_sol, "pending": pending,
            "value": None if balance_sol is None else balance_sol + cost}


def hard_stop(conn):
    return _kv(conn, "live_hard_stop", None)


def rearm(conn):
    conn.execute("DELETE FROM kv WHERE key='live_hard_stop'")
    _event(conn, "executor", "live", "live hard stop re-armed by hand")


def halt_reasons(conn, b, now=None):
    """Live-only reasons to refuse new entries (the shared ones, like the kill switch, are checked by the caller)."""
    out = []
    hs = hard_stop(conn)
    if not hs and b["value"] is not None and b["value"] < config.LIVE_HARD_STOP_WALLET_SOL:
        hs = {"ts": now or time.time(), "why": f"wallet value {b['value']:.4f} SOL under {config.LIVE_HARD_STOP_WALLET_SOL:g}"}
        _set_kv(conn, "live_hard_stop", hs)
        _event(conn, "executor", "halt", f"LIVE HARD STOP: {hs['why']}. Live buying is off until you re-arm it "
                                               "(python -m bot.executor --rearm).")
        _push_alert("Live hard stop", f"{hs['why']}. Live buying stopped until re-armed.")
    if hs:
        out.append(f"live hard stop: {hs['why']} (re-arm: python -m bot.executor --rearm)")
    if config.LIVE_DAILY_LOSS_SOL and b["day_pnl"] <= -config.LIVE_DAILY_LOSS_SOL:
        out.append(f"live daily loss limit: {b['day_pnl']:+.4f} SOL today (limit -{config.LIVE_DAILY_LOSS_SOL:g})")
        day = time.strftime("%Y-%m-%d", time.localtime(now or time.time()))
        if _kv(conn, "live_dayloss_alerted") != day:
            _set_kv(conn, "live_dayloss_alerted", day)
            _push_alert("Live daily loss limit hit", f"{b['day_pnl']:+.4f} SOL today. No more live buys until midnight.")
    if b["sol"] is None:
        out.append("live wallet balance unknown (RPC)")
    return out


def liq_floor(conn, desk, mint, at=None):
    """Why this desk may not buy this coin live because its pool is too thin (None = fine / no floor for the desk)."""
    floor = config.LIVE_MIN_LIQ_USD.get(desk)
    if not floor:
        return None
    r = conn.execute("SELECT liquidity_usd FROM snapshots WHERE mint=? AND ts<=? AND liquidity_usd>0 ORDER BY ts DESC "
                     "LIMIT 1", (mint, (at or time.time()) + 5)).fetchone()
    liq = r[0] if r else None
    if liq is None or liq < floor:
        return f"live liquidity floor: pool {'unknown' if liq is None else f'${liq:,.0f}'} < ${floor:,.0f}"
    return None


def entry_limit(b):
    if b["open"] >= config.LIVE_MAX_OPEN:
        return f"max open live positions ({b['open']}/{config.LIVE_MAX_OPEN})"
    need = config.LIVE_TRADE_SOL + TOKEN_ACCOUNT_RENT + 0.001 + config.LIVE_FEE_RESERVE_SOL
    avail = None if b["sol"] is None else b["sol"] - b.get("pending", 0)  # cached balance minus buys still in flight
    if avail is not None and avail < need:
        return f"fee reserve: wallet {avail:.4f} SOL free, a buy needs {need:.4f} (trade + rent + fees + reserve)"
    if avail is not None and avail - config.LIVE_TRADE_SOL < config.LIVE_HARD_STOP_WALLET_SOL + config.LIVE_FEE_RESERVE_SOL:
        return (f"wallet {avail:.4f} SOL free: after this buy it would sit under the hard stop + fee reserve "
                f"({config.LIVE_HARD_STOP_WALLET_SOL:g} + {config.LIVE_FEE_RESERVE_SOL:g})")
    return None


# ---------------- the executor ----------------
class LiveExecutor:
    """Signs with the Keychain wallet and lands through Jupiter Ultra. Every dependency can be swapped for tests."""
    mode = "live"

    def __init__(self, http=None, rpc=None, ultra=None, sign=None, build=None, pub=None, sleep=time.sleep, alert=None,
                 quote_fn=None):
        self.http = http or httpx.Client(headers={"user-agent": config.USER_AGENT})
        self.rpc = rpc or solana_rpc.RPC(httpx.Client(timeout=15))
        self.ultra = ultra or jup_ultra
        self.sign = sign or signer.sign_b64
        self.build = build or signer.build_signed
        self.pub = pub or signer.pubkey()  # raises when there is no wallet in the Keychain
        self.sleep = sleep
        self.alert = alert or _push_alert
        self.alert_info = (lambda title, body: alert(title, body)) if alert else (lambda title, body: notify(title, body))
        self._bal = (0.0, None)
        self._bal_next = self._bal_retry = 0.0
        self._bal_fail = 0
        self.quote_fn = quote_fn or (lambda inp, out, amt: quotes.quote(self.http, inp, out, amt, config.LIVE_SLIPPAGE_BPS))
        self.watched = {}  # buy order id -> last watch time

    def balance(self, max_age=None, force=False):
        """Wallet SOL, cached: read from the RPC every BAL_REFRESH_S (or sooner after a fill); a failed read (e.g. a 429)
        keeps the last good value and backs off 5, 10, 20 ... 120 s. Returns None only when the last good read is older
        than BAL_MAX_STALE_S. (max_age is ignored: kept for old callers.)"""
        now = time.time()
        if (force or now >= self._bal_next) and now >= self._bal_retry:
            try:
                v = self.rpc.balance(self.pub) / LAMPORTS
                self._bal = (now, v)
                self._bal_fail, self._bal_next = 0, now + config.BAL_REFRESH_S
            except Exception as e:
                self._bal_fail += 1
                self._bal_retry = now + min(120.0, 5.0 * 2 ** (self._bal_fail - 1))
                log.warning("balance read failed (%d in a row, next try in %.0f s): %s", self._bal_fail,
                            self._bal_retry - now, str(e)[:120])
        ts, v = self._bal
        if v is None or now - ts > config.BAL_MAX_STALE_S:
            return None
        return v

    def bal_age(self):
        return time.time() - self._bal[0] if self._bal[1] is not None else None

    def apply_fill(self, sol_delta_lamports, ts_sent):
        """A reconciled fill changed the wallet: fold it into the cached balance if the cache predates the transaction,
        and re-read the real balance on the next pass."""
        ts, v = self._bal
        if v is not None and ts_sent and ts < ts_sent:
            self._bal = (ts, v + sol_delta_lamports / LAMPORTS)
        self._bal_next = 0.0

    def holdings(self, max_age=30.0):
        """{mint: {"amount", "decimals"}} of the wallet's tokens with a balance (cached; None if unknown)."""
        if time.time() - getattr(self, "_hold", (0, None))[0] < max_age:
            return self._hold[1]
        try:
            v = {m: {"amount": h["amount"], "decimals": h["decimals"]}
                 for m, h in self.rpc.token_balances(self.pub).items() if h["amount"] > 0}
        except Exception:
            v = None
        self._hold = (time.time(), v)
        return v

    def _chain(self, sig):
        try:
            return self.rpc.sig_status(sig)
        except Exception:
            log.exception("signature status")
            return None

    # one swap: quoted -> signed -> sent -> landed | failed | expired
    def send(self, conn, oid, d):
        transition(conn, oid, "quoted", request_id=d.get("requestId"), quoted_out=str(d.get("outAmount")),
                   price_impact=quotes.impact(d), router=quotes.router(d) or d.get("router"),
                   slippage_bps=d.get("slippageBps"))
        try:
            signed, sig = self.sign(d["transaction"])
        except Exception as e:
            transition(conn, oid, "failed", error=f"signing failed: {type(e).__name__}")
            return "failed"
        transition(conn, oid, "signed", signature=sig)
        transition(conn, oid, "sent", tries=0, ts_sent=time.time())
        conn.commit()
        for i in range(3):
            r = self.ultra.execute(self.http, signed, d["requestId"])
            conn.execute("UPDATE orders SET tries=?, status_code=? WHERE id=?", (i + 1, str(r.get("code")), oid))
            if r["status"] == "Success":
                transition(conn, oid, "landed", ts_landed=time.time())
                return "landed"
            st = self._chain(sig)  # whatever execute said, the chain decides (never buy twice)
            if st and st["confirmed"]:
                if st["err"]:
                    transition(conn, oid, "failed", error=f"landed with an error: {st['err']}")
                    return "failed"
                transition(conn, oid, "landed", ts_landed=time.time())
                return "landed"
            if r["status"] == "Failed":
                transition(conn, oid, "failed", error=r["error"])
                return "failed"
            self.sleep(2 * (i + 1))  # timeout / HTTP error: the same signed transaction is sent again
        transition(conn, oid, "expired", error="no answer from Jupiter and not on chain yet")
        return "expired"

    def reconcile(self, conn, oid):
        """landed -> reconciled from the real balance changes; expired -> landed/failed once the chain knows.
        -> True when the order reached a final state."""
        o = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if o["state"] in ("expired", "sent"):
            st = self._chain(o["signature"])
            if st and st["confirmed"] and not st["err"]:
                transition(conn, oid, "landed", ts_landed=time.time())
            elif st and st["confirmed"]:
                transition(conn, oid, "failed", error=f"landed with an error: {st['err']}")
                return True
            elif time.time() - (o["ts_quoted"] or 0) > 150:  # the blockhash is long gone: it can never land now
                transition(conn, oid, "failed", error="expired: never landed")
                return True
            else:
                return False
            o = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if o["state"] != "landed":
            return o["state"] in ("reconciled", "failed")
        try:
            d = self.rpc.tx_deltas(o["signature"], self.pub)
        except Exception:
            log.exception("tx deltas")
            d = None
        if not d:
            return False
        tok = d["tokens"].get(o["mint"], 0)
        f = {"sol_delta": d["sol"], "net_fee": d["fee"], "fee_sol": d["fee"] / LAMPORTS}
        if o["side"] == "buy":
            f.update(real_in_raw=str(-d["sol"]), real_out_raw=str(tok))
            t = conn.execute("SELECT * FROM trades WHERE id=?", (o["paper_trade_id"],)).fetchone() if o["paper_trade_id"] else None
            # the price paid is the swap input (exact-in), not the SOL change, which also holds the new token
            # account's rent (refunded when the account is closed after the sell) and the network fee
            spent = int(o["amount_raw"]) if o["amount_raw"] else -d["sol"]
            if t and t["qty_raw"] and int(t["qty_raw"]) > 0 and tok > 0 and spent > 0:
                paper_px, live_px = t["size_sol"] / int(t["qty_raw"]), (spent / LAMPORTS) / tok
                f["gap_bps"] = (paper_px / live_px - 1) * 1e4
        else:
            f.update(real_in_raw=str(-tok), real_out_raw=str(d["sol"]), out_sol=d["sol"] / LAMPORTS)
        transition(conn, oid, "reconciled", **f)
        self.apply_fill(d["sol"], o["ts_sent"] or o["ts_intent"])
        if o["side"] == "sell" and o["paper_trade_id"]:
            self.finish_if_sold(conn, oid)
        return True

    def held(self, mint):
        try:
            return self.rpc.token_balances(self.pub).get(mint)
        except Exception:
            log.exception("token balances")
            return None

    def finish_if_sold(self, conn, oid, force=False):
        """All coins of this position gone: close the token account (rent back) and book the round trip's real P/L."""
        o = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        h = self.held(o["mint"])
        if h is None and not force:
            return False
        if h and h["amount"] > 0:
            return False
        rent = self.close_account(o["mint"], h) if h else 0
        tot = conn.execute("SELECT COALESCE(SUM(sol_delta), 0) FROM orders WHERE paper_trade_id=? AND mode='live' "
                           "AND state='reconciled'", (o["paper_trade_id"],)).fetchone()[0]
        pnl = (tot + rent) / LAMPORTS
        t = conn.execute("SELECT pnl_sol, size_sol FROM trades WHERE id=?", (o["paper_trade_id"],)).fetchone()
        paper_ret = t[0] / t[1] if t and t[0] is not None and t[1] else None
        conn.execute("UPDATE orders SET pnl_sol=?, paper_ret=?, note=TRIM(COALESCE(note,'') || ?) WHERE id=?",
                     (pnl, paper_ret, f" round trip {pnl:+.5f} SOL" + (f", rent back {rent / LAMPORTS:.5f}" if rent else ""), oid))
        self.alert_info(f"Live SELL {o['symbol']} {pnl:+.4f} SOL", f"{o['strategy']} closed {o['symbol']}: {pnl:+.5f} SOL real"
                        + (f" (paper {100 * paper_ret:+.1f}%)" if paper_ret is not None else "")
                        + (f" · {o['trigger']}" if o["trigger"] else ""))
        _event(conn, "executor", "live", f"LIVE {o['strategy']} {o['symbol']} round trip closed: {pnl:+.5f} SOL real"
                     + (f" (paper {100 * paper_ret:+.1f}%)" if paper_ret is not None else ""), o["mint"])
        return True

    def close_account(self, mint, h):
        """Close an empty token account. -> lamports given back (0 if it could not be closed)."""
        from solders.instruction import AccountMeta, Instruction
        from solders.pubkey import Pubkey
        try:
            me = Pubkey.from_string(self.pub)
            ix = Instruction(Pubkey.from_string(h["program"]), bytes([9]),  # spl-token CloseAccount
                             [AccountMeta(Pubkey.from_string(h["account"]), False, True), AccountMeta(me, False, True),
                              AccountMeta(me, True, False)])
            tx, sig = self.build([ix], self.rpc.latest_blockhash())
            self.rpc.send(tx)
            for _ in range(10):
                self.sleep(2)
                st = self._chain(sig)
                if st and st["confirmed"]:
                    if st["err"]:
                        return 0
                    d = self.rpc.tx_deltas(sig, self.pub)
                    return d["sol"] if d else 0
        except Exception:
            log.exception("close token account")
        return 0

    def buy(self, conn, trade, oid):
        lam = int(config.LIVE_TRADE_SOL * LAMPORTS)
        d = moved = None
        for _ in range(2):  # one re-quote when the price moved
            r = self.ultra.order(self.http, quotes.SOL_MINT, trade["mint"], lam, self.pub, config.LIVE_SLIPPAGE_BPS)
            if not r["ok"]:
                transition(conn, oid, "failed", error=r["error"])
                return False
            moved = self.moved(trade, lam, r["data"])
            if moved is None or moved <= config.LIVE_MAX_PRICE_MOVE:
                d = r["data"]
                break
        if d is None:
            transition(conn, oid, "refused", error=f"price moved {100 * moved:.1f}% from the signal "
                                                   f"(> {100 * config.LIVE_MAX_PRICE_MOVE:.0f}%), after a re-quote")
            return False
        if config.ENTRY_CHECK:  # sell-back check on what this very order would give us (no extra buy quote)
            ok_e, why_e, info = watch.entry_check(trade["mint"], config.LIVE_TRADE_SOL, self.quote_fn,
                                                  buy_quote={"status": "ok", "data": d})
            if not ok_e:
                transition(conn, oid, "refused", error=f"entry check: {why_e}")
                return False
            if info.get("roundtrip") is not None:
                conn.execute("UPDATE orders SET note=? WHERE id=?", (f"sell-back {100 * info['roundtrip']:+.1f}%, impact "
                             f"{100 * info['sell_impact']:.1f}%", oid))
        res = self.send(conn, oid, d)
        if res == "landed":
            self.reconcile(conn, oid)
        return res == "landed"

    @staticmethod
    def moved(trade, lam, d):
        """How much worse the live quote is than the signal: the paper fill's coins per SOL (fraction, + = worse)."""
        qty = trade["qty_raw"] if "qty_raw" in trade.keys() else None
        if qty and int(qty) > 0 and trade["size_sol"]:
            paper_rate = int(qty) / (trade["size_sol"] * LAMPORTS)
            return 1 - (int(d["outAmount"]) / lam) / paper_rate
        return quotes.impact(d)

    def sell(self, conn, trade, entry, oid, tries=1):
        """tries = failed sells in a row + 1. 1-3: everything at 15/25/40% slippage; 4-5: half at 40%;
        6+: stuck, alert once, everything at 40% every LIVE_STUCK_RETRY_S."""
        h = self.held(trade["mint"])
        if h is None:
            transition(conn, oid, "failed", error="could not read the wallet's coins (RPC)")
            return False
        if h["amount"] <= 0:
            transition(conn, oid, "failed", error="no coins left to sell")
            self.finish_if_sold(conn, oid, force=True)
            return True
        lad = config.LIVE_SELL_SLIPPAGE
        if tries <= len(lad):
            slip, amt = lad[tries - 1], h["amount"]
        elif tries <= len(lad) + 2:
            slip, amt = lad[-1], max(1, h["amount"] // 2)
        else:
            slip, amt = lad[-1], h["amount"]
            if tries == len(lad) + 3:
                msg = f"{trade['symbol']} ({trade['strategy']}) would not sell after {tries - 1} tries; retrying every " \
                      f"{config.LIVE_STUCK_RETRY_S:g}s"
                _event(conn, "executor", "alert", "LIVE SELL STUCK: " + msg, trade["mint"])
                self.alert("Live sell stuck", msg)
        conn.execute("UPDATE orders SET amount_raw=?, note=? WHERE id=?",
                     (str(amt), "stuck" if tries > len(lad) + 2 else ("half" if amt < h["amount"] else None), oid))
        r = self.ultra.order(self.http, trade["mint"], quotes.SOL_MINT, amt, self.pub, slip)
        if not r["ok"]:
            transition(conn, oid, "failed", error=r["error"])
            return False
        res = self.send(conn, oid, r["data"])
        if res == "landed":
            self.reconcile(conn, oid)
        return res == "landed"


def failed_in_a_row(conn, trade_id):
    n = 0
    for (st,) in conn.execute("SELECT state FROM orders WHERE paper_trade_id=? AND side='sell' AND mode='live' "
                              "ORDER BY id DESC", (trade_id,)):
        if st in ("failed", "expired"):
            n += 1
        else:
            break
    return n


def run(conn, lx, st_common, live_desks, now=None):
    """One live pass: settle open orders, sell what paper sold (or everything on flatten), buy new paper entries.
    -> counts. lx may be None (no wallet): then live entries are refused and sells wait, with an alert."""
    from .executor import ENTRY_MAX_AGE_S
    now = now or time.time()
    out = {"live_entries": 0, "live_exits": 0, "live_refused": 0, "live_failed": 0}
    if lx is None:
        for name, m in live_desks.items():
            for t in conn.execute("SELECT * FROM trades t WHERE t.strategy=? AND t.entry_ts>=? AND t.entry_ts>=? AND NOT EXISTS "
                                  "(SELECT 1 FROM orders o WHERE o.paper_trade_id=t.id AND o.side='buy')",
                                  (name, m["ts"], now - ENTRY_MAX_AGE_S)).fetchall():
                oid = create_order(conn, strategy=name, mint=t["mint"], symbol=t["symbol"], side="buy", mode="live",
                                   size_sol=config.LIVE_TRADE_SOL, paper_trade_id=t["id"])
                transition(conn, oid, "refused", error="no live wallet available")
                out["live_refused"] += 1
        return out, None
    # 1. settle anything left in flight (a crash, or an expired send)
    # (a 'sent' order older than 20 s was left behind by an interrupted pass: ask the chain what happened to it)
    for (oid,) in conn.execute("SELECT id FROM orders WHERE mode='live' AND (state IN ('landed','expired') OR "
                               "(state='sent' AND COALESCE(ts_sent, ts_intent) < ?))", (now - 20,)).fetchall():
        lx.reconcile(conn, oid)
    for (oid,) in conn.execute("SELECT s.id FROM orders s WHERE s.mode='live' AND s.side='sell' AND s.state='reconciled' "
                               "AND s.pnl_sol IS NULL AND s.id=(SELECT MAX(id) FROM orders x WHERE x.paper_trade_id=s.paper_trade_id "
                               "AND x.side='sell')").fetchall():
        lx.finish_if_sold(conn, oid)
    conn.commit()
    # 2. exits: paper closed (or flatten asked): sell everything this position holds
    flat = _kv(conn, "live_flatten_pending", None)
    from . import migrate
    sell_d = migrate.sell_desks(conn)  # desks withdrawn with "sell now": only their positions
    for p in positions(conn):
        if p["state"] != "reconciled":
            continue
        t = conn.execute("SELECT * FROM trades WHERE id=?", (p["paper_trade_id"],)).fetchone()
        if not t:
            continue
        trig = p.get("trigger")
        if not trig and t["strategy"] in sell_d:
            trig = sell_d[t["strategy"]].get("why") or "withdrawn: sell now"
        if t["status"] != "closed" and not flat and not trig and config.WATCH_ON \
                and now - lx.watched.get(p["id"], 0) >= config.WATCH_EVERY:
            lx.watched[p["id"]] = now
            cost = int(p["real_in_raw"]) / LAMPORTS if p["real_in_raw"] else p["size_sol"]
            from . import executor as _ex
            trig, info = watch.exit_trigger(conn, t, cost, p["real_out_raw"], lx.quote_fn, p["ts_landed"] or p["ts_done"],
                                            bg=_ex.WATCH_BG, key=("l", p["id"]))
            if trig:
                conn.execute("UPDATE orders SET trigger=? WHERE id=?", (trig, p["id"]))
                _event(conn, "executor", "live", f"LIVE exit trigger on {t['symbol']} ({t['strategy']}): {trig}", t["mint"])
                conn.commit()
        if t["status"] != "closed" and not flat and not trig:
            continue
        busy = conn.execute("SELECT 1 FROM orders WHERE paper_trade_id=? AND side='sell' AND mode='live' "
                            "AND state IN ('intent','quoted','signed','sent','landed','expired')", (t["id"],)).fetchone()
        if busy:
            continue
        n = failed_in_a_row(conn, t["id"])
        last = conn.execute("SELECT MAX(COALESCE(ts_done, ts_intent)) FROM orders WHERE paper_trade_id=? AND side='sell' "
                            "AND mode='live'", (t["id"],)).fetchone()[0] or 0
        wait = config.LIVE_STUCK_RETRY_S if n >= len(config.LIVE_SELL_SLIPPAGE) + 2 else (5.0 if n else 0.0)
        if now - last < wait:
            continue
        why_sell = "flatten" if flat else (trig if t["status"] != "closed" else f"paper exit: {t['exit_reason'] or '?'}")
        oid = create_order(conn, strategy=t["strategy"], mint=t["mint"], symbol=t["symbol"], side="sell", mode="live",
                           size_sol=p["size_sol"], paper_fill=t["exit_price"], paper_trade_id=t["id"], trigger=why_sell)
        conn.commit()
        ok = lx.sell(conn, t, p, oid, tries=n + 1)
        o = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if ok:
            out["live_exits"] += 1
            _event(conn, "executor", "live", f"LIVE SELL {t['symbol']} ({t['strategy']}, {why_sell}): landed {o['signature']}",
                   t["mint"])
        else:
            out["live_failed"] += 1
            _event(conn, "executor", "live", f"LIVE SELL {t['symbol']} failed (try {n + 1}): {o['error']}", t["mint"])
        conn.commit()
    for name in list(sell_d):
        if not any(p["strategy"] == name for p in positions(conn)):
            migrate.clear_sold(conn, name)
            _event(conn, "executor", "migrate", f"{name}: withdraw-and-sell done, no live positions left")
    if flat and not any(p["state"] == "reconciled" for p in positions(conn)):
        conn.execute("DELETE FROM kv WHERE key='live_flatten_pending'")
        _event(conn, "executor", "flatten", "LIVE flatten done: no live positions left")
    # 3. entries
    b = book(conn, lx.balance(), now)
    reasons = list(st_common) + halt_reasons(conn, b, now)
    for name, m in live_desks.items():
        rows = conn.execute(
            "SELECT * FROM trades t WHERE t.strategy=? AND t.entry_ts>=? AND t.entry_ts>=? AND COALESCE(t.side,'long')='long' "
            "AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.paper_trade_id=t.id AND o.side='buy') ORDER BY t.entry_ts",
            (name, m["ts"], now - 60)).fetchall()  # live: only fresh signals (a minute at most)
        for t in rows:
            oid = create_order(conn, strategy=name, mint=t["mint"], symbol=t["symbol"], side="buy", mode="live",
                               size_sol=config.LIVE_TRADE_SOL, amount_raw=str(int(config.LIVE_TRADE_SOL * LAMPORTS)),
                               paper_fill=t["entry_price"], paper_trade_id=t["id"])
            why = "; ".join(reasons) if reasons else (liq_floor(conn, name, t["mint"], t["entry_ts"])
                                                       or entry_limit(book(conn, lx.balance(), now)))
            if why:
                transition(conn, oid, "refused", error=why)
                out["live_refused"] += 1
                _event(conn, "executor", "refused", f"LIVE {name} BUY {t['symbol']} refused: {why}", t["mint"])
                conn.commit()
                continue
            conn.commit()
            ok = lx.buy(conn, t, oid)
            conn.execute("UPDATE orders SET lat_s=COALESCE(ts_sent, ts_done) - ? WHERE id=?", (t["entry_ts"], oid))
            o = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            if ok:
                out["live_entries"] += 1
                lx.alert_info(f"Live BUY {t['symbol']}", f"{name} bought {config.LIVE_TRADE_SOL:g} SOL of {t['symbol']}"
                              + (f", {o['gap_bps']:+.0f} bps vs paper" if o["gap_bps"] is not None else ""))
                _event(conn, "executor", "live", f"LIVE BUY {config.LIVE_TRADE_SOL:g} SOL of {t['symbol']} ({name}): "
                             f"landed {o['signature']}" + (f", vs paper {o['gap_bps']:+.0f} bps" if o["gap_bps"] is not None else ""),
                             t["mint"])
            else:
                out["live_failed" if o["state"] != "refused" else "live_refused"] += 1
                _event(conn, "executor", "live", f"LIVE BUY {t['symbol']} ({name}) {o['state']}: {o['error']}", t["mint"])
            conn.commit()
    b = book(conn, lx.balance(), now)
    state = {"ts": now, "address": lx.pub, "desks": sorted(live_desks), **b, "hard_stop": hard_stop(conn),
             "rpc": lx.rpc.health() if hasattr(lx.rpc, "health") else None,
             "tokens": lx.holdings(),
             "reasons": list(st_common) + halt_reasons(conn, b, now)}
    _set_kv(conn, "live_state", state)
    return out, state
