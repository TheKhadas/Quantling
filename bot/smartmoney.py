"""Smart-money brain (memecoins): the memecoin version of the news brain.

Read:   - the Kolscan daily leaderboard (top 50 Solana memecoin traders by profit), refreshed every 30 min
        - those traders' wallets, live, through the Solana RPC: every buy and sell they make
        - attention: DexScreener paid boosts and new paid profiles, GeckoTerminal trending pools
        - insider moves: liquidity pulled from a pool, the token's creator (dev) selling
Learn:  how each kind of signal moved the price 15 min, 1 h and 4 h later (capped at +300% so one moon
        doesn't dominate), blended with a starting guess until there are 8 examples. The same per trader:
        which leaderboard wallets' buys actually go up afterwards.
Act:    the trader asks state() every cycle:
        - coins with a liquidity pull or dev sell, or whose signals are expected to lose 2%+, are not bought,
          and open positions in them are sold
        - signals expected to push a coin up give bigger positions (up to 1.5x), bad ones shrink them
        - a "copy" desk buys coins that passed our safety filters within 10 min of a followed trader buying,
          and sells when that trader sells. Traders whose buys have proven to lose are not copied.
Score:  every action is checked an hour later, like the news brain.
Doubt:  scores are skeptical (bot/skeptic.py): one wallet counts 40%, paid boosts/profiles 10%, every wallet and
        signal kind is weighted by its learned hit rate. The per-coin confidence is in state()["coins"][mint].

Run:  python -m bot.smartmoney
"""
import json
import logging
import math
import re
import signal
import statistics
import time

import httpx

from . import config, db, newsbrain, skeptic

log = logging.getLogger("smart")
UA = {"user-agent": "quantling/0.1"}
BOARD_URL = "https://kolscan.io/leaderboard"
DEX_TOKENS = "https://api.dexscreener.com/tokens/v1/solana/{}"
BOOSTS = "https://api.dexscreener.com/token-boosts/latest/v1"
PROFILES = "https://api.dexscreener.com/token-profiles/latest/v1"
TRENDING = "https://api.geckoterminal.com/api/v2/networks/solana/trending_pools"
RUG_REPORT = "https://api.rugcheck.xyz/v1/tokens/{}/report"
WSOL = "So11111111111111111111111111111111111111112"
STABLES = {"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCecjarsfvY"}

FOLLOW = int(config._f("SMART_FOLLOW", 40))        # wallets followed at once
RPC_GAP = config._f("SMART_RPC_GAP", 1.3)          # seconds between RPC calls (public RPC limits are tight)
PRIOR_N = 8
SCALE = 0.04            # an expected +4% = full 1.5x size
BLOCK_AT = -0.02
HALF_MIN = 20           # a signal's weight halves every 20 minutes
COPY_FRESH_MIN = 10
MIN_SOL = config._f("SMART_MIN_SOL", 0.1)  # ignore trades smaller than this
DEDUP_H = 6
KINDS = {  # kind: (starting guess for the 1h move, severe)
    "smart buy": (0.02, False),
    "smart cluster": (0.04, False),
    "smart sell": (-0.02, False),
    "boost": (0.01, False),
    "new profile": (0.01, False),
    "trending": (0.01, False),
    "liquidity pull": (-0.30, True),
    "dev sell": (-0.10, True),
}
COPY_PARAMS = {"take_profit": 0.50, "stop_loss": 0.20, "trailing_stop": 0.15, "max_hold_min": 60}


