"""Time machine: before a desk buys, replay the rest of that trade thousands of times using the coin's own past
candles, and get the odds of hitting the take-profit first, the stop first, a trailing-stop exit, or neither
(still open when the time limit closes it). Our own take on the "trader-timemachine" skill idea.

How a replay works:
  crypto     the coin's last 60 days of 5-minute candles from Binance. Step k of a replay draws a real past candle
             from the same time of day (+/- 2 candles), scaled to the replay's current price.
  memecoins  there is no "time of day" for a coin that is 20 minutes old, so step k draws a 1-minute candle from
             other coins that passed our filters, at the same age since launch (+/- 2 minutes).
  Inside a candle the stop is checked before the target (a candle that touches both counts as the stop).
  The exit rules are the desk's real ones: take profit, stop loss, trailing stop, time limit. Fees are included.

History check: the same rules run on real past days (crypto) or real past coins (memecoins) from the same
starting point, as a sanity line next to the simulated odds.

It is a simulation, not a prediction. Random replays have no idea what the desk's entry signal saw, so most
plans come out close to a coin flip. What it catches: plans whose target is unrealistic for this coin at this time
(mostly "neither", paying fees), and times of day / ages where the coin's own history leans against the trade.
The trader skips a plan whose replays lose more than 0.15R on average before fees, and sizes the rest 0.5x-1.5x.

Run:  python -m bot.timemachine     (keeps Binance candles fresh, re-checks open positions, records outcomes)
"""
import bisect
import json
import logging
import math
import random
import signal
import statistics
import time

import httpx

from . import config, db, strategies

log = logging.getLogger("timemachine")
BAR = 300 if config.CRYPTO else 60
WINDOW = 2
DAYS = 60
SEED = 19
REPLAYS = int(config._f("TM_REPLAYS", 2000))        # per entry check; the dashboard's deep run uses 10,000
BLOCK_R = config._f("TM_BLOCK_R", -0.15)             # skip plans whose replays lose more than this (in R, before fees)
MIN_SESSIONS = 20                                     # crypto: past days; memecoins: past coins at the same age
POOL_TTL = 600


# ---------------- data ----------------
def refresh_bars(conn, client):
    """Crypto: keep 60 days of closed 5-minute candles per coin we trade (only new candles are fetched)."""
    now, added = time.time(), 0
    for (mint,) in conn.execute("SELECT mint FROM tokens WHERE status IN ('passed','traded')").fetchall():
        last = conn.execute("SELECT MAX(ts) FROM bars WHERE mint=?", (mint,)).fetchone()[0]
        start = (last + BAR) if last else now - DAYS * 86400
        while start < now - BAR:
            r = client.get(config.BINANCE + "/api/v3/klines",
                           params={"symbol": mint, "interval": "5m", "startTime": int(start * 1000), "limit": 1000})
            kl = r.json() if r.status_code == 200 else []
            if not kl:
                break
            rows = [(mint, k[0] / 1000, float(k[1]), float(k[2]), float(k[3]), float(k[4])) for k in kl if k[6] / 1000 < now]
            conn.executemany("INSERT OR IGNORE INTO bars(mint, ts, o, h, l, c) VALUES (?,?,?,?,?,?)", rows)
            added += len(rows)
            start = kl[-1][0] / 1000 + BAR
            if len(kl) < 1000:
                break
            time.sleep(0.15)
        conn.commit()
    conn.execute("DELETE FROM bars WHERE ts < ?", (now - (DAYS + 2) * 86400,))
    conn.commit()
    return added


_cache = {}


