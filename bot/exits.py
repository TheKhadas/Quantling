"""Learned exits per desk: take profit, stop loss, trailing stop and max hold, learned from the desk's own trades.

For every desk with enough finished trades (real trades plus its shadow trades), each trade's price path after the
buy is rebuilt from the snapshots (up to 4 h, so exits later than the real one can be tried too). A grid of exit
settings around the desk's current ones is replayed on those paths with the same exit rules and sell costs the
trader uses (bot/strategies.exit_signal and fill_price).

Walk-forward: the grid is searched on the older EXIT_TRAIN share of the trades and judged on the newer ones it
never saw. Learned exits are only used when, on those unseen trades, they beat the desk's current exits by
EXIT_MARGIN a trade. Even then they move only EXIT_STEP of the way from what is in use now (no jumps), and the
next pass starts from there. With fewer than EXIT_MIN_TRADES trades, or when the test fails, the desk keeps its
current settings ('fallback'). Each desk is re-learned every EXIT_EVERY_MIN, one desk per trader cycle.

Stored in the desk_exits table; the trader overlays them on a desk's settings when it buys (the trade's own
settings are saved with it, so a later change never touches an open position).
"""
import itertools
import json
import logging
import time

from . import config, db, strategies
from .strategies import BOUNDS, exit_signal, fill_price, sane_price

log = logging.getLogger("exits")
KEYS = ("take_profit", "stop_loss", "trailing_stop", "max_hold_min")
MIN_TRADES = int(config._f("EXIT_MIN_TRADES", 30))
TRAIN = config._f("EXIT_TRAIN", 0.7)
MARGIN = config._f("EXIT_MARGIN", 0.0005 if config.CRYPTO else 0.01)
STEP = config._f("EXIT_STEP", 0.5)
EVERY_MIN = config._f("EXIT_EVERY_MIN", 30.0)
WINDOW_D = config._f("EXIT_WINDOW_D", 7.0)
MAX_TRADES = int(config._f("EXIT_MAX_TRADES", 150))   # most recent trades per desk used
PATH_MIN = 240                                        # minutes of price path rebuilt after each buy
STEP_S = 60 if config.CRYPTO else 30                  # path resolution (seconds)
CAP = 3.0                                             # returns capped at +300% so one moon can't pick the settings
TRIM = config._f("EXIT_TRIM", 0.05)                   # ...and the best 5% of trades are left out of the score
GRID = {"take_profit": (0.6, 0.8, 1.0, 1.3, 1.7), "stop_loss": (0.6, 0.8, 1.0, 1.3),
        "trailing_stop": (0.7, 1.0, 1.4), "max_hold_min": (0.5, 1.0, 2.0)}