# ---------------- leaderboard ----------------
def board(conn, client):
    h = client.get(BOARD_URL, headers=UA, timeout=20).text
    now, n = time.time(), 0
    today = time.strftime("%Y-%m-%d")
    for rank, blk in enumerate(h.split("leaderboard_leaderboardUser__")[1:], 1):
        w = re.search(r'href="/account/([1-9A-HJ-NP-Za-km-z]{32,44})', blk)
        if not w:
            continue
        name = re.search(r'font-weight:550">([^<]*)</h1>', blk)
        wl = re.search(r'>(\d+)</p>/<p[^>]*>(\d+)</p>', blk)
        pnl = re.search(r'<h1>([+-]?[\d,.]+)<!-- --> <!-- -->Sol</h1>', blk)
        args = (name.group(1) if name else None, now, rank, float(pnl.group(1).replace(",", "")) if pnl else None,
                int(wl.group(1)) if wl else None, int(wl.group(2)) if wl else None)
        old = conn.execute("SELECT last_day FROM traders WHERE wallet=?", (w.group(1),)).fetchone()
        if old is None:
            conn.execute("INSERT INTO traders(wallet, name, first_seen, last_seen, last_rank, best_rank, pnl_sol, wins, "
                         "losses, appearances, last_day) VALUES (?,?,?,?,?,?,?,?,?,1,?)",
                         (w.group(1), args[0], now, now, rank, rank, args[3], args[4], args[5], today))
        else:
            conn.execute("UPDATE traders SET name=?, last_seen=?, last_rank=?, best_rank=MIN(COALESCE(best_rank, 999), ?), "
                         "pnl_sol=?, wins=?, losses=?, appearances=appearances + (last_day IS NOT ?), last_day=? "
                         "WHERE wallet=?", (*args[:3], rank, *args[3:], today, today, w.group(1)))
        n += 1
    conn.commit()
    return n


def followed(conn):
    """Wallets on the board in the last 3 days; ones whose buys have proven to lose go to the back."""
    return conn.execute(
        "SELECT wallet, name, last_sig FROM traders WHERE last_seen > ? "
        "ORDER BY (n >= 8 AND expect < 0) ASC, last_seen DESC, last_rank ASC LIMIT ?",
        (time.time() - 3 * 86400, FOLLOW)).fetchall()


# ---------------- following wallets ----------------
class RPC:
    def __init__(self, client):
        self.c, self.last, self.backoff = client, 0.0, 0.0

    def call(self, method, params):
        wait = self.last + RPC_GAP + self.backoff - time.time()
        if wait > 0:
            time.sleep(wait)
        self.last = time.time()
        try:
            r = self.c.post(config.SOLANA_RPC, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                            headers=UA, timeout=20)
        except httpx.HTTPError:
            return None
        if r.status_code == 429:
            self.backoff = min(30.0, self.backoff * 2 or 2.0)
            return None
        self.backoff = max(0.0, self.backoff * 0.7 - 0.2)
        return r.json().get("result") if r.status_code == 200 else None


def parse_swaps(tx, w):
    """[(mint, side, tokens, sol)] for tokens this wallet swapped against SOL/USDC in one transaction."""
    meta = tx.get("meta") or {}
    if meta.get("err"):
        return []
    keys = [k["pubkey"] if isinstance(k, dict) else k for k in tx["transaction"]["message"]["accountKeys"]]
    sol = (meta["postBalances"][keys.index(w)] - meta["preBalances"][keys.index(w)]) / 1e9 if w in keys else 0.0
    d = {}
    for sign, arr in ((-1, meta.get("preTokenBalances") or []), (1, meta.get("postTokenBalances") or [])):
        for b in arr:
            if b.get("owner") == w:
                d[b["mint"]] = d.get(b["mint"], 0.0) + sign * float(b["uiTokenAmount"].get("uiAmount") or 0)
    sol += d.pop(WSOL, 0.0)
    usd = sum(d.pop(s, 0.0) for s in STABLES)
    quote = sol + usd / (config.UNIT_USD or 150)  # what was paid or received, in SOL
    out = []
    for m, v in d.items():
        if v > 0 and quote < -0.01:
            out.append((m, "buy", v, -quote))
        elif v < 0 and quote > 0.005:
            out.append((m, "sell", -v, quote))
    return out


