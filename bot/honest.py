"""Honest paper P/L and the go/no-go bar (see GO_NO_GO.md). Read-only: raw trade records are never rewritten.

Real-fill cost: the executor's dryrun desks ask Jupiter for a real quote on every paper buy and sell. gap_bps is how
much worse (negative) or better the real fill was than the paper fill. The honest adjustment charges every closed
paper trade the measured average round-trip gap (buy + sell, never a bonus) on its stake. It is re-measured as dryrun
orders accumulate, so it moves as evidence comes in.
"""
import math
import time

from . import config, db

# The bar (keep in step with GO_NO_GO.md)
MIN_TRADES = 150
MIN_DAYS = 3
MAX_DD = 0.20
TOP_CUT = 0.05
DRYRUN_MIN_ORDERS = 20
DRYRUN_MAX_GAP_BPS = 100       # real round trip may be at most 1% worse than paper
DEFAULT_COST = 0.01            # until there are dryrun quotes: assume 1% per round trip
_cache = {"ts": 0.0, "v": None}


def _mean(x):
    return sum(x) / len(x) if x else None


def measured_cost():
    """Average real-vs-paper gap from dryrun quotes, both legs. -> dict (rate = share of stake lost per trade)."""
    try:
        e = db.connect_exec(readonly=True)
        rows = e.execute("SELECT strategy, side, gap_bps FROM orders WHERE gap_bps IS NOT NULL AND mode='dryrun'").fetchall()
        e.close()
    except Exception:
        rows = []
    buys = [r["gap_bps"] for r in rows if r["side"] == "buy"]
    sells = [r["gap_bps"] for r in rows if r["side"] == "sell"]
    def trim(x):
        x = sorted(x); k = len(x) // 10
        return _mean(x[k:len(x) - k]) if x else None
    if len(buys) >= 10 and len(sells) >= 10:
        rate = max(0.0, -(_mean(buys) + _mean(sells)) / 1e4)
        src = "dryrun"
    else:
        rate, src = DEFAULT_COST, "default"
    per_desk = {}
    for r in rows:
        per_desk.setdefault(r["strategy"], {"buy": [], "sell": []})[r["side"]].append(r["gap_bps"])
    return {"rate": rate, "source": src, "n_buy": len(buys), "n_sell": len(sells),
            "buy_bps": _mean(buys), "sell_bps": _mean(sells),
            "typical_rate": max(0.0, -((trim(buys) or 0) + (trim(sells) or 0)) / 1e4) if buys and sells else None,
            "desks": {k: {"n": len(v["buy"]) + len(v["sell"]),
                          "gap_bps": (_mean(v["buy"]) or 0) + (_mean(v["sell"]) or 0)} for k, v in per_desk.items()}}


def _max_dd(pnls, start):
    eq = peak = start
    dd = 0.0
    for p in pnls:
        eq += p
        peak = max(peak, eq)
        dd = max(dd, (peak - eq) / peak if peak > 0 else 1.0)
    return dd


def desk_report(conn, cost=None):
    """{desk: raw and honest P/L, and each go/no-go check} for every paper desk (trader and pipeline)."""
    cost = cost or measured_cost()
    rate = cost["rate"]
    rows = [(r[0], r[1], r[2], r[3]) for r in conn.execute(
        "SELECT strategy, exit_ts, pnl_sol, size_sol FROM trades WHERE status='closed' ORDER BY exit_ts")]
    try:
        rows += [(r[0], r[1], r[2], r[3]) for r in conn.execute(
            "SELECT desk, exit_ts, pnl_sol, size_sol FROM pipeline_trades WHERE status='closed' ORDER BY exit_ts")]
    except Exception:
        pass
    by = {}
    for desk, ts, pnl, size in rows:
        by.setdefault(desk, []).append((ts or 0, pnl or 0.0, size or 0.0))
    out = {}
    for desk, ts_ in by.items():
        ts_.sort()
        hon = [p - rate * s for _, p, s in ts_]
        n = len(ts_)
        days = len({time.strftime("%Y-%m-%d", time.gmtime(t)) for t, _, _ in ts_})
        cut = math.ceil(TOP_CUT * n) if n else 0
        ex_top = sum(sorted(hon, reverse=True)[cut:])
        dd = _max_dd(hon, config.START_EQUITY_SOL)
        dr = cost["desks"].get(desk)
        checks = [
            ("trades", n >= MIN_TRADES, f"{n}/{MIN_TRADES} trades"),
            ("days", days >= MIN_DAYS, f"{days}/{MIN_DAYS} days"),
            ("honest", sum(hon) > 0, f"honest P/L {sum(hon):+.3f}"),
            ("no_top5", ex_top > 0, f"without top 5% {ex_top:+.3f}"),
            ("drawdown", dd < MAX_DD, f"drawdown {100 * dd:.1f}% (< {100 * MAX_DD:.0f}%)"),
            ("dryrun", bool(dr) and dr["n"] >= DRYRUN_MIN_ORDERS and dr["gap_bps"] >= -DRYRUN_MAX_GAP_BPS,
             f"dryrun {dr['n']} quotes, gap {dr['gap_bps']:+.0f} bps" if dr else "no dryrun quotes"),
        ]
        passed = sum(1 for c in checks if c[1])
        out[desk] = {"trades": n, "days": days, "pnl": sum(p for _, p, _ in ts_), "honest": sum(hon),
                     "honest_ex_top": ex_top, "max_dd": dd, "passed": passed, "total": len(checks),
                     "go": passed == len(checks), "checks": [{"id": a, "ok": b, "text": c} for a, b, c in checks]}
    return out


def report(conn, ttl=30):
    if _cache["v"] is None or time.time() - _cache["ts"] > ttl:
        cost = measured_cost()
        desks = desk_report(conn, cost)
        _cache["v"] = {"cost": {k: v for k, v in cost.items() if k != "desks"}, "desks": desks,
                       "total_raw": sum(d["pnl"] for d in desks.values()),
                       "total_honest": sum(d["honest"] for d in desks.values())}
        _cache["ts"] = time.time()
    return _cache["v"]