def _crypto_pool(conn, mint):
    """{slot: [(h, l, c) ratios vs the previous close]}, {day: [(slot, h, l, c)]} for one coin."""
    key = ("c", mint)
    if key in _cache and time.time() - _cache[key][0] < POOL_TTL:
        return _cache[key][1]
    rows = conn.execute("SELECT ts, h, l, c FROM bars WHERE mint=? ORDER BY ts", (mint,)).fetchall()
    slots, days, prev = {}, {}, None
    for ts, h, l, c in rows:
        if prev and prev[1] > 0 and ts - prev[0] == BAR and 0.2 < c / prev[1] < 5:
            pc = prev[1]
            s = int(ts % 86400) // BAR
            bar = (h / pc, l / pc, c / pc)
            slots.setdefault(s, []).append(bar)
            days.setdefault(int(ts // 86400), []).append((s, *bar))
        prev = (ts, c)
    out = (slots, days)
    _cache[key] = (time.time(), out)
    return out


def _age_key(age_min):
    return int(age_min) if age_min < 240 else 240 + int(age_min - 240) // 10


def _meme_pool(conn):
    """{age key: [(h, l, c)]} and {coin: [(age key, h, l, c)]} from 1-minute candles of coins that passed our filters."""
    key = ("m",)
    if key in _cache and time.time() - _cache[key][0] < POOL_TTL:
        return _cache[key][1]
    rows = conn.execute(
        "SELECT s.mint, s.ts, s.price_usd, t.pair_created_at FROM snapshots s JOIN tokens t ON t.mint=s.mint "
        "WHERE t.status IN ('passed','traded') AND t.pair_created_at IS NOT NULL AND s.price_usd > 0 AND s.ts > ? "
        "ORDER BY s.mint, s.ts", (time.time() - 2 * 86400,)).fetchall()
    candles = {}  # (mint, minute) -> [o, h, l, c, created]
    for m, ts, p, created in rows:
        k = (m, int(ts // 60))
        c = candles.get(k)
        if c is None:
            candles[k] = [p, p, p, p, created]
        else:
            c[1], c[2], c[3] = max(c[1], p), min(c[2], p), p
    pool, coins = {}, {}
    for (m, minute), (o, h, l, c, created) in sorted(candles.items()):
        prev = candles.get((m, minute - 1))
        if not prev or prev[3] <= 0:
            continue
        pc = prev[3]
        if not 0.05 < c / pc < 10 or not 0.05 < l / pc <= h / pc < 10:
            continue  # a bad price print, not a real move
        ak = _age_key((minute * 60 - created) / 60)
        if ak < 0:
            continue
        bar = (h / pc, l / pc, c / pc)
        pool.setdefault(ak, []).append(bar)
        coins.setdefault(m, []).append((ak, *bar))
    out = (pool, coins)
    _cache[key] = (time.time(), out)
    return out


def _window(slots, s, n_slots=None):
    out = []
    for d in range(-WINDOW, WINDOW + 1):
        k = (s + d) % n_slots if n_slots else s + d
        out.extend(slots.get(k, ()))
    return out


# ---------------- replay ----------------
def _exit_path(bars, p):
    """Run the desk's exit rules over a sequence of (h, l, c) ratio candles. Returns (outcome, return, path)."""
    tp, sl = p["take_profit"], p["stop_loss"]
    tr, act = p.get("trailing_stop"), p.get("trail_activate", 0.05)
    px, peak, path = 1.0, 1.0, []
    for h, l, c in bars:
        hi, lo = px * h, px * l
        stop = 1 - sl
        trailing = bool(tr) and peak > 1 + act and peak * (1 - tr) > stop
        if trailing:
            stop = peak * (1 - tr)
        if lo <= stop:
            path.append(stop)
            return ("trail" if trailing else "stop"), stop - 1, path
        if hi >= 1 + tp:
            path.append(1 + tp)
            return "target", tp, path
        peak, px = max(peak, hi), px * c
        path.append(px)
    return "neither", px - 1, path


def plan_for(conn, mint, p, t=None, age_min=None, elapsed_min=0.0, entry=None, n=REPLAYS, seed=SEED, keep_paths=0):
    """Odds for a plan: buy `mint` now (or t) with desk settings p. elapsed_min > 0 = a position already held that long,
    with `entry` its entry price relative to now (1.0 = now). Returns a dict, or {"ok": False, "why": ...}."""
    t = t or time.time()
    left_min = max(1.0, p["max_hold_min"] - elapsed_min)
    steps = max(1, math.ceil(left_min * 60 / BAR))
    if config.CRYPTO:
        slots, days = _crypto_pool(conn, mint)
        sessions = len(days)
        s0 = int(t % 86400) // BAR + 1
        step_pools = [_window(slots, s0 + k, 86400 // BAR) for k in range(steps)]
    else:
        # memecoins swing in runs (pump, then dump), so single shuffled minutes paint a far too rosy picture.
        # Instead each replay stitches together 5-minute chunks of real coins' paths from the same age.
        _, coins = _meme_pool(conn)
        a0 = _age_key((age_min or 0) + 1)
        seqs = []
        for m, bars in coins.items():
            if m == mint:
                continue
            i = next((j for j, b in enumerate(bars) if b[0] >= a0), None)
            if i is not None and bars[i][0] - a0 <= WINDOW:
                seq = [b[1:] for b in bars[i: i + steps]]
                if len(seq) >= max(3, steps // 3):
                    seqs.append(seq)
        sessions = len(seqs)
        step_pools = None
    if sessions < MIN_SESSIONS or (step_pools is not None and any(not sp for sp in step_pools[: max(1, steps // 2)])):
        return {"ok": False, "why": f"not enough history ({sessions} {'days' if config.CRYPTO else 'past coins at this age'}, need {MIN_SESSIONS})"}
    if step_pools is not None:
        for i in range(1, len(step_pools)):  # a gap late in the plan: reuse the previous step's candles
            step_pools[i] = step_pools[i] or step_pools[i - 1]
    rng = random.Random(seed)
    short = strategies.is_short(p)  # a short is replayed on the inverted price: the coin falling = its "price" rising
    if short and entry:
        entry = 1.0 / entry
    # a position already open: express the rules relative to today's price
    if entry and entry != 1.0:
        q = dict(p)
        q["take_profit"] = max(1e-4, entry * (1 + p["take_profit"]) - 1)  # target and stop prices, relative to now
        q["stop_loss"] = max(1e-4, 1 - entry * (1 - p["stop_loss"]))
        p_run = q
    else:
        p_run = p
    counts = {"target": 0, "stop": 0, "trail": 0, "neither": 0}
    rets, paths, cols = [], [], [[] for _ in range(steps)]
    for i in range(n):
        if step_pools is not None:
            bars = [sp[rng.randrange(len(sp))] for sp in step_pools]
        else:
            bars = []
            while len(bars) < steps:
                k = len(bars)
                live = [q for q in seqs if len(q) > k] or seqs
                q = live[rng.randrange(len(live))]
                bars.extend(q[k: k + 5] or q[-1:])
            bars = bars[:steps]
        if short:
            bars = [(1 / l, 1 / h, 1 / c) for h, l, c in bars]
        out, r, path = _exit_path(bars, p_run)
        counts[out] += 1
        rets.append(r)
        last = path[-1] if path else 1.0
        for k in range(steps):
            cols[k].append(path[k] if k < len(path) else last)
        if i < keep_paths:
            paths.append([round(x, 5) for x in path])
    fee = 2 * config.FEE
    gross = statistics.fmean(rets)
    sl = p["stop_loss"]
    rr = p["take_profit"] / sl
    q = lambda col, f: sorted(col)[min(len(col) - 1, int(f * len(col)))]
    fan = [[round(q(c, f), 5) for f in (0.05, 0.25, 0.5, 0.75, 0.95)] for c in cols]
    res = {"ok": True, "replays": n, "seed": seed, "steps": steps, "bar_min": BAR // 60, "sessions": sessions,
           "p_target": counts["target"] / n, "p_stop": counts["stop"] / n, "p_trail": counts["trail"] / n,
           "p_neither": counts["neither"] / n, "p_green": sum(r > fee for r in rets) / n,
           "avg_ret": gross - fee, "avg_r": (gross - fee) / sl, "avg_r_gross": gross / sl, "rr": rr,
           "breakeven": 1 / (1 + rr), "median_end": fan[-1][2], "p5_end": fan[-1][0], "p95_end": fan[-1][4],
           "fan": fan, "paths": paths}
    res["history"] = history(conn, mint, p, t, age_min) if not elapsed_min else None
    res["verdict"] = verdict(res)
    return res


def history(conn, mint, p, t, age_min):
    """The same rules on real past days (crypto) / real past coins (memecoins), starting from the same point."""
    steps = math.ceil(p["max_hold_min"] * 60 / BAR)
    runs = []
    if config.CRYPTO:
        _, days = _crypto_pool(conn, mint)
        s0, today = int(t % 86400) // BAR + 1, int(t // 86400)
        for d, bars in days.items():
            if d >= today:
                continue
            seq = [b[1:] for b in bars if b[0] >= s0][:steps]
            nxt = days.get(d + 1, [])
            if len(seq) < steps:  # the plan runs past midnight: continue into the next day's candles
                seq += [b[1:] for b in nxt][: steps - len(seq)]
            if len(seq) >= steps * 0.8:
                runs.append(_exit_path(seq, p)[:2])
    else:
        _, coins = _meme_pool(conn)
        a0 = _age_key((age_min or 0) + 1)
        for m, bars in coins.items():
            if m == mint:
                continue
            i = next((j for j, b in enumerate(bars) if b[0] >= a0), None)
            if i is None or bars[i][0] - a0 > WINDOW:
                continue
            seq = [b[1:] for b in bars[i: i + steps]]
            if len(seq) >= max(3, steps // 3):
                runs.append(_exit_path(seq, p)[:2])
    if not runs:
        return {"n": 0}
    c = {k: sum(o == k for o, _ in runs) for k in ("target", "stop", "trail", "neither")}
    return {"n": len(runs), **c, "avg_ret": statistics.fmean(r for _, r in runs) - 2 * config.FEE}


def verdict(r):
    if not r.get("ok"):
        return "no odds"
    edge = r["avg_r_gross"]
    if edge < BLOCK_R:
        return "odds against"
    if edge > 0.15 and r["p_target"] > r["breakeven"]:
        return "odds in favour"
    return "coin flip"


# ---------------- act (called by the trader) ----------------
_recent = {}


def check(conn, name, mint, sym, snap, p):
    """Entry check. Returns (size multiplier or None to skip, result). Re-uses a result for the same desk/coin for 5 min."""
    key = (name, mint)
    hit = _recent.get(key)
    if hit and time.time() - hit[0] < 300:
        return hit[1], hit[2]
    age = None
    if not config.CRYPTO:
        row = conn.execute("SELECT pair_created_at FROM tokens WHERE mint=?", (mint,)).fetchone()
        age = (time.time() - row[0]) / 60 if row and row[0] else None
        if age is None:
            _recent[key] = (time.time(), 1.0, {"ok": False, "why": "launch time unknown"})
            return 1.0, _recent[key][2]
    try:
        res = plan_for(conn, mint, p, age_min=age)
    except Exception as e:  # never let the odds check stop the trader
        log.exception("time machine check failed")
        res = {"ok": False, "why": f"error: {e}"}
    if not res.get("ok"):
        mult = 1.0
    elif res["verdict"] == "odds against":
        mult = None
    else:  # it may always shrink a trade, but only sizes up once its past odds have matched reality
        mult = round(max(0.5, min(1.5 if calibration(conn)["trusted"] else 1.0, 1 + 1.5 * res["avg_r_gross"])), 2)
    conn.execute(
        "INSERT INTO tm_checks(ts, strategy, mint, symbol, price, params, ok, p_target, p_stop, p_trail, p_neither, avg_r, "
        "avg_r_gross, breakeven, verdict, action, hist, why) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (time.time(), name, mint, sym, snap["price_usd"], json.dumps(p), int(bool(res.get("ok"))), res.get("p_target"),
         res.get("p_stop"), res.get("p_trail"), res.get("p_neither"), res.get("avg_r"), res.get("avg_r_gross"),
         res.get("breakeven"), res.get("verdict"), "skipped" if mult is None else ("normal" if mult == 1 else f"x{mult}"),
         json.dumps(res.get("history")), res.get("why")))
    res["check_id"] = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    _recent[key] = (time.time(), mult, res)
    return mult, res


# ---------------- learn ----------------
_calib = {"ts": 0}


def calibration(conn):
    """Predicted odds vs how trades really ended (taken trades and skipped plans, whose real outcome is replayed)."""
    if time.time() - _calib["ts"] < 600:
        return _calib["v"]
    rows = conn.execute("SELECT p_target, p_stop, p_trail, p_neither, outcome, actual_ret, avg_r, params FROM tm_checks "
                        "WHERE ok=1 AND outcome IN ('target','stop','trail','neither')").fetchall()
    n = len(rows)
    out = {"n": n, "trusted": False, "rows": []}
    if n:
        for k in ("target", "stop", "trail", "neither"):
            pred = statistics.fmean(r["p_" + k] for r in rows)
            real = sum(r["outcome"] == k for r in rows) / n
            out["rows"].append({"outcome": k, "predicted": pred, "actual": real})
        out["gap"] = max(abs(x["predicted"] - x["actual"]) for x in out["rows"])
        out["trusted"] = n >= 30 and out["gap"] <= 0.10
    _calib.update(ts=time.time(), v=out)
    return out

EXIT_MAP = {"take profit": "target", "stop loss": "stop", "trailing stop": "trail"}


def record_outcomes(conn):
    for r in conn.execute("SELECT c.id, t.exit_reason, t.pnl_sol, t.size_sol FROM tm_checks c JOIN trades t ON t.id=c.trade_id "
                          "WHERE c.outcome IS NULL AND t.status='closed'").fetchall():
        reason = r["exit_reason"] or ""
        out = EXIT_MAP.get(reason) or ("neither" if reason.startswith("time exit") else "other")
        conn.execute("UPDATE tm_checks SET outcome=?, actual_ret=? WHERE id=?",
                     (out, r["pnl_sol"] / r["size_sol"] if r["size_sol"] else None, r["id"]))
    # skipped plans: what would have happened? run the rules on the real prices that followed
    for r in conn.execute("SELECT id, mint, ts, price, params FROM tm_checks WHERE action='skipped' AND outcome IS NULL "
                          "AND ts < ?", (time.time() - 60,)).fetchall():
        p = json.loads(r["params"])
        if time.time() < r["ts"] + p["max_hold_min"] * 60:
            continue
        snaps = conn.execute("SELECT price_usd FROM snapshots WHERE mint=? AND ts>? AND ts<=? AND price_usd>0 ORDER BY ts",
                             (r["mint"], r["ts"], r["ts"] + p["max_hold_min"] * 60)).fetchall()
        if len(snaps) < 3 or not r["price"]:
            conn.execute("UPDATE tm_checks SET outcome='no data' WHERE id=?", (r["id"],))
            continue
        bars, prev = [], r["price"]
        for (px,) in snaps:
            bars.append((max(px, prev) / prev, min(px, prev) / prev, px / prev))
            prev = px
        out, ret, _ = _exit_path(bars, p)
        conn.execute("UPDATE tm_checks SET outcome=?, actual_ret=? WHERE id=?", (out, ret - 2 * config.FEE, r["id"]))
    conn.commit()


def live_positions(conn):
    """Fresh odds for every open position, from its current price and the time it has left."""
    now = time.time()
    conn.execute("DELETE FROM tm_live WHERE trade_id NOT IN (SELECT id FROM trades WHERE status='open')")
    for t in conn.execute("SELECT * FROM trades WHERE status='open'").fetchall():
        p = json.loads(t["params"]) if t["params"] else None
        if not p or not t["last_price"]:
            continue
        age = None
        if not config.CRYPTO:
            row = conn.execute("SELECT pair_created_at FROM tokens WHERE mint=?", (t["mint"],)).fetchone()
            age = (now - row[0]) / 60 if row and row[0] else 0
        res = plan_for(conn, t["mint"], p, age_min=age, elapsed_min=(now - t["entry_ts"]) / 60,
                       entry=t["entry_price"] / t["last_price"], n=1000)
        res.pop("paths", None)
        conn.execute("INSERT OR REPLACE INTO tm_live(trade_id, ts, result) VALUES (?,?,?)", (t["id"], now, json.dumps(res)))
    conn.commit()


# Fresh odds for open positions (dashboard only, trades never read them). For memecoins this made the worker load the
# whole 2-day candle pool (~600 MB) a second time next to the trader's copy, for trades that last minutes: off by
# default there (offload 2026-12-10). TM_LIVE_ODDS=1 turns it back on.
LIVE_ODDS = bool(config._f("TM_LIVE_ODDS", 1.0 if config.CRYPTO else 0.0))

KEEP_DAYS = config._f("KEEP_DAYS", 62.0 if config.CRYPTO else 3.0)  # crypto keeps the 60-day Binance backfill


def housekeeping(conn):
    """Delete what nothing reads any more, so the database stays small and queries stay fast."""
    now = time.time()
    held = "(SELECT mint FROM trades WHERE status='open')"
    n = conn.execute(f"DELETE FROM snapshots WHERE ts < ? AND mint NOT IN {held}", (now - KEEP_DAYS * 86400,)).rowcount
    if not config.CRYPTO:  # coins that failed the safety checks: their price history is only needed briefly
        n += conn.execute(f"DELETE FROM snapshots WHERE ts < ? AND mint IN (SELECT mint FROM tokens WHERE status='rejected') "
                          f"AND mint NOT IN {held}", (now - 6 * 3600,)).rowcount
    conn.execute("DELETE FROM events WHERE ts < ?", (now - 3 * 86400,))
    # routine pipeline chatter (about 85% of all events: new token found, stored, rejected, re-checked, buy signals) is
    # only read by the live diagram and feed counters (last 5-10 min): keep 2 h of it, not 3 days (streamline 2026-12-11)
    conn.execute("DELETE FROM events WHERE ts < ? AND ((stage='rescreen' AND kind='check') OR (stage='collector' AND kind='store') "
                 "OR (stage='sources' AND kind='fetch') OR (stage='filter' AND kind='reject') OR (stage='strategy' AND kind='signal'))",
                 (now - 2 * 3600,))
    conn.execute("DELETE FROM equity WHERE ts < ? AND CAST(ts AS INTEGER) % 300 >= 30", (now - 86400,))  # 1 per 5 min
    conn.execute("DELETE FROM signals WHERE ts < ?", (now - 14 * 86400,))
    conn.execute("DELETE FROM smart_trades WHERE ts < ?", (now - 14 * 86400,))
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("PRAGMA optimize")
    return n


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    conn = db.connect()
    stop = {"now": False}
    signal.signal(signal.SIGINT, lambda *_: stop.update(now=True))
    signal.signal(signal.SIGTERM, lambda *_: stop.update(now=True))
    log.info("Time machine running on %s. Ctrl+C to stop.", db.DB_PATH)
    last_bars = last_house = 0
    with httpx.Client(timeout=20, headers={"user-agent": "quantling/0.1"}) as client:
        while not stop["now"]:
            config.refresh_unit_usd()
            try:
                if config.CRYPTO and time.time() - last_bars > 600:
                    last_bars = time.time()
                    log.info("candles: %d new", refresh_bars(conn, client))
                if time.time() - last_house > 3600:
                    last_house = time.time()
                    log.info("housekeeping: %d old snapshots removed", housekeeping(conn))
                if LIVE_ODDS:
                    live_positions(conn)
                record_outcomes(conn)
                n = conn.execute("SELECT COUNT(*) FROM tm_checks WHERE ts > ?", (time.time() - 3600,)).fetchone()[0]
                db.beat(conn, "timemachine", "ok", f"{n} entry checks in the last hour")
                conn.commit()
            except Exception:
                log.exception("time machine pass failed")
                db.beat(conn, "timemachine", "error", "pass failed, retrying")
                conn.commit()
            for _ in range(60):
                if stop["now"]:
                    break
                time.sleep(1)


if __name__ == "__main__":
    main()