def poll_wallet(conn, rpc, w, name, last_sig):
    opts = {"limit": 15}
    if last_sig:
        opts["until"] = last_sig
    sigs = rpc.call("getSignaturesForAddress", [w, opts])
    now = time.time()
    if sigs is None:
        return 0
    conn.execute("UPDATE traders SET polled_at=? WHERE wallet=?", (now, w))
    if not sigs:
        conn.commit()
        return 0
    conn.execute("UPDATE traders SET last_sig=? WHERE wallet=?", (sigs[0]["signature"], w))
    if not last_sig:
        conn.commit()
        return 0  # first look at this wallet: start following from now
    conn.commit()  # never hold the write lock through the RPC calls below
    n = 0
    for s in sigs[:8]:
        if s.get("err") or not s.get("blockTime") or now - s["blockTime"] > 3600:
            continue
        if conn.execute("SELECT 1 FROM smart_trades WHERE sig=?", (s["signature"],)).fetchone():
            continue
        tx = rpc.call("getTransaction", [s["signature"], {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}])
        if not tx:
            continue
        for mint, side, tokens, sol in parse_swaps(tx, w):
            conn.execute("INSERT OR IGNORE INTO smart_trades(sig, mint, wallet, ts, side, tokens, sol) VALUES (?,?,?,?,?,?,?)",
                         (s["signature"], mint, w, s["blockTime"], side, tokens, sol))
            n += 1
            on_trade(conn, w, name, mint, side, sol, s["blockTime"])
        conn.commit()
    return n


def on_trade(conn, w, name, mint, side, sol, ts):
    who = name or w[:6]
    if sol < MIN_SOL:
        return  # dust and test buys say nothing
    if side == "buy":
        add_signal(conn, "smart buy", mint, w, f"{who} bought {sol:.2f} SOL", ts)
        # let the collector run its safety checks on it, so the desks can trade it if it passes
        cur = conn.execute("INSERT OR IGNORE INTO tokens(mint, symbol, name, source, first_seen, last_update, status, tracking) "
                           "VALUES (?,?,?,?,?,?, 'new', 1)", (mint, mint[:4] + "…" + mint[-4:], mint[:4] + "…" + mint[-4:],
                                                              "smart money", time.time(), time.time()))
        if cur.rowcount:
            db.log_event(conn, "sources", "fetch", f"smart money: {who} bought a new token", mint)
        buyers = conn.execute("SELECT DISTINCT s.wallet, t.name FROM signals s LEFT JOIN traders t ON t.wallet=s.wallet "
                              "WHERE s.kind='smart buy' AND s.mint=? AND s.ts > ?", (mint, ts - 1800)).fetchall()
        if len(buyers) >= 2:
            add_signal(conn, "smart cluster", mint, None,
                       f"{len(buyers)} top traders bought within 30 min: " + ", ".join(b[1] or b[0][:6] for b in buyers), ts)
    else:
        add_signal(conn, "smart sell", mint, w, f"{who} sold for {sol:.2f} SOL", ts, dedup_h=1)


def add_signal(conn, kind, mint, wallet, detail, ts=None, dedup_h=DEDUP_H):
    ts = ts or time.time()
    if conn.execute("SELECT 1 FROM signals WHERE kind=? AND mint=? AND wallet IS ? AND ts > ?",
                    (kind, mint, wallet, ts - dedup_h * 3600)).fetchone():
        return False
    sym = conn.execute("SELECT symbol FROM tokens WHERE mint=? AND symbol NOT LIKE '%…%'", (mint,)).fetchone()
    conn.execute("INSERT INTO signals(ts, mint, symbol, kind, wallet, detail) VALUES (?,?,?,?,?,?)",
                 (ts, mint, sym[0] if sym else None, kind, wallet, detail))
    return True


