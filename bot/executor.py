"""Execution layer (memecoins): turns paper trades into orders, per strategy, in one of three modes.

  paper   (default) the paper trader's fills are the whole story; no orders are recorded
  dryrun  for every paper entry/exit of the desk, ask Jupiter for a real quote at live size (quote only: no taker,
          no wallet, no transaction, nothing is signed or sent) and account for it as if it were live, under the
          live risk limits. Shows how far paper fills are from what the market would really give.
  live    real SOL through Jupiter Ultra, signed with the Keychain wallet (bot/live.py). Only desks scoring >= MIGRATE_MIN_SCORE (bot/migrate.py) may
          be set to live, and only once a wallet exists (python -m bot.wallet_setup, run by the owner).

Orders move through a small state machine:  intent -> quoted -> dryrun_ok | dryrun_fail,  or  intent -> refused
(global halt or a live limit); live: intent -> quoted -> signed -> sent -> landed | failed | expired -> reconciled. Safety: data/KILL (or the dashboard's Kill button) halts new entries; data/FLATTEN
asks to sell everything (logged only in dryrun; real sells for live, and the kill switch goes on). Entries also halt on their own when the collector's heartbeat is
older than HALT_HEARTBEAT_S, and pause QUOTE_FAIL_PAUSE_MIN after QUOTE_FAIL_MAX failed quotes in QUOTE_FAIL_WINDOW_MIN.

Run:  python -m bot.executor                       (the 24/7 keeper runs it)
      python -m bot.executor --status              modes, wallet, limits
      python -m bot.executor --set lab-4 live      switch a desk's mode (live asks you to type the desk name)
      python -m bot.executor --rearm               clear a live hard stop
"""
import json
import logging
import signal
import time

import httpx

from . import config, db, fees, quotes, watch

log = logging.getLogger("executor")

MODES = ("paper", "dryrun", "live")
TRANSITIONS = {"intent": {"quoted", "dryrun_fail", "refused", "failed"},
               "quoted": {"dryrun_ok", "dryrun_fail", "signed", "failed"},
               "signed": {"sent", "failed"},
               "sent": {"landed", "failed", "expired"},
               "expired": {"landed", "failed"},
               "landed": {"reconciled"}}
TERMINAL = {"dryrun_ok", "dryrun_fail", "refused", "failed", "reconciled"}
LIVE_COLS = ("request_id TEXT", "signature TEXT", "status_code TEXT", "real_in_raw TEXT", "real_out_raw TEXT",
             "sol_delta INTEGER", "net_fee INTEGER", "tries INTEGER", "ts_landed REAL", "ts_sent REAL",
             "lat_s REAL", "trigger TEXT")


def ensure(conn):
    for c in LIVE_COLS:
        try:
            conn.execute(f"ALTER TABLE orders ADD COLUMN {c}")
        except Exception:
            pass
MAX_SELL_TRIES = 3
SELL_RETRY_S = 30.0
ENTRY_MAX_AGE_S = 300.0  # a paper entry older than this when first seen is not quoted (the quote would not compare)


_watch_last = {}
WATCH_BG = None  # main() sets a watch.Background: watcher quotes then run on a worker thread
SECTIONS = {}  # seconds spent per part of the last pass (for the slow-pass log)


def _mark(name):
    t = time.time()
    SECTIONS[name] = round(t - SECTIONS.get("_t", t), 2)
    SECTIONS["_t"] = t
SIDE = None  # main() sets a db.SideWriter: events and heartbeats then never wait on bot.db's write lock


def _event(conn, stage, kind, message, mint=None):
    if SIDE is not None:
        SIDE.event(stage, kind, message, mint)
    else:
        db.log_event(conn, stage, kind, message, mint)


def _beat(conn, stage, status="ok", detail=""):
    if SIDE is not None:
        SIDE.beat(stage, status, detail)
    else:
        db.beat(conn, stage, status, detail)


class OrderStateError(Exception):
    pass


# ---------------- orders ----------------
def create_order(conn, **f):
    f = dict(f, state="intent", ts_intent=f.get("ts_intent") or time.time())
    cols = ", ".join(f)
    cur = conn.execute(f"INSERT INTO orders({cols}) VALUES ({', '.join('?' * len(f))})", tuple(f.values()))
    return cur.lastrowid


def transition(conn, oid, new, **f):
    """Move order oid to state new (checked against TRANSITIONS) and set the given columns."""
    r = conn.execute("SELECT state FROM orders WHERE id=?", (oid,)).fetchone()
    if not r:
        raise OrderStateError(f"order {oid} not found")
    if new not in TRANSITIONS.get(r[0], ()):
        raise OrderStateError(f"order {oid}: {r[0]} -> {new} is not allowed")
    now = time.time()
    if new == "quoted":
        f.setdefault("ts_quoted", now)
    if new in TERMINAL:
        f.setdefault("ts_done", now)
    f["state"] = new
    conn.execute(f"UPDATE orders SET {', '.join(k + '=?' for k in f)} WHERE id=?", (*f.values(), oid))


