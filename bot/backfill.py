"""Memecoin history: months of pump.fun graduations with their first hours of 1-minute price action.

Every pump.fun coin that graduates is moved into a PumpSwap pool by one migration account, so walking that
account's signatures backwards on Solana lists every graduation (~900 a day). For each one we find its pool
(DexScreener) and pull its first HOURS of 1-minute candles (GeckoTerminal, free, ~10 calls a minute).
Stored in data/history.db, separate from the live database. Newest first, then further back, ~14k coins a day.

Candles have no buy/sell counts or liquidity, so load() rebuilds snapshot-like rows:
  buys_m5 / sells_m5   unknown (None): an up/down-volume stand-in only matched real buy/sell ratios with a rank
                       correlation of 0.31 on 13,700 live points, so buy-ratio checks are skipped on history
  liquidity_usd        constant-product estimate from price (pump.fun pools start with the same reserves)

Paper trading research only: reads public data, never touches a wallet.

Run:  python -m bot.backfill             (the keeper runs it)
      python -m bot.backfill --status    (how much history there is)
"""
import argparse
import json
import logging
import math
import signal
import sqlite3
import time
from pathlib import Path

import httpx

from . import config

DB = Path(__file__).resolve().parent.parent / "data" / "history.db"
RPC = "https://api.mainnet-beta.solana.com"
MIGRATION = "39azUYFWPz3VHgKCf3VChUwbpURdCHRxjWVowf5jUJjg"  # pump.fun's migration authority (graduations)
WSOL = "So11111111111111111111111111111111111111112"
DEX_TOKENS = "https://api.dexscreener.com/tokens/v1/solana/{}"
GECKO = "https://api.geckoterminal.com/api/v2/networks/solana/pools/{}/ohlcv/minute"
HOURS = 6                 # first hours of each coin we keep
GECKO_GAP = 6.5           # seconds between GeckoTerminal calls (keyless limit is ~10 a minute)
MAX_DAYS = 180            # GeckoTerminal's free candles go back ~6 months
H = {"User-Agent": "quantling/0.1"}
log = logging.getLogger("backfill")