def ensure(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS desk_exits (strategy TEXT PRIMARY KEY, ts REAL, status TEXT, params TEXT, "
                 "base TEXT, best TEXT, n INTEGER, n_test INTEGER, train REAL, test REAL, base_test REAL, why TEXT)")


def _clamp(k, v):
    lo, hi, is_int = BOUNDS.get(k, (None, None, False))
    if lo is not None:
        v = max(lo, min(hi, v))
    if k == "max_hold_min" and config.MAX_HOLD_MIN_HARD:
        v = min(v, config.MAX_HOLD_MIN_HARD)
    return int(round(v)) if is_int or k == "max_hold_min" else round(v, 4)


def samples(conn, desk, now=None):
    """[{ts, entry, size, path: [(ts, price, liq)]}] for the desk's recent finished trades and shadow trades."""
    now = now or time.time()
    since = now - WINDOW_D * 86400
    rows = conn.execute(
        "SELECT * FROM (SELECT mint, entry_ts, entry_price, size_sol AS size FROM trades WHERE strategy=? AND "
        "status='closed' AND size_sol>0 AND entry_ts>=? UNION ALL SELECT mint, entry_ts, entry_price, size FROM shadow_trades "
        "WHERE strategy=? AND status='closed' AND ret IS NOT NULL AND blocked_by != 'rotated out' AND entry_ts>=?) "
        "ORDER BY entry_ts DESC LIMIT ?", (desk, since, desk, since, MAX_TRADES)).fetchall()
    out = []
    for r in rows[::-1]:
        if not r["entry_price"]:
            continue
        path, last = [], None
        for s in conn.execute("SELECT ts, price_usd, liquidity_usd FROM snapshots WHERE mint=? AND ts>? AND ts<=? "
                              "AND price_usd>0 ORDER BY ts", (r["mint"], r["entry_ts"], r["entry_ts"] + PATH_MIN * 60)):
            b = int((s[0] - r["entry_ts"]) // STEP_S)
            if b == last:
                path[-1] = (s[0], s[1], s[2])
            else:
                path.append((s[0], s[1], s[2]))
                last = b
        if len(path) >= 2:
            out.append({"ts": r["entry_ts"], "entry": r["entry_price"], "size": r["size"] or config.POSITION_SOL,
                        "path": path})
    return out


def simulate(p, s):
    """Net return of one trade under exit settings p, replayed on its price path."""
    pos = {"entry_ts": s["ts"], "entry_price": s["entry"], "peak_price": s["entry"]}
    hold = p["max_hold_min"] * 60
    ts = price = liq = None
    good, zeros, z0 = None, 0, None  # last reading with liquidity; empty-pool readings since (strategies.pool_dead)
    for ts, raw, liq in s["path"]:
        # the same glitch filter the trader uses: before it, feed spikes made a +200% take profit look best
        price = sane_price(good, {"price_usd": raw, "liquidity_usd": liq}) if good else raw
        if liq is not None and not config.CRYPTO:
            if liq > 0:
                good, zeros, z0 = {"price_usd": price, "liquidity_usd": liq}, 0, None
            else:
                zeros, z0 = zeros + 1, z0 or ts
                if (good and zeros >= strategies.DEAD_POOL_READS and good["liquidity_usd"] >= strategies.DEAD_POOL_LIQ
                        and ts - z0 >= strategies.DEAD_POOL_S):
                    return -1.0  # pulled pool: the feed's price is stale, the position is worth nothing
        snap = {"ts": ts, "price_usd": price, "liquidity_usd": liq}
        reason = exit_signal(p, pos, snap)
        if reason:
            break
        pos["peak_price"] = strategies.best(p, pos["peak_price"], price)
        if ts - s["ts"] >= hold:
            break
    if strategies.is_short(p):
        px = strategies.close_fill(p, price, s["size"], liq) if liq else price * (1 + config.FEE)
        return min(CAP, strategies.trade_pnl(p, 1.0, s["entry"], px, (ts - s["ts"]) / 3600))
    px = fill_price(price, s["size"], liq, "sell") if liq else price * (1 - config.FEE)
    return min(CAP, px / s["entry"] - 1)


def mean(p, ss):
    """Average return a trade with the best TRIM share of results left out, so settings are picked for the typical
    trade and not for the one or two moonshots that happen to reach a far take profit (audit 2026-12-10)."""
    if not ss:
        return None
    r = sorted(simulate(p, s) for s in ss)
    k = int(len(r) * TRIM) if len(r) >= 10 else 0
    r = r[:len(r) - k] if k else r
    return sum(r) / len(r)


def grid(base):
    keys = list(GRID)
    for combo in itertools.product(*(GRID[k] for k in keys)):
        yield {k: _clamp(k, base[k] * m) for k, m in zip(keys, combo)}


def learn(conn, desk, base, prev=None, now=None):
    """One walk-forward pass for one desk. base: the desk's current settings. Returns the desk_exits row (a dict)."""
    now = now or time.time()
    prev = prev or {}
    base_x = {k: base[k] for k in KEYS if k in base}
    row = {"strategy": desk, "ts": now, "status": "fallback", "params": None, "base": base_x, "best": None,
           "n": 0, "n_test": 0, "train": None, "test": None, "base_test": None}
    if len(base_x) < len(KEYS):
        row["why"] = "desk has no exit settings to learn"
        return row
    ss = samples(conn, desk, now)
    row["n"] = len(ss)
    if len(ss) < MIN_TRADES:
        row["why"] = f"{len(ss)} of {MIN_TRADES} trades with price data: keeps its current exits"
        return row
    cut = int(len(ss) * TRAIN)
    tr, te = ss[:cut], ss[cut:]
    cur = dict(base_x, **{k: v for k, v in (prev.get("params") or {}).items() if k in KEYS}) \
        if prev.get("status") == "learned" else dict(base_x)
    full = lambda x: dict(base, **x)  # other settings (trail_activate, be_arm...) stay as the desk has them
    best, best_m = None, None
    for g in grid(cur):
        m = mean(full(g), tr)
        if best_m is None or m > best_m:
            best, best_m = g, m
    test_best = mean(full(best), te)
    test_base = mean(full(base_x), te)
    test_cur = mean(full(cur), te)
    row.update(n_test=len(te), train=best_m, best=best, base_test=test_base)
    if test_best - test_base >= MARGIN:
        new = {k: _clamp(k, cur[k] + STEP * (best[k] - cur[k])) for k in KEYS}
        test_new = mean(full(new), te)
        if test_new - test_base >= MARGIN / 2:
            row.update(status="learned", params=new, test=test_new,
                       why=f"on {len(te)} unseen trades: {100 * test_new:+.2f}% a trade vs {100 * test_base:+.2f}% "
                           f"with its current exits (best found {100 * test_best:+.2f}%, moving half way)")
            return row
    if prev.get("status") == "learned" and test_cur - test_base >= MARGIN / 2:  # the exits in use still hold up
        row.update(status="learned", params=cur, test=test_cur,
                   why=f"kept: {100 * test_cur:+.2f}% a trade on {len(te)} unseen trades vs {100 * test_base:+.2f}%")
        return row
    row.update(test=test_base, why=f"best on older trades did {100 * test_best:+.2f}% a trade on {len(te)} unseen ones vs "
                                   f"{100 * test_base:+.2f}% with its current exits: not enough to switch")
    return row


def save(conn, row, prev=None):
    prev = prev or {}
    conn.execute("INSERT INTO desk_exits(strategy, ts, status, params, base, best, n, n_test, train, test, base_test, why) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(strategy) DO UPDATE SET ts=excluded.ts, status=excluded.status, "
                 "params=excluded.params, base=excluded.base, best=excluded.best, n=excluded.n, n_test=excluded.n_test, "
                 "train=excluded.train, test=excluded.test, base_test=excluded.base_test, why=excluded.why",
                 (row["strategy"], row["ts"], row["status"], json.dumps(row["params"]) if row["params"] else None,
                  json.dumps(row["base"]), json.dumps(row["best"]) if row["best"] else None, row["n"], row["n_test"],
                  row["train"], row["test"], row["base_test"], row["why"]))
    if row["status"] != prev.get("status") or (row["status"] == "learned" and row["params"] != prev.get("params")):
        if row["status"] == "learned":
            p = row["params"]
            db.log_event(conn, "strategy", "exits", f"{row['strategy']} exits learned: take profit {100 * p['take_profit']:.1f}%, "
                         f"stop {100 * p['stop_loss']:.1f}%, trail {100 * p['trailing_stop']:.1f}%, hold "
                         f"{p['max_hold_min']} min ({row['why']})")
        elif prev.get("status") == "learned":
            db.log_event(conn, "strategy", "exits", f"{row['strategy']} back to its own exits: {row['why']}")


def load(conn):
    """{desk: row} with params/base/best parsed."""
    try:
        rows = conn.execute("SELECT * FROM desk_exits").fetchall()
    except Exception:
        return {}
    out = {}
    for r in rows:
        d = dict(r)
        for k in ("params", "base", "best"):
            d[k] = json.loads(d[k]) if d.get(k) else None
        out[d["strategy"]] = d
    return out


def apply(p, row):
    """A desk's settings with its learned exits on top (unchanged when it has none)."""
    if not row or row.get("status") != "learned" or not row.get("params"):
        return p
    return strategies.coherent(dict(p, **{k: v for k, v in row["params"].items() if k in KEYS}))


def due(state, names, now=None):
    """The desk most overdue for a pass, or None."""
    now = now or time.time()
    late = [(state.get(n, {}).get("ts") or 0, n) for n in names if now - (state.get(n, {}).get("ts") or 0) > EVERY_MIN * 60]
    return min(late)[1] if late else None


def step(conn, params, state, now=None):
    """Learn exits for one overdue desk. params: {desk: current settings}. Returns the updated state."""
    name = due(state, list(params), now)
    if not name:
        return state
    t0 = time.time()
    prev = state.get(name) or {}
    try:
        row = learn(conn, name, params[name], prev, now)
    except Exception:
        log.exception("exit learning failed for %s", name)
        row = dict(prev, ts=now or time.time(), strategy=name)
        state[name] = row
        return state
    save(conn, row, prev)
    state[name] = row
    log.info("exits %s: %s (%.1fs)", name, row["status"], time.time() - t0)
    return state


if __name__ == "__main__":
    from .backtest import current_versions
    from . import learning
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    c = db.connect()
    ensure(c)
    vs = current_versions(c, learning.current_regime(c))
    vs.update(learning.lab_desks(c))
    st = load(c)
    for n, (_, p) in vs.items():
        r = learn(c, n, p, st.get(n))
        print(f"{n:20s} {r['status']:9s} n={r['n']:3d}  {r.get('params') or ''}  {r['why']}")