# ---------------- modes ----------------
def seed_modes(conn):
    """First run only: put the configured desks (EXEC_DRYRUN_DEFAULT) in dryrun."""
    if conn.execute("SELECT 1 FROM kv WHERE key='exec_modes_seeded'").fetchone():
        return
    for name in [x.strip() for x in config.EXEC_DRYRUN_DEFAULT.split(",") if x.strip()]:
        set_mode(conn, name, "dryrun", "initial dryrun desk")
    conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES ('exec_modes_seeded', ?)", (str(time.time()),))
    conn.commit()


def set_mode(conn, strategy, mode, note="", rows=None):
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r} (paper | dryrun | live)")
    from . import pipeline
    pipeline.assert_paper(strategy, mode)  # graduation-pipeline desks (nb-*, pc-*) are paper only, hard-coded
    if mode == "live":
        if config.CRYPTO:
            raise ValueError("live trading is memecoin-only")
        from . import migrate
        s = migrate.score(strategy, rows)
        if s is None or s < config.MIGRATE_MIN_SCORE:
            raise ValueError(f"only strategies scoring >= {config.MIGRATE_MIN_SCORE} may go live ({strategy}: {s})")
        from . import signer
        if not signer.available():
            raise RuntimeError("no live wallet in the Keychain: run `python -m bot.wallet_setup` first")
    conn.execute("INSERT INTO exec_modes(strategy, mode, ts, note) VALUES (?,?,?,?) ON CONFLICT(strategy) DO UPDATE "
                 "SET mode=excluded.mode, ts=excluded.ts, note=excluded.note", (strategy, mode, time.time(), note))
    _event(conn, "executor", "mode", f"{strategy} execution mode: {mode}" + (f" ({note})" if note else ""))


def modes(conn):
    """{strategy: {"mode", "ts"}} for every desk with a mode set (others are paper). Graduation-pipeline desks are
    left out whatever exec_modes says: they are paper only and never get orders."""
    from . import pipeline
    return {r[0]: {"mode": r[1], "ts": r[2]} for r in conn.execute("SELECT strategy, mode, ts FROM exec_modes")
            if not pipeline.is_pipeline_desk(r[0])}


def mode_of(conn, strategy):
    from . import pipeline
    if pipeline.is_pipeline_desk(strategy):
        return "paper"
    r = conn.execute("SELECT mode FROM exec_modes WHERE strategy=?", (strategy,)).fetchone()
    return r[0] if r else "paper"


# ---------------- kill switch / flatten / halts ----------------
def kill_path():
    return db.DB_PATH.parent / "KILL"


def flatten_path():
    return db.DB_PATH.parent / "FLATTEN"