SCHEMA = """
CREATE TABLE IF NOT EXISTS sigs (sig TEXT PRIMARY KEY, ts REAL, done INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_sigs_todo ON sigs(done, ts);
CREATE TABLE IF NOT EXISTS launches (
    mint TEXT PRIMARY KEY, sig TEXT, mig_ts REAL, pool TEXT, dex TEXT, symbol TEXT, created_ts REAL,
    status TEXT DEFAULT 'new',      -- new | pooled | done | empty | nopool | error
    bars INTEGER, fetched_ts REAL, liq0 REAL, peak REAL, low REAL, last REAL, rug INTEGER
);
CREATE INDEX IF NOT EXISTS idx_launch_status ON launches(status, mig_ts);
CREATE INDEX IF NOT EXISTS idx_launch_created ON launches(created_ts);
CREATE TABLE IF NOT EXISTS hbars (mint TEXT, ts REAL, o REAL, h REAL, l REAL, c REAL, v REAL, PRIMARY KEY (mint, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS solusd (ts REAL PRIMARY KEY, price REAL);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""


def connect(path=None):
    c = sqlite3.connect(str(path or DB), timeout=120)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(SCHEMA)
    return c


def kv(c, key, value=None):
    if value is None:
        r = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return r[0] if r else None
    c.execute("INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


class Net:
    def __init__(self):
        self.http = httpx.Client(headers=H, timeout=30)
        self.last_gecko = 0.0

    def rpc(self, method, params, tries=5):
        for i in range(tries):
            try:
                r = self.http.post(RPC, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
                if r.status_code == 429:
                    time.sleep(2 + 3 * i)
                    continue
                j = r.json()
                if "error" in j:
                    time.sleep(1 + i)
                    continue
                return j.get("result")
            except Exception:
                time.sleep(2 + i)
        return None

    def gecko(self, pool, before, limit):
        for i in range(5):
            wait = self.last_gecko + GECKO_GAP - time.time()
            if wait > 0:
                time.sleep(wait)
            self.last_gecko = time.time()
            try:
                r = self.http.get(GECKO.format(pool), params={"aggregate": 1, "before_timestamp": int(before),
                                                              "limit": limit, "currency": "usd", "token": "base"})
            except Exception:
                time.sleep(5)
                continue
            if r.status_code == 429:
                time.sleep(30 * (i + 1))
                continue
            if r.status_code == 404:
                return []
            if r.status_code != 200:
                time.sleep(10)
                continue
            return r.json()["data"]["attributes"]["ohlcv_list"]
        return None


# ---------------- 1. list graduations ----------------
def discover(c, net, pages=1):
    """Newest graduations first (catch up), then keep paging further back. Returns new signatures found."""
    found = 0
    # catch up from the top until we meet signatures we already have
    before = None
    for _ in range(20):
        res = net.rpc("getSignaturesForAddress", [MIGRATION, {"limit": 1000, **({"before": before} if before else {})}])
        if not res:
            break
        new = [(r["signature"], r["blockTime"]) for r in res if not r["err"] and r.get("blockTime")]
        n0 = c.total_changes
        c.executemany("INSERT OR IGNORE INTO sigs(sig, ts) VALUES (?, ?)", new)
        added = c.total_changes - n0
        found += added
        c.commit()
        before = res[-1]["signature"]
        if added < len(new) or kv(c, "oldest_sig") is None:
            if kv(c, "oldest_sig") is None:
                kv(c, "oldest_sig", before)
            break
    # then reach further into the past
    oldest = kv(c, "oldest_sig")
    floor = time.time() - MAX_DAYS * 86400
    for _ in range(pages):
        res = net.rpc("getSignaturesForAddress", [MIGRATION, {"limit": 1000, "before": oldest}])
        if not res:
            break
        new = [(r["signature"], r["blockTime"]) for r in res if not r["err"] and r.get("blockTime")]
        n0 = c.total_changes
        c.executemany("INSERT OR IGNORE INTO sigs(sig, ts) VALUES (?, ?)", new)
        found += c.total_changes - n0
        oldest = res[-1]["signature"]
        kv(c, "oldest_sig", oldest)
        c.commit()
        if res[-1].get("blockTime", 0) < floor:
            break
    c.commit()
    return found


# ---------------- 2. which coin, which pool ----------------
def resolve(c, net, n=30):
    """Turn graduation transactions into coins with their PumpSwap pool."""
    floor = time.time() - MAX_DAYS * 86400
    todo = c.execute("SELECT sig, ts FROM sigs WHERE done=0 AND ts>? ORDER BY ts DESC LIMIT ?", (floor, n)).fetchall()
    mints, seen = {}, []
    for s in todo:
        tx = net.rpc("getTransaction", [s["sig"], {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}])
        if tx is None:
            continue
        seen.append((s["sig"],))  # written below in one go: no write lock held during network calls
        bal = (tx.get("meta") or {}).get("postTokenBalances") or []
        for b in bal:
            m = b.get("mint")
            if m and m != WSOL:
                mints.setdefault(m, (s["sig"], s["ts"]))
        time.sleep(0.5)  # public RPC: bursts get throttled
    c.executemany("UPDATE sigs SET done=1 WHERE sig=?", seen)
    c.commit()
    if not mints:
        return 0
    for m, (sig, ts) in mints.items():
        c.execute("INSERT OR IGNORE INTO launches(mint, sig, mig_ts) VALUES (?, ?, ?)", (m, sig, ts))
    c.commit()
    pairs = {}
    keys = list(mints)
    for i in range(0, len(keys), 30):
        try:
            r = net.http.get(DEX_TOKENS.format(",".join(keys[i:i + 30])))
            for p in r.json() if r.status_code == 200 else []:
                base = (p.get("baseToken") or {}).get("address")
                if base in mints and (p.get("quoteToken") or {}).get("address") == WSOL:
                    old = pairs.get(base)
                    if not old or (p.get("dexId") == "pumpswap" and old.get("dexId") != "pumpswap"):
                        pairs[base] = p
        except Exception:
            log.exception("dexscreener lookup failed")
        time.sleep(0.3)
    for m in keys:
        p = pairs.get(m)
        if p:
            c.execute("UPDATE launches SET pool=?, dex=?, symbol=?, created_ts=?, status='pooled' WHERE mint=? AND status='new'",
                      (p["pairAddress"], p.get("dexId"), (p.get("baseToken") or {}).get("symbol"),
                       created if abs((created := (p.get("pairCreatedAt") or 0) / 1000) - mints[m][1]) < 6 * 3600
                       else mints[m][1], m))  # pool opened at graduation; a far-off date means another, older pool
        else:
            c.execute("UPDATE launches SET status='nopool' WHERE mint=? AND status='new'", (m,))
    c.commit()
    return len(mints)


# ---------------- 3. first hours of candles ----------------
def fetch_bars(c, net, n=10):
    ripe = time.time() - HOURS * 3600 - 600
    todo = c.execute("SELECT mint, pool, created_ts FROM launches WHERE status='pooled' AND created_ts < ? "
                     "ORDER BY created_ts DESC LIMIT ?", (ripe, n)).fetchall()
    for L in todo:
        start = L["created_ts"]
        bars = net.gecko(L["pool"], start + HOURS * 3600 + 60, HOURS * 60 + 1)
        if bars is None:
            c.execute("UPDATE launches SET status='error', fetched_ts=? WHERE mint=?", (time.time(), L["mint"]))
            continue
        bars = [b for b in bars if start - 120 <= b[0] <= start + HOURS * 3600]
        c.executemany("INSERT OR IGNORE INTO hbars(mint, ts, o, h, l, c, v) VALUES (?,?,?,?,?,?,?)",
                      [(L["mint"], b[0], b[1], b[2], b[3], b[4], b[5]) for b in bars])
        if bars:
            bars.sort()
            p0 = bars[0][1] or bars[0][4]
            peak = max(b[2] for b in bars)
            low_after_peak = min(b[3] for b in bars if b[0] >= next(x[0] for x in bars if x[2] == peak))
            rug = int(peak > 0 and low_after_peak / peak < 0.1)  # gave back 90%+ of its peak inside the window
            c.execute("UPDATE launches SET status='done', bars=?, fetched_ts=?, peak=?, low=?, last=?, rug=? WHERE mint=?",
                      (len(bars), time.time(), peak / p0 - 1 if p0 else None, min(b[3] for b in bars) / p0 - 1 if p0 else None,
                       bars[-1][4] / p0 - 1 if p0 else None, rug, L["mint"]))
        else:
            c.execute("UPDATE launches SET status='empty', bars=0, fetched_ts=? WHERE mint=?", (time.time(), L["mint"]))
        c.commit()
    return len(todo)


def sol_prices(c, net):
    """Hourly SOL/USD for the liquidity estimate (Binance public data)."""
    last = c.execute("SELECT MAX(ts) FROM solusd").fetchone()[0] or (time.time() - MAX_DAYS * 86400)
    if time.time() - last < 3600:
        return
    start = int(last * 1000) + 1
    while start < time.time() * 1000 - 3600_000:
        try:
            r = net.http.get(f"{config.BINANCE}/api/v3/klines", params={"symbol": "SOLUSDT", "interval": "1h",
                                                                         "startTime": start, "limit": 1000})
            k = r.json()
        except Exception:
            return
        if not k:
            break
        c.executemany("INSERT OR IGNORE INTO solusd(ts, price) VALUES (?, ?)", [(x[0] / 1000, float(x[4])) for x in k])
        start = k[-1][0] + 1
        c.commit()


# ---------------- loading for backtests ----------------
K_POOL = None


def pool_k(c):
    """Constant-product k (SOL x tokens) of a fresh pump.fun pool, learned from live snapshots (kv) or the default."""
    global K_POOL
    if K_POOL is None:
        v = kv(c, "pool_k")
        K_POOL = float(v) if v else 85.0 * 206_900_000  # ~85 SOL against ~207M tokens at graduation
    return K_POOL


def sol_at(c, ts, _cache={}):
    h = int(ts // 3600) * 3600
    if h not in _cache:
        r = c.execute("SELECT price FROM solusd WHERE ts<=? ORDER BY ts DESC LIMIT 1", (h,)).fetchone()
        _cache[h] = r[0] if r else config.UNIT_USD
    return _cache[h]


def snaps_from_bars(c, mint, created, bars):
    """1-minute candles -> the snapshot dicts strategies and backtests use."""
    out, k = [], pool_k(c)
    for i, b in enumerate(bars):
        ts, o, h, l, cl, v = b
        w5 = [x for x in bars[max(0, i - 4):i + 1] if x[0] > ts - 300]
        w60 = [x for x in bars[max(0, i - 59):i + 1] if x[0] > ts - 3600]
        up = sum(x[5] for x in w5 if x[4] >= x[1])
        dn = sum(x[5] for x in w5 if x[4] < x[1])
        p5 = next((x[4] for x in reversed(bars[:i]) if x[0] <= ts - 300), bars[0][1])
        p60 = next((x[4] for x in reversed(bars[:i]) if x[0] <= ts - 3600), bars[0][1])
        sol = sol_at(c, ts)
        liq = 2 * math.sqrt(k * max(cl, 0) * sol) if cl and cl > 0 else None
        out.append({"ts": ts + 60, "price_usd": cl, "liquidity_usd": liq, "fdv_usd": cl * 1e9 if cl else None,
                    "vol_m5": sum(x[5] for x in w5), "vol_h1": sum(x[5] for x in w60),
                    "buys_m5": None, "sells_m5": None, "up_vol_m5": up, "down_vol_m5": dn,  # no trade counts in candles
                    "change_m5": 100 * (cl / p5 - 1) if p5 else None, "change_h1": 100 * (cl / p60 - 1) if p60 else None,
                    "pair_created_at": created, "hist": 1})
    return out


def load(since, until=None, limit=None, min_liq=None, seed=7, path=None):
    """{mint: [snapshot, ...]} of history launches created in [since, until). limit samples coins at random
    (same seed = same sample), so long windows stay fast. Coins whose estimated starting liquidity is under
    min_liq (default: the live safety filter) are left out, like live tokens that never pass safety."""
    if not Path(path or DB).exists():
        return {}
    c = connect(path)
    until = until or time.time()
    min_liq = config.MIN_LIQUIDITY_USD if min_liq is None and hasattr(config, "MIN_LIQUIDITY_USD") else (min_liq or 0)
    mints = [r[0] for r in c.execute("SELECT mint FROM launches WHERE status='done' AND created_ts>=? AND created_ts<? "
                                     "ORDER BY mint", (since, until))]
    if limit and len(mints) > limit:
        import random
        mints = random.Random(seed).sample(mints, limit)
    out = {}
    for m in mints:
        L = c.execute("SELECT created_ts FROM launches WHERE mint=?", (m,)).fetchone()
        bars = [tuple(r) for r in c.execute("SELECT ts, o, h, l, c, v FROM hbars WHERE mint=? ORDER BY ts", (m,))]
        if len(bars) < 10:
            continue
        s = snaps_from_bars(c, m, L[0], bars)
        if min_liq and (s[0]["liquidity_usd"] or 0) < min_liq:
            continue
        out["h:" + m] = s
    c.close()
    return out


def tuning_slices(before, seed=None):
    """Extra tuning slices for the optimizer and research (memecoins): history coins launched before `before`
    (the start of the live window), split by launch date into HIST_SLICES groups. [] until enough is stored."""
    if config.CRYPTO or config.HIST_COINS <= 0 or not DB.exists():
        return []
    c = connect()
    n, lo = c.execute("SELECT COUNT(*), MIN(created_ts) FROM launches WHERE status='done' AND created_ts>=? AND created_ts<?",
                      (before - config.HIST_DAYS * 86400, before)).fetchone()
    c.close()
    if not n or n < config.HIST_MIN_COINS:
        return []
    k = max(1, config.HIST_SLICES)
    edges = [lo + (before - lo) * i / k for i in range(k + 1)]
    seed = seed if seed is not None else int(time.time() // 3600)  # new sample every hour, same within a run
    per = max(20, config.HIST_COINS // k)
    return [p for p in (load(a, b, limit=per, seed=seed + i) for i, (a, b) in enumerate(zip(edges, edges[1:]))) if p]


def status(c):
    st = {r[0]: r[1] for r in c.execute("SELECT status, COUNT(*) FROM launches GROUP BY 1")}
    span = c.execute("SELECT MIN(created_ts), MAX(created_ts), COUNT(*), SUM(rug) FROM launches WHERE status='done'").fetchone()
    sigs = c.execute("SELECT COUNT(*), SUM(done), MIN(ts) FROM sigs").fetchone()
    return {"launches": st, "done": span[2], "rugs": span[3] or 0,
            "from": span[0], "to": span[1], "bars": c.execute("SELECT COUNT(*) FROM hbars").fetchone()[0],
            "graduations_listed": sigs[0], "resolved": sigs[1] or 0,
            "listed_back_to": sigs[2]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    c = connect()
    if a.status:
        s = status(c)
        for k in ("from", "to", "listed_back_to"):
            if s.get(k):
                s[k] = time.strftime("%Y-%m-%d %H:%M", time.localtime(s[k]))
        print(json.dumps(s, indent=2))
        return
    stop = {"now": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(now=True))
    log.info("history backfill running into %s", DB)
    import threading

    def lister():  # graduations -> coins + pools (Solana RPC + DexScreener)
        c2, net2, last_disc = connect(), Net(), 0
        while not stop["now"]:
            try:
                if time.time() - last_disc > 600:
                    sol_prices(c2, net2)
                    log.info("graduations listed: +%d", discover(c2, net2, pages=2))
                    last_disc = time.time()
                backlog = c2.execute("SELECT COUNT(*) FROM launches WHERE status='pooled'").fetchone()[0]
                if backlog < 500 and resolve(c2, net2, 30):
                    continue
                time.sleep(20)
            except Exception:
                log.exception("listing failed")
                time.sleep(30)

    threading.Thread(target=lister, daemon=True).start()
    net = Net()
    while not stop["now"]:  # candles (GeckoTerminal, the slow part)
        try:
            if fetch_bars(c, net, 10) == 0:
                time.sleep(20)
            if time.time() - float(kv(c, "status_log") or 0) > 900:
                kv(c, "status_log", time.time())
                c.commit()
                s = status(c)
                log.info("history: %d coins done (%d rugs), %d bars, %d waiting", s["done"], s["rugs"], s["bars"],
                         s["launches"].get("pooled", 0))
        except Exception:
            log.exception("candles step failed")
            time.sleep(30)


if __name__ == "__main__":
    main()
