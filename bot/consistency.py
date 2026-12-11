"""Consistency: is a desk making money steadily, or riding one lucky trade?

score (0-100) blends three checks on a desk's recent results:
  profit factor   gains / losses (0.5 or less = 0 points, 2.0 or more = full 40 points)
  without best    still in profit with its single best trade removed (30 points)
  steady windows  share of time windows (2 h memecoins, 6 h crypto) that ended in profit (30 points)
60+ = consistent, 35-60 = mixed, under 35 = inconsistent. Fewer than MIN_TRADES results = too early.

Benching: a desk (not a lab desk: research retires those) whose recent live trades have a profit factor under
BENCH_PF stops buying and only shadow trades. It comes back when its shadow trades turn consistent, or when the
optimizer gives it new settings (a fresh start).
"""
import json
import time

from . import config, db

WINDOW_H = 6.0 if config.CRYPTO else 2.0
MIN_TRADES = 8
BENCH_MIN_TRADES = int(config._f("BENCH_MIN_TRADES", 10))
BENCH_PF = config._f("BENCH_PF", 0.5)
UNBENCH_MIN_TRADES = int(config._f("UNBENCH_MIN_TRADES", 8))
UNBENCH_PF = config._f("UNBENCH_PF", 1.2)


def measure(outcomes):
    """outcomes: [(exit_ts, pnl, size)]. Returns the consistency summary."""
    n = len(outcomes)
    out = {"n": n, "pnl": 0.0, "no_best": None, "pf": None, "win": None, "windows": None, "score": None,
           "verdict": "too early"}
    if not n:
        return out
    pnl = [o[1] for o in outcomes]
    tot = sum(pnl)
    gains = sum(x for x in pnl if x > 0)
    losses = -sum(x for x in pnl if x < 0)
    pf = gains / losses if losses > 0 else (99.0 if gains > 0 else None)
    no_best = tot - max(pnl) if n > 1 else tot
    buckets = {}
    for ts, p, _ in outcomes:
        k = int(ts // (WINDOW_H * 3600))
        buckets[k] = buckets.get(k, 0.0) + p
    win_share = sum(1 for v in buckets.values() if v > 0) / len(buckets)
    pf_s = max(0.0, min(1.0, ((min(pf, 3.0) if pf is not None else 0.0) - 0.5) / 1.5))
    score = round(100 * (0.4 * pf_s + 0.3 * (1.0 if no_best > 0 else 0.0) + 0.3 * win_share))
    out.update(pnl=tot, no_best=no_best, pf=pf, win=sum(x > 0 for x in pnl) / n,
               windows=[sum(1 for v in buckets.values() if v > 0), len(buckets)], score=score,
               verdict=("too early" if n < MIN_TRADES else "consistent" if score >= 60 else
                        "mixed" if score >= 35 else "inconsistent"))
    return out


def desk(conn, name, since=0.0, shadow=False, limit=40):
    """Consistency of a desk's most recent results (real trades, or its shadow trades)."""
    if shadow:
        try:
            rows = conn.execute("SELECT exit_ts, ret * size, size FROM shadow_trades WHERE strategy=? AND status='closed' "
                                "AND ret IS NOT NULL AND exit_ts >= ? ORDER BY exit_ts DESC LIMIT ?",
                                (name, since, limit)).fetchall()
        except Exception:
            rows = []
    else:
        rows = conn.execute("SELECT exit_ts, pnl_sol, size_sol FROM trades WHERE strategy=? AND status='closed' "
                            "AND size_sol > 0 AND pnl_sol IS NOT NULL AND exit_ts >= ? ORDER BY exit_ts DESC LIMIT ?",
                            (name, since, limit)).fetchall()
    return measure([tuple(r) for r in rows][::-1])


def version(conn, params_id):
    rows = conn.execute("SELECT exit_ts, pnl_sol, size_sol FROM trades WHERE params_id=? AND status='closed' "
                        "AND size_sol > 0 ORDER BY exit_ts", (params_id,)).fetchall()
    return measure([tuple(r) for r in rows])


# ---------------- benching ----------------
def bench_state(conn):
    r = conn.execute("SELECT value FROM kv WHERE key='bench'").fetchone()
    return json.loads(r[0]) if r else {}


def _settings_ts(conn, name):
    r = conn.execute("SELECT MAX(ts) FROM params_history WHERE strategy=? AND promoted=1 AND kind IN ('promote','rollback')",
                     (name,)).fetchone()
    return r[0] or 0.0


def update_bench(conn, names):
    """Bench steadily losing desks and bring back recovered ones. Returns {desk: info} for desks benched now.
    Only the trader calls this (it writes)."""
    now = time.time()
    state = bench_state(conn)
    changed = False
    for name in names:
        s = state.get(name) or {}
        fresh = max(s.get("released", 0.0), _settings_ts(conn, name))
        if not s.get("since"):  # trading: bench it if its recent live trades lose steadily
            m = desk(conn, name, since=fresh, limit=20)
            if m["n"] >= BENCH_MIN_TRADES and m["pf"] is not None and m["pf"] < BENCH_PF:
                s.update(since=now, why=f"profit factor {m['pf']:.2f} over its last {m['n']} trades "
                                        f"({m['pnl']:+.{2 if config.CRYPTO else 3}f} {config.UNIT})")
                state[name] = s
                changed = True
                db.log_event(conn, "strategy", "bench", f"{name} benched: {s['why']}. It keeps shadow trading "
                                                        f"and comes back when those turn consistent")
        else:  # benched: new settings or consistent shadow trades bring it back
            m = desk(conn, name, since=s["since"], shadow=True)
            why = None
            if _settings_ts(conn, name) > s["since"]:
                why = "the optimizer gave it new settings, fresh start"
            elif m["n"] >= UNBENCH_MIN_TRADES and m["pf"] is not None and m["pf"] >= UNBENCH_PF and (m["no_best"] or 0) > 0:
                why = f"its shadow trades recovered (profit factor {m['pf']:.2f} on {m['n']})"
            if why:
                state[name] = {"released": now}
                changed = True
                db.log_event(conn, "strategy", "unbench", f"{name} is trading again: {why}")
    if changed:
        conn.execute("INSERT INTO kv(key, value) VALUES ('bench', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (json.dumps(state),))
    return {k: v for k, v in state.items() if v.get("since")}