# ---------------- attention and insider moves ----------------
def attention(conn, client, trending):
    for url, kind in ((BOOSTS, "boost"), (PROFILES, "new profile")):
        try:
            data = client.get(url, headers=UA, timeout=15).json()
        except Exception:
            continue
        for it in data if isinstance(data, list) else []:
            if it.get("chainId") == "solana" and it.get("tokenAddress"):
                add_signal(conn, kind, it["tokenAddress"], None,
                           f"paid boost +{it.get('amount')} (total {it.get('totalAmount')})" if kind == "boost"
                           else "paid DexScreener profile")
    if trending:
        try:
            data = client.get(TRENDING, headers={**UA, "accept": "application/json"}, timeout=15).json().get("data", [])
        except Exception:
            data = []
        for i, p in enumerate(data, 1):
            base = (((p.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id", "")
            if base.startswith("solana_"):
                mint = base[7:]
                if mint not in (WSOL, *STABLES):
                    add_signal(conn, "trending", mint, None, f"#{i} trending on GeckoTerminal ({p['attributes'].get('name')})")
    conn.commit()


def liquidity_pulls(conn):
    """A pool that lost half its liquidity and 30%+ of its price in the last 15 min, on a coin we might trade."""
    now = time.time()
    for r in conn.execute(
            "SELECT s.mint, MAX(s.liquidity_usd) hi, MAX(s.price_usd) phi FROM snapshots s JOIN tokens t ON t.mint=s.mint "
            "WHERE s.ts > ? AND t.status IN ('passed','traded') GROUP BY s.mint HAVING hi >= 5000", (now - 900,)).fetchall():
        last = conn.execute("SELECT liquidity_usd, price_usd, ts FROM snapshots WHERE mint=? ORDER BY ts DESC LIMIT 2",
                            (r["mint"],)).fetchall()
        if len(last) == 2 and now - last[0]["ts"] < 180 and all((x["liquidity_usd"] or 0) < 0.5 * r["hi"] for x in last) \
                and (last[0]["price_usd"] or 0) < 0.7 * r["phi"]:
            add_signal(conn, "liquidity pull", r["mint"], None,
                       f"liquidity ${r['hi']:,.0f} → ${last[0]['liquidity_usd'] or 0:,.0f}, price -{100 * (1 - (last[0]['price_usd'] or 0) / r['phi']):.0f}%")


def dev_sells(conn, client):
    """For coins we hold: did the creator sell? (RugCheck creator balance vs the first time we looked)."""
    now = time.time()
    for (mint,) in conn.execute("SELECT DISTINCT mint FROM trades WHERE status='open'").fetchall():
        w = conn.execute("SELECT * FROM dev_watch WHERE mint=?", (mint,)).fetchone()
        if w and now - (w["checked"] or 0) < 120:
            continue
        try:
            rep = client.get(RUG_REPORT.format(mint), headers=UA, timeout=20).json()
        except Exception:
            continue
        bal = float(rep.get("creatorBalance") or 0)
        if w is None:
            conn.execute("INSERT INTO dev_watch(mint, creator, first_bal, last_bal, checked) VALUES (?,?,?,?,?)",
                         (mint, rep.get("creator"), bal, bal, now))
            continue
        conn.execute("UPDATE dev_watch SET last_bal=?, checked=? WHERE mint=?", (bal, now, mint))
        if (w["first_bal"] or 0) > 0 and bal < 0.5 * w["first_bal"]:
            add_signal(conn, "dev sell", mint, None, f"creator sold {100 * (1 - bal / w['first_bal']):.0f}% of their tokens")
        time.sleep(1)
    conn.commit()


# ---------------- learn ----------------
def prices(client, mints):
    out = {}
    for i in range(0, len(mints), 30):
        try:
            data = client.get(DEX_TOKENS.format(",".join(mints[i:i + 30])), headers=UA, timeout=15).json()
        except Exception:
            continue
        for p in data if isinstance(data, list) else []:
            m, liq = p["baseToken"]["address"], (p.get("liquidity") or {}).get("usd") or 0
            if m not in out or out[m][1] < liq:
                out[m] = (float(p.get("priceUsd") or 0), liq, p["baseToken"].get("symbol"))
    return out


def measure(conn, client):
    now, need = time.time(), {}
    for r in conn.execute("SELECT id, mint FROM signals WHERE p0 IS NULL AND ts > ?", (now - 600,)):
        need.setdefault(r["mint"], []).append((r["id"], "p0", None))
    for k, h in (("r15", 900), ("r1h", 3600), ("r4h", 14400)):
        for r in conn.execute(f"SELECT id, mint, p0 FROM signals WHERE {k} IS NULL AND p0 > 0 AND ts <= ? AND ts > ?",
                              (now - h, now - h - 1200)):
            need.setdefault(r["mint"], []).append((r["id"], k, r["p0"]))
    if not need:
        return
    px = prices(client, list(need))
    for m, items in need.items():
        p = px.get(m)
        if not p or p[0] <= 0:
            continue
        for sid, k, p0 in items:
            if k == "p0":
                conn.execute("UPDATE signals SET p0=?, symbol=COALESCE(symbol, ?) WHERE id=?", (p[0], p[2], sid))
            else:
                conn.execute(f"UPDATE signals SET {k}=? WHERE id=?", (p[0] / p0 - 1, sid))
    conn.commit()


def _cap(x):
    return None if x is None else max(-1.0, min(3.0, x))


def _stats(sub, prior):
    m = lambda k: statistics.fmean(_cap(x[k]) for x in sub if x[k] is not None) if any(x[k] is not None for x in sub) else None
    n = len(sub)
    return {"n": n, "mean15": m("r15"), "mean1h": m("r1h"), "mean4h": m("r4h"),
            "win1h": sum(x["r1h"] > 0 for x in sub) / n if n else None,
            "expect": (sum(_cap(x["r1h"]) for x in sub) + PRIOR_N * prior) / (n + PRIOR_N)}


def learn(conn):
    rows = conn.execute("SELECT kind, wallet, r15, r1h, r4h FROM signals WHERE r1h IS NOT NULL").fetchall()
    conn.execute("DELETE FROM signal_learning")
    for kind, (prior, _) in KINDS.items():
        s = _stats([r for r in rows if r["kind"] == kind], prior)
        conn.execute("INSERT INTO signal_learning(kind, n, mean15, mean1h, mean4h, win1h, prior, expect, ts) "
                     "VALUES (?,?,?,?,?,?,?,?,?)", (kind, s["n"], s["mean15"], s["mean1h"], s["mean4h"], s["win1h"],
                                                    prior, s["expect"], time.time()))
    by = {}
    for r in rows:
        if r["kind"] == "smart buy":
            by.setdefault(r["wallet"], []).append(r)
    for w, sub in by.items():
        s = _stats(sub, KINDS["smart buy"][0])
        conn.execute("UPDATE traders SET n=?, mean1h=?, win1h=?, expect=? WHERE wallet=?",
                     (s["n"], s["mean1h"], s["win1h"], s["expect"], w))
    skeptic.learn_signals(conn, KINDS)  # hit rate per signal kind and per wallet, for the skeptical score
    conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES ('smart_brain', ?)",
                 (json.dumps({"signals_measured": len(rows), "ts": time.time()}),))
    conn.commit()


# ---------------- act ----------------
def state(conn, now=None):
    """Per coin (by mint): block / size multiplier / severe insider move, plus copy-desk candidates."""
    now = now or time.time()
    expect = {r["kind"]: r["expect"] for r in conn.execute("SELECT kind, expect FROM signal_learning")}
    tr = {r["wallet"]: r for r in conn.execute("SELECT wallet, name, n, expect FROM traders")}
    coins = {}
    kind_w, wallet_w = skeptic.weights(conn, "signal"), skeptic.weights(conn, "wallet")  # learned hit rates
    items = {}
    for s in conn.execute("SELECT * FROM signals WHERE ts > ? ORDER BY ts", (now - 3600,)).fetchall():
        kind, w = s["kind"], s["wallet"]
        e = expect.get(kind, KINDS.get(kind, (0, False))[0])
        if kind == "smart buy" and w in tr and (tr[w]["n"] or 0) >= 5:
            e = tr[w]["expect"]  # this trader's own record beats the average
        st = coins.setdefault(s["mint"], {"score": 0.0, "raw": 0.0, "headlines": 0, "severe": None, "top": None,
                                          "buyers": {}, "sellers": {}, "symbol": s["symbol"]})
        decay = math.exp(-max(0.0, now - s["ts"]) / 60 / (HALF_MIN / math.log(2)))
        pr = skeptic.PAID_KINDS.get(kind, 0.0)  # paid boosts / profiles are advertising, trending is hype
        st["raw"] += e * decay
        st["score"] += e * decay * skeptic.item_factor(1.0, pr)
        if e and not KINDS.get(kind, (0, False))[1]:  # who says it: a wallet, or the signal kind itself
            src = w if w else kind
            items.setdefault(s["mint"], []).append({"source": src, "promo": pr, "ts": s["ts"],
                                                    "weight": wallet_w.get(w, 0.5) if w else kind_w.get(kind, 0.5)})
        st["headlines"] += 1
        st["symbol"] = st["symbol"] or s["symbol"]
        if kind == "smart buy":
            st["buyers"][w] = s["ts"]
        elif kind == "smart sell":
            st["sellers"][w] = s["ts"]
        if KINDS.get(kind, (0, False))[1]:
            st["severe"] = {"ts": s["ts"], "title": f"{kind}: {s['detail']}", "id": s["id"]}
        if st["top"] is None or abs(e) >= abs(st["top"]["expect"]):
            st["top"] = {"title": f"{kind}: {s['detail']}", "event": kind, "expect": e, "id": s["id"]}
    copy = {}
    for m, st in coins.items():
        st["confidence"], st["sources"], st["promo"] = skeptic.confidence(items.get(m, []), now)
        st["score"] = skeptic.apply(st["score"], st["confidence"])  # one wallet or a paid boost counts for little
        st["block"] = st["severe"] is not None or st["score"] <= BLOCK_AT
        st["mult"] = round(max(0.5, min(1.5, 1 + 0.5 * st["score"] / SCALE)), 2)
        st["why"] = (st["severe"]["title"] if st["severe"] else f"signals expect {100 * st['score']:+.1f}% in the next hour")
        fresh = [w for w, t in st["buyers"].items() if now - t < COPY_FRESH_MIN * 60 and w not in st["sellers"]
                 and not (w in tr and (tr[w]["n"] or 0) >= 5 and (tr[w]["expect"] or 0) <= 0)]
        if fresh and not st["block"]:
            names = ", ".join((tr[w]["name"] if w in tr else None) or w[:6] for w in fresh)
            copy[m] = f"copying {names} ({(now - max(st['buyers'][w] for w in fresh)) / 60:.0f} min ago)"
    kv = conn.execute("SELECT value FROM kv WHERE key='smart_brain'").fetchone()
    return {"coins": coins, "pause": None, "copy": copy, "brain": json.loads(kv[0]) if kv else {}}


# ---------------- worker ----------------
def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    conn = db.connect()
    stop = {"now": False}
    signal.signal(signal.SIGINT, lambda *_: stop.update(now=True))
    signal.signal(signal.SIGTERM, lambda *_: stop.update(now=True))
    log.info("Smart-money brain running on %s. Ctrl+C to stop.", db.DB_PATH)
    last = {"board": 0, "attention": 0, "trending": 0, "learn": 0}
    with httpx.Client(follow_redirects=True) as client:
        rpc = RPC(client)
        while not stop["now"]:
            now = time.time()
            config.refresh_unit_usd()
            try:
                if now - last["board"] > 1800:
                    last["board"] = now
                    log.info("leaderboard: %d traders", board(conn, client))
                wallets = followed(conn)
                trades = 0
                for w in wallets:  # one pass over every followed wallet (~1 min with the public RPC)
                    if stop["now"]:
                        break
                    trades += poll_wallet(conn, rpc, w["wallet"], w["name"], w["last_sig"])
                    conn.commit()
                    if time.time() - last["attention"] > 60:  # keep the fast checks running during long passes
                        last["attention"] = time.time()
                        do_trend = time.time() - last["trending"] > 300
                        if do_trend:
                            last["trending"] = time.time()
                        attention(conn, client, do_trend)
                        liquidity_pulls(conn)
                        dev_sells(conn, client)
                        measure(conn, client)
                if time.time() - last["learn"] > 300:
                    last["learn"] = time.time()
                    learn(conn)
                    newsbrain.score_actions(conn)
                    conn.commit()
                db.beat(conn, "smart", "ok", f"following {len(wallets)} top traders, {trades} trades this pass"
                        + (f", RPC slowed {rpc.backoff:.0f}s" if rpc.backoff > 1 else ""))
                conn.commit()
                log.info("pass: %d wallets, %d trades", len(wallets), trades)
            except Exception:
                log.exception("smart-money pass failed")
                db.beat(conn, "smart", "error", "pass failed, retrying")
                conn.commit()
                time.sleep(10)
            time.sleep(2)


if __name__ == "__main__":
    main()