def set_kill(on, reason="manual"):
    p = kill_path()
    if on:
        p.write_text(f"{reason} at {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    elif p.exists():
        p.unlink()


def killed():
    """The kill switch's reason when it is on, else None."""
    p = kill_path()
    if not p.exists():
        return None
    try:
        return p.read_text().strip() or "KILL file present"
    except OSError:
        return "KILL file present"


def request_flatten(reason="manual"):
    flatten_path().write_text(f"{reason} at {time.strftime('%Y-%m-%d %H:%M:%S')}\n")


def _kv(conn, key, default=None):
    r = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    try:
        return json.loads(r[0]) if r else default
    except ValueError:
        return default


def _set_kv(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES (?, ?)", (key, json.dumps(value)))


def _midnight(now):
    lt = time.localtime(now)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def book(conn, now=None):
    """The dryrun account as if live: open positions, realized P/L (all time and today), virtual balance."""
    now = now or time.time()
    opens = conn.execute(
        "SELECT b.* FROM orders b WHERE b.side='buy' AND b.mode='dryrun' AND b.state='dryrun_ok' AND NOT EXISTS "
        "(SELECT 1 FROM orders s WHERE s.side='sell' AND s.paper_trade_id=b.paper_trade_id AND s.pnl_sol IS NOT NULL)"
    ).fetchall()
    realized = conn.execute("SELECT COALESCE(SUM(pnl_sol), 0) FROM orders WHERE side='sell' AND mode='dryrun' "
                            "AND pnl_sol IS NOT NULL").fetchone()[0]
    day = conn.execute("SELECT COALESCE(SUM(pnl_sol), 0) FROM orders WHERE side='sell' AND mode='dryrun' "
                       "AND pnl_sol IS NOT NULL AND ts_done>=?", (_midnight(now),)).fetchone()[0]
    in_pos = sum((o["size_sol"] or 0) + (o["fee_sol"] or 0) for o in opens)
    balance = config.DRYRUN_BANKROLL_SOL + realized
    return {"open": len(opens), "open_ids": [o["paper_trade_id"] for o in opens], "realized": realized, "day_pnl": day,
            "balance": balance, "free": balance - in_pos}


def halt_state(conn, now=None):
    """Why new entries are refused right now (empty list = allowed). Exits always go through."""
    now = now or time.time()
    reasons = []
    k = killed()
    if k:
        reasons.append(f"kill switch: {k}")
    hb = conn.execute("SELECT ts FROM heartbeat WHERE stage='collector'").fetchone()
    if not hb or now - (hb[0] or 0) > config.HALT_HEARTBEAT_S:
        age = f"{(now - hb[0]) / 60:.1f} min old" if hb and hb[0] else "missing"
        reasons.append(f"collector heartbeat {age} (data stale)")
    pause = _kv(conn, "exec_pause_until", 0) or 0
    if pause > now:
        reasons.append(f"{config.QUOTE_FAIL_MAX}+ failed quotes in {config.QUOTE_FAIL_WINDOW_MIN:g} min: paused until "
                       f"{time.strftime('%H:%M', time.localtime(pause))}")
    b = book(conn, now)
    if b["realized"] <= -config.LIVE_HARD_STOP_SOL:
        reasons.append(f"hard stop: dryrun lost {-b['realized']:.3f} SOL (limit {config.LIVE_HARD_STOP_SOL:g})")
    elif config.LIVE_DAILY_LOSS_SOL and b["day_pnl"] <= -config.LIVE_DAILY_LOSS_SOL:
        reasons.append(f"daily loss limit: {b['day_pnl']:+.3f} SOL today (limit -{config.LIVE_DAILY_LOSS_SOL:g})")
    enforced = [r for r in reasons if config.DRYRUN_STRICT_LIMITS or not r.startswith(("hard stop", "daily loss"))]
    reasons = enforced + [r + " (reported only: dryrun quoting continues)" for r in reasons if r not in enforced]
    return {"halted": bool(enforced), "reasons": reasons, "pause_until": pause if pause > now else None, "book": b}


def entry_limit(conn, now=None, book_=None):
    """A live limit that refuses this entry, or None."""
    b = book_ or book(conn, now)
    if b["open"] >= config.LIVE_MAX_OPEN:
        return f"max open positions ({b['open']}/{config.LIVE_MAX_OPEN})"
    need = config.LIVE_TRADE_SOL + config.LIVE_FEE_RESERVE_SOL
    if config.DRYRUN_STRICT_LIMITS and b["free"] < need:  # dryrun moves no SOL: its virtual reserve only counts when strict
        return f"fee reserve: {b['free']:.3f} SOL free, a trade needs {need:.3f} (trade + reserve)"
    return None


def quote_failures(conn, now=None):
    now = now or time.time()
    return conn.execute("SELECT COUNT(*) FROM orders WHERE mode='dryrun' AND state='dryrun_fail' AND ts_done>=?",
                        (now - config.QUOTE_FAIL_WINDOW_MIN * 60,)).fetchone()[0]


def check_quote_pause(conn, now=None):
    """QUOTE_FAIL_MAX failed quotes inside the window pause new entries QUOTE_FAIL_PAUSE_MIN. -> True if it just paused."""
    now = now or time.time()
    if (_kv(conn, "exec_pause_until", 0) or 0) > now:
        return False
    since = max(now - config.QUOTE_FAIL_WINDOW_MIN * 60, _kv(conn, "exec_pause_cleared", 0) or 0)
    n = conn.execute("SELECT COUNT(*) FROM orders WHERE ((mode='dryrun' AND state='dryrun_fail') OR (mode='live' "
                     "AND state='failed' AND COALESCE(error,'') NOT LIKE 'no coins left%')) AND ts_done>=?", (since,)).fetchone()[0]
    if n >= config.QUOTE_FAIL_MAX:
        until = now + config.QUOTE_FAIL_PAUSE_MIN * 60
        _set_kv(conn, "exec_pause_until", until)
        _set_kv(conn, "exec_pause_cleared", until)  # failures before the pause ends don't re-trigger it
        _event(conn, "executor", "halt", f"{n} failed quotes in {config.QUOTE_FAIL_WINDOW_MIN:g} min: new entries "
                                               f"paused {config.QUOTE_FAIL_PAUSE_MIN:g} min")
        return True
    return False


# ---------------- executors ----------------
class Executor:
    """Turns one paper trade's entry or exit into an order. Subclasses: PaperExecutor, DryRunExecutor."""
    mode = None

    def buy(self, conn, trade, oid):
        raise NotImplementedError

    def sell(self, conn, trade, entry, oid, tries=1):
        raise NotImplementedError


class PaperExecutor(Executor):
    """The paper trader already filled it: nothing to send, nothing recorded."""
    mode = "paper"

    def buy(self, conn, trade, oid=None):
        return None

    def sell(self, conn, trade, entry=None, oid=None, tries=1):
        return None


def _pair_created(conn, mint):
    r = conn.execute("SELECT pair_created_at FROM tokens WHERE mint=?", (mint,)).fetchone()
    return r[0] if r else None


class DryRunExecutor(Executor):
    """Real Jupiter quotes at live size (quote only: no taker, no transaction), never signs or sends."""
    mode = "dryrun"

    def __init__(self, http=None, quote_fn=None):
        self.http = http
        self.quote_fn = quote_fn or (lambda inp, out, amt: quotes.quote(self.http, inp, out, amt, config.LIVE_SLIPPAGE_BPS))

    def buy(self, conn, trade, oid, q=None):
        lam = int(config.LIVE_TRADE_SOL * 1e9)
        q = q or self.quote_fn(quotes.SOL_MINT, trade["mint"], lam)
        if q["status"] != "ok":
            transition(conn, oid, "dryrun_fail", error=f"quote {q['status']}: {q['error']}")
            return False
        d = q["data"]
        out = int(d["outAmount"])
        transition(conn, oid, "quoted", quoted_out=str(out), price_impact=quotes.impact(d),
                   slippage_bps=config.LIVE_SLIPPAGE_BPS, router=quotes.router(d))
        gap = None
        qty = trade["qty_raw"] if "qty_raw" in trade.keys() else None
        if qty and int(qty) > 0 and trade["size_sol"]:  # SOL per raw coin: paper fill vs the real quote
            paper_px, live_px = trade["size_sol"] / int(qty), config.LIVE_TRADE_SOL / out
            gap = (paper_px / live_px - 1) * 1e4  # + = the real quote buys more coins per SOL than paper did
        fee = fees.swap_fee(config.LIVE_TRADE_SOL, _pair_created(conn, trade["mint"]))
        transition(conn, oid, "dryrun_ok", gap_bps=gap, fee_sol=fee, paper_fill=trade["entry_price"])
        return True

    def sell(self, conn, trade, entry, oid, tries=1):
        amt = int(entry["quoted_out"])
        q = self.quote_fn(trade["mint"], quotes.SOL_MINT, amt)
        paper_ret = trade["pnl_sol"] / trade["size_sol"] if trade["size_sol"] and trade["pnl_sol"] is not None else None
        if q["status"] != "ok":
            f = {"error": f"quote {q['status']}: {q['error']}", "paper_ret": paper_ret}
            if tries >= MAX_SELL_TRIES:  # can't sell: count the position as lost (a stuck bag is a loss live)
                f.update(pnl_sol=-(entry["size_sol"] + (entry["fee_sol"] or 0)), out_sol=0.0,
                         note=f"gave up after {tries} tries: counted as a total loss")
            transition(conn, oid, "dryrun_fail", **f)
            return False
        d = q["data"]
        transition(conn, oid, "quoted", quoted_out=d["outAmount"], price_impact=quotes.impact(d),
                   slippage_bps=config.LIVE_SLIPPAGE_BPS, router=quotes.router(d))
        out_sol = int(d["outAmount"]) / 1e9
        fee = fees.swap_fee(out_sol, _pair_created(conn, trade["mint"]))
        pnl = out_sol - entry["size_sol"] - (entry["fee_sol"] or 0) - fee
        gap = None
        if trade["entry_price"] and trade["exit_price"] is not None:  # round trip, gross: real quotes vs paper fills
            paper_gross = trade["exit_price"] / trade["entry_price"]
            if paper_gross > 0:
                gap = ((out_sol / entry["size_sol"]) / paper_gross - 1) * 1e4
        transition(conn, oid, "dryrun_ok", out_sol=out_sol, fee_sol=fee, pnl_sol=pnl, gap_bps=gap,
                   paper_fill=trade["exit_price"], paper_ret=paper_ret)
        return True


def executor_for(mode, http=None):
    if mode == "paper":
        return PaperExecutor()
    if mode == "dryrun":
        return DryRunExecutor(http)
    if mode == "live":
        from .live import LiveExecutor
        return LiveExecutor(http)
    raise ValueError(f"unknown mode {mode!r}")


# ---------------- one pass ----------------
def common_halts(conn, now):
    """Reasons that stop new entries in every mode: kill switch, stale data, quote-failure pause."""
    st = halt_state(conn, now)
    return [r for r in st["reasons"] if not r.startswith(("hard stop", "daily loss"))]


def run_once(conn, ex, now=None, live=None):
    """Quote every new entry/exit of the dryrun desks; trade the live ones (live = LiveExecutor, or None when there
    is no wallet). -> counts."""
    now = now or time.time()
    SECTIONS.clear()
    SECTIONS["_t"] = time.time()
    out = {"entries": 0, "exits": 0, "refused": 0, "failed": 0}
    allm = modes(conn)
    md = {k: v for k, v in allm.items() if v["mode"] == "dryrun"}
    lmd = {k: v for k, v in allm.items() if v["mode"] == "live"}
    has_live = bool(lmd) or conn.execute("SELECT 1 FROM orders WHERE mode='live' AND side='buy' LIMIT 1").fetchone()
    if flatten_path().exists():
        b = book(conn, now)
        why = flatten_path().read_text().strip() if flatten_path().exists() else ""
        _event(conn, "executor", "flatten", f"Flatten requested ({why}): dryrun holds {b['open']} position(s); "
                                                  "would sell them all now. Dryrun: logged only, nothing sent.")
        _set_kv(conn, "exec_flatten", {"ts": now, "why": why, "open": b["open"]})
        if has_live:  # live: sell every live position for real, and stop new buys
            _set_kv(conn, "live_flatten_pending", {"ts": now, "why": why})
            set_kill(True, f"flatten ({why})")
            _event(conn, "executor", "flatten", "LIVE flatten: selling every live position now; kill switch on")
        flatten_path().unlink()
    _mark('flatten')
    if has_live:
        from . import live as live_mod
        lo, lstate = live_mod.run(conn, live, common_halts(conn, now), lmd, now)
        out.update(lo)
    _mark('live')
    st = halt_state(conn, now)
    # kill switch, stale data and the quote-failure pause always stop dryrun entries; the virtual book's hard stop and
    # daily loss only when DRYRUN_STRICT_LIMITS (dryrun moves no SOL, and stopping it stops the real-fill measurement)
    dry_halts = [r for r in st["reasons"] if "(reported only" not in r]
    # entries: paper buys of dryrun desks, opened after the desk went to dryrun and still fresh
    for name, m in md.items():
        rows = conn.execute(
            "SELECT * FROM trades t WHERE t.strategy=? AND t.entry_ts>=? AND t.entry_ts>=? AND COALESCE(t.side,'long')='long' "
            "AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.paper_trade_id=t.id AND o.side='buy') ORDER BY t.entry_ts",
            (name, m["ts"], now - ENTRY_MAX_AGE_S)).fetchall()
        for t in rows:
            oid = create_order(conn, strategy=name, mint=t["mint"], symbol=t["symbol"], side="buy", mode="dryrun",
                               size_sol=config.LIVE_TRADE_SOL, amount_raw=str(int(config.LIVE_TRADE_SOL * 1e9)),
                               paper_fill=t["entry_price"], paper_trade_id=t["id"])
            why = "; ".join(dry_halts) if dry_halts else entry_limit(conn, now)
            if not why:
                from .live import liq_floor
                why = liq_floor(conn, name, t["mint"], t["entry_ts"])
            bq = None
            if not why and config.ENTRY_CHECK:  # the same sell-back check live buys get (one buy quote for both)
                bq = ex.quote_fn(quotes.SOL_MINT, t["mint"], int(config.LIVE_TRADE_SOL * 1e9))
                ok_e, why_e, info = watch.entry_check(t["mint"], config.LIVE_TRADE_SOL, ex.quote_fn,
                                                      buy_quote=bq if bq["status"] == "ok" else None)
                if not ok_e:
                    why = f"entry check: {why_e}"
                elif info.get("roundtrip") is not None:
                    conn.execute("UPDATE orders SET note=? WHERE id=?", (f"sell-back {100 * info['roundtrip']:+.1f}%, "
                                 f"impact {100 * info['sell_impact']:.1f}%", oid))
            if why:
                transition(conn, oid, "refused", error=why)
                out["refused"] += 1
                _event(conn, "executor", "refused", f"dryrun {name} BUY {t['symbol']} refused: {why}", t["mint"])
                continue
            ok = ex.buy(conn, t, oid, q=bq if bq and bq["status"] == "ok" else None)
            # latency: paper signal -> real quote in hand (in live, the send would follow within milliseconds)
            conn.execute("UPDATE orders SET lat_s=COALESCE(ts_quoted, ts_done) - ? WHERE id=?", (t["entry_ts"], oid))
            o = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            if ok:
                out["entries"] += 1
                gap = f", vs paper {o['gap_bps']:+.0f} bps" if o["gap_bps"] is not None else ""
                _event(conn, "executor", "dryrun", f"dryrun {name} BUY {config.LIVE_TRADE_SOL:g} SOL of {t['symbol']}: "
                             f"quote ok via {o['router']}, impact {100 * (o['price_impact'] or 0):.2f}%{gap}", t["mint"])
            else:
                out["failed"] += 1
                _event(conn, "executor", "dryrun", f"dryrun {name} BUY {t['symbol']} failed: {o['error']}", t["mint"])
            conn.commit()
    _mark('entries')
    # fast exit watcher: real sell quotes on held dryrun positions, independent of the paper exit
    if config.WATCH_ON and now - _watch_last.get(id(conn), 0) >= config.WATCH_EVERY:
        _watch_last[id(conn)] = now
        for p in conn.execute(
                "SELECT b.*, t.id AS t_id FROM orders b JOIN trades t ON t.id=b.paper_trade_id WHERE b.side='buy' AND "
                "b.mode='dryrun' AND b.state='dryrun_ok' AND t.status='open' AND NOT EXISTS (SELECT 1 FROM orders s WHERE "
                "s.paper_trade_id=b.paper_trade_id AND s.side='sell')").fetchall():
            t = conn.execute("SELECT * FROM trades WHERE id=?", (p["t_id"],)).fetchone()
            trig, info = watch.exit_trigger(conn, t, p["size_sol"] + (p["fee_sol"] or 0), p["quoted_out"], ex.quote_fn,
                                            p["ts_done"] or p["ts_intent"], bg=WATCH_BG, key=("d", p["id"]))
            if not trig:
                continue
            oid = create_order(conn, strategy=t["strategy"], mint=t["mint"], symbol=t["symbol"], side="sell", mode="dryrun",
                               size_sol=p["size_sol"], amount_raw=p["quoted_out"], paper_trade_id=t["id"], trigger=trig)
            ok = ex.sell(conn, t, p, oid, tries=1)
            o = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            out["exits" if ok else "failed"] += 1
            _event(conn, "executor", "dryrun", f"dryrun {t['strategy']} EARLY SELL {t['symbol']} ({trig}): " +
                   (f"{o['out_sol']:.4f} SOL back, {o['pnl_sol']:+.4f} SOL net" if ok else f"failed: {o['error']}"), t["mint"])
            conn.commit()
    _mark('watch')
    # exits: closed paper trades whose dryrun entry went through and whose dryrun sell is not final yet
    rows = conn.execute(
        "SELECT t.*, b.id AS b_id FROM trades t JOIN orders b ON b.paper_trade_id=t.id AND b.side='buy' AND b.mode='dryrun' "
        "AND b.state='dryrun_ok' WHERE t.status='closed' AND NOT EXISTS (SELECT 1 FROM orders s WHERE s.paper_trade_id=t.id "
        "AND s.side='sell' AND s.pnl_sol IS NOT NULL) ORDER BY t.exit_ts").fetchall()
    for t in rows:
        prev = conn.execute("SELECT COUNT(*), MAX(ts_done) FROM orders WHERE paper_trade_id=? AND side='sell'",
                            (t["id"],)).fetchone()
        if prev[0] and now - (prev[1] or 0) < SELL_RETRY_S:
            continue
        entry = conn.execute("SELECT * FROM orders WHERE id=?", (t["b_id"],)).fetchone()
        oid = create_order(conn, strategy=t["strategy"], mint=t["mint"], symbol=t["symbol"], side="sell", mode="dryrun",
                           size_sol=entry["size_sol"], amount_raw=entry["quoted_out"], paper_fill=t["exit_price"],
                           paper_trade_id=t["id"], trigger=f"paper exit: {t['exit_reason'] or '?'}")
        ok = ex.sell(conn, t, entry, oid, tries=prev[0] + 1)
        o = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if ok:
            out["exits"] += 1
            _event(conn, "executor", "dryrun", f"dryrun {t['strategy']} SELL {t['symbol']}: {o['out_sol']:.4f} SOL back, "
                         f"{o['pnl_sol']:+.4f} SOL net (paper {100 * (o['paper_ret'] or 0):+.1f}%)", t["mint"])
        else:
            out["failed"] += 1
            _event(conn, "executor", "dryrun", f"dryrun {t['strategy']} SELL {t['symbol']} failed (try {prev[0] + 1}): "
                         f"{o['error']}" + (f" · {o['note']}" if o["note"] else ""), t["mint"])
        conn.commit()
    _mark('exits')
    if live is not None and not has_live:  # wallet exists, no desk live: keep its balance on the dashboard
        from . import live as live_mod
        b = live_mod.book(conn, live.balance(), now)
        _set_kv(conn, "live_state", {"ts": now, "address": live.pub, "desks": [], **b, "tokens": live.holdings(60),
                                     "rpc": live.rpc.health() if hasattr(live.rpc, "health") else None,
                                     "hard_stop": live_mod.hard_stop(conn), "reasons": []})
    _mark('wallet')
    check_quote_pause(conn, now)
    st = halt_state(conn, now)
    prev = _kv(conn, "exec_state", {}) or {}
    if st["halted"] and not prev.get("halted") and has_live:
        from . import live as live_mod
        live_mod.notify("Executor HALTED", "; ".join(st["reasons"])[:300], priority=5, tags="warning")
    elif prev.get("halted") and not st["halted"] and has_live:
        from . import live as live_mod
        live_mod.notify("Executor running again", "halt cleared", priority=3)
    _set_kv(conn, "exec_state", {"ts": now, "halted": st["halted"], "reasons": st["reasons"],
                                 "pause_until": st["pause_until"], "book": {k: v for k, v in st["book"].items() if k != "open_ids"}})
    live_txt = ""
    if has_live:
        ls = _kv(conn, "live_state", {}) or {}
        live_txt = f", LIVE {', '.join(lmd) or 'off'}: {ls.get('open', 0)} open, wallet {ls.get('sol') if ls.get('sol') is not None else '?'} SOL"
    _beat(conn, "executor", "halted" if st["halted"] else "ok",
            f"{len(md)} dryrun desks, {st['book']['open']} dryrun open{live_txt}" + (f" · HALTED: {st['reasons'][0]}" if st["halted"] else ""))
    conn.commit()
    return out


# ---------------- dashboard panel ----------------
def panel(conn, now=None):
    """Live vs paper, per desk that has (or had) dryrun orders."""
    now = now or time.time()
    md = modes(conn)
    pairs = {(n, m["mode"]) for n, m in md.items() if m["mode"] != "paper"} | \
        {(r[0], r[1]) for r in conn.execute("SELECT DISTINCT strategy, mode FROM orders WHERE mode IN ('dryrun','live')")}
    rows = []
    for name, mode in sorted(pairs):
        ok_st = "dryrun_ok" if mode == "dryrun" else "reconciled"
        bad_st = ("dryrun_fail",) if mode == "dryrun" else ("failed", "expired")
        os_ = [dict(r) for r in conn.execute("SELECT * FROM orders WHERE strategy=? AND mode=?", (name, mode))]
        buys = [o for o in os_ if o["side"] == "buy"]
        sells = [o for o in os_ if o["side"] == "sell"]
        tried = [o for o in os_ if o["state"] == ok_st or o["state"] in bad_st]
        fails = [o for o in tried if o["state"] in bad_st]
        eg = [o["gap_bps"] for o in buys if o["state"] == ok_st and o["gap_bps"] is not None]
        xg = [o["gap_bps"] for o in sells if o["state"] == ok_st and o["gap_bps"] is not None]
        done = [o for o in sells if o["pnl_sol"] is not None]
        size = config.LIVE_TRADE_SOL
        fee_sum = sum(o["fee_sol"] or 0 for o in os_ if o["state"] == ok_st)
        ok_buys = sum(1 for o in buys if o["state"] == ok_st)
        paper = [o["paper_ret"] for o in done if o["paper_ret"] is not None]
        avg = lambda xs: sum(xs) / len(xs) if xs else None
        rows.append({
            "name": name, "mode": mode, "desk_mode": (md.get(name) or {}).get("mode", "paper"), "since": (md.get(name) or {}).get("ts"),
            "orders": len(os_), "entries": ok_buys, "round_trips": len(done),
            "refused": sum(1 for o in buys if o["state"] == "refused"),
            "entry_gap_bps": avg(eg), "exit_gap_bps": avg(xg),
            "fee_drag": fee_sum / (ok_buys * size) if ok_buys else None,  # share of position paid in fees
            "fail_rate": len(fails) / len(tried) if tried else None, "fails": len(fails),
            "dry_ev": avg([o["pnl_sol"] / size for o in done]), "paper_ev": avg(paper),
            "dry_pnl": sum(o["pnl_sol"] for o in done)})
    return rows


def cli(argv):
    """Owner commands (run in your own terminal). -> exit code, or None when no command was given."""
    import sys
    if not argv:
        return None
    conn = db.connect_exec()
    if argv[0] == "--status":
        from . import signer
        for n, m in sorted(modes(conn).items()):
            print(f"{n:24s} {m['mode']}")
        print("live wallet:", signer.pubkey() if signer.available() else "none (python -m bot.wallet_setup)")
        print("live state:", json.dumps(_kv(conn, "live_state", {}), default=str)[:600])
        print("kill switch:", killed() or "off")
        return 0
    if argv[0] == "--rearm":
        from . import live
        live.rearm(conn)
        conn.commit()
        print("live hard stop cleared")
        return 0
    if argv[0] == "--set" and len(argv) == 3:
        name, mode = argv[1], argv[2]
        if mode == "live":
            print(f"{name} will trade REAL SOL: {config.LIVE_TRADE_SOL:g} SOL a buy, at most {config.LIVE_MAX_OPEN} open, "
                  f"stops at a {config.LIVE_DAILY_LOSS_SOL:g} SOL daily loss or a wallet under {config.LIVE_HARD_STOP_WALLET_SOL:g} SOL.")
            if input(f"Type {name} to confirm: ").strip() != name:
                print("not confirmed; nothing changed")
                return 1
        try:
            set_mode(conn, name, mode, "set by hand")
        except (ValueError, RuntimeError) as e:
            print("refused:", e)
            return 1
        conn.commit()
        print(f"{name} -> {mode}")
        return 0
    print(__doc__)
    return 2


def main():
    import sys
    code = cli(sys.argv[1:])
    if code is not None:
        sys.exit(code)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if config.CRYPTO:
        log.info("executor is memecoin-only; nothing to do in crypto mode")
        return
    global SIDE
    conn = db.connect_exec()  # orders/modes/kv in data/exec.db, bot.db attached read-mostly
    SIDE = db.SideWriter()
    global WATCH_BG
    from . import live as live_mod
    live_mod.NOTIFY_ON = True
    seed_modes(conn)
    http = httpx.Client(headers={"user-agent": config.USER_AGENT})
    ex = DryRunExecutor(http)
    whttp = httpx.Client(headers={"user-agent": config.USER_AGENT})  # the watcher thread's own client
    WATCH_BG = watch.Background(lambda i, o, a: quotes.quote(whttp, i, o, a, config.LIVE_SLIPPAGE_BPS, timeout=4))
    stopped = []
    signal.signal(signal.SIGINT, lambda *_: stopped.append(1))
    signal.signal(signal.SIGTERM, lambda *_: stopped.append(1))
    log.info("executor running on %s (dryrun desks: %s; live desks: %s; Jupiter key %s)", db.DB_PATH,
             ", ".join(n for n, m in modes(conn).items() if m["mode"] == "dryrun") or "none",
             ", ".join(n for n, m in modes(conn).items() if m["mode"] == "live") or "none",
             "from JUPITER_API_KEY" if config.JUPITER_API_KEY else "none: keyless lite-api endpoint")
    lx, lx_err_ts = None, 0.0
    passes = []
    last_migrate = 0.0
    while not stopped:
        try:
            if lx is None and time.time() - lx_err_ts > 60:  # load the wallet when it exists (balance on the dashboard)
                lx_err_ts = time.time()
                try:
                    from . import signer
                    if signer.available():
                        from .live import LiveExecutor
                        lx = LiveExecutor(http)
                        log.info("live wallet loaded: %s", lx.pub)
                    elif any(m["mode"] == "live" for m in modes(conn).values()):
                        log.error("a desk is live but there is no wallet in the Keychain")
                except Exception as e:
                    log.error("live executor unavailable: %s", e)
            if not config.CRYPTO and time.time() - last_migrate >= config.MIGRATE_CHECK_EVERY:
                last_migrate = time.time()
                from . import migrate
                try:
                    gone = migrate.auto_withdraw(conn)
                    if gone:
                        log.warning("auto-withdrew from live: %s", ", ".join(gone))
                except Exception as e:
                    log.error("migrate check failed: %s", e)
            t0 = time.time()
            r = run_once(conn, ex, live=lx)
            if not config.CRYPTO:
                from . import migrate
                migrate.flush_alerts(conn)
            took = time.time() - t0
            passes.append(took)
            del passes[:-300]
            if any(r.values()) or took > 2:
                log.info("pass %.2fs: %s %s", took, r, {k: v for k, v in SECTIONS.items() if k != "_t" and v >= 0.2})
            if not SIDE.flush() and len(SIDE.q) > 100:
                log.warning("bot.db busy: %d events waiting", len(SIDE.q))
            _set_kv(conn, "exec_speed", {"ts": time.time(), "median_pass_s": sorted(passes)[len(passes) // 2],
                                         "max_pass_s": max(passes), "n": len(passes)})
            conn.commit()
        except Exception:
            log.exception("executor pass failed")
            conn.rollback()
            _beat(conn, "executor", "error", "pass failed, retrying")
            conn.commit()
        end = time.time() + config.EXECUTOR_EVERY
        while not stopped and time.time() < end:
            time.sleep(0.5)


if __name__ == "__main__":
    # run as the importable bot.executor module, not __main__: live.py / migrate.py import bot.executor, and its
    # SIDE writer and WATCH_BG thread must be the same objects main() sets (else their events hit bot.db's lock)
    from bot import executor as _mod
    _mod.main()
