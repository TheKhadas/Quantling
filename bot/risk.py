"""Account-wide guardrails that sit above every desk (paper trading only).

1. one position per coin across all desks (no doubling up on the same coin through two desks)
2. daily loss limit: once today's result (closed trades since local midnight + open positions marked to market)
   is worse than the limit, buying pauses until midnight. Selling never pauses.
3. exposure cap: the total size of open positions can't go above the cap.
"""
import datetime as dt
import time

from . import config


def day_start(now=None):
    d = dt.datetime.fromtimestamp(now or time.time())
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def old_pool_guard(conn, now=None):
    """Memecoins: should buys on pools older than OLD_POOL_MIN be blocked? Decided from evidence, checked again
    every run: real trades on old pools (made while the guard was off) plus the old-pool buys it blocked (shadow trades),
    against real trades on younger pools. {'on': bool, 'why': str, ...}"""
    import statistics
    now = now or time.time()
    since = now - config.OLD_POOL_DAYS * 86400
    cut = config.OLD_POOL_MIN * 60
    old, young = [], []
    for ret, age in conn.execute(
            "SELECT t.pnl_sol / t.size_sol, t.entry_ts - k.pair_created_at FROM trades t JOIN tokens k ON k.mint=t.mint "
            "WHERE t.status='closed' AND t.size_sol>0 AND t.exit_ts>=? AND k.pair_created_at IS NOT NULL "
            "AND COALESCE(t.exit_reason, '') NOT LIKE 'rotated out%'", (since,)):
        (old if age > cut else young).append(ret)
    try:
        blocked = [r[0] for r in conn.execute("SELECT ret FROM shadow_trades WHERE blocked_by='old pool' AND status='closed' "
                                              "AND exit_ts>=? AND ret IS NOT NULL", (since,))]
    except Exception:
        blocked = []
    allold = old + blocked
    out = {"n_old": len(allold), "n_blocked": len(blocked), "n_young": len(young), "min_age": config.OLD_POOL_MIN,
           "avg_old": statistics.fmean(allold) if allold else None, "avg_young": statistics.fmean(young) if young else None}
    if len(allold) < config.OLD_POOL_MIN_TRADES or len(young) < config.OLD_POOL_MIN_TRADES:
        out.update(on=False, why=f"collecting evidence ({len(allold)} old-pool / {len(young)} young-pool trades)")
    elif len(blocked) >= 20 and statistics.fmean(blocked) > out["avg_young"]:
        out.update(on=False, why=f"the old-pool buys it blocked averaged {100 * statistics.fmean(blocked):+.1f}%, "
                                 f"better than young pools ({100 * out['avg_young']:+.1f}%)")
    elif out["avg_old"] < 0 and out["avg_old"] < out["avg_young"] - 0.03:
        out.update(on=True, why=f"buys on pools over {config.OLD_POOL_MIN:g} min old average {100 * out['avg_old']:+.1f}% "
                                f"({len(allold)} trades) vs {100 * out['avg_young']:+.1f}% on younger pools")
    else:
        out.update(on=False, why=f"old pools ({100 * out['avg_old']:+.1f}%) don't do clearly worse than young ones "
                                 f"({100 * out['avg_young']:+.1f}%)")
    return out


def venue_guard(conn, now=None):
    """Memecoins: pool types (DEX) to stay away from because their buys keep rugging. {dex: {...}} for every DEX we
    traded, each with on/off and why. Real trades plus the buys the guard blocked (shadow trades), so a venue that
    cleans up gets reopened."""
    now = now or time.time()
    since = now - config.RUG_VENUE_DAYS * 86400
    rug = "(exit_reason LIKE 'liquidity pulled%' OR {r} <= -0.6)"
    out = {}
    q = ("SELECT k.dex, COUNT(*), SUM(CASE WHEN " + rug.format(r="t.pnl_sol / t.size_sol") + " THEN 1 ELSE 0 END), "
         "AVG(t.pnl_sol / t.size_sol) FROM trades t JOIN tokens k ON k.mint=t.mint WHERE t.status='closed' AND t.size_sol>0 "
         "AND t.exit_ts>=? AND COALESCE(t.exit_reason,'') NOT LIKE 'rotated out%' GROUP BY k.dex")
    for dex, n, r, a in conn.execute(q, (since,)):
        out[dex or "?"] = {"n": n, "rugs": r or 0, "avg": a, "blocked_n": 0, "blocked_rugs": 0}
    try:
        qs = ("SELECT k.dex, COUNT(*), SUM(CASE WHEN " + rug.format(r="s.ret") + " THEN 1 ELSE 0 END), AVG(s.ret) "
              "FROM shadow_trades s JOIN tokens k ON k.mint=s.mint WHERE s.blocked_by='risky venue' AND s.status='closed' "
              "AND s.exit_ts>=? GROUP BY k.dex")
        for dex, n, r, a in conn.execute(qs, (since,)):
            v = out.setdefault(dex or "?", {"n": 0, "rugs": 0, "avg": None})
            v.update(blocked_n=n, blocked_rugs=r or 0, blocked_avg=a)
    except Exception:
        pass
    for dex, v in out.items():
        n, r = v["n"] + v["blocked_n"], v["rugs"] + v["blocked_rugs"]
        rate = r / n if n else 0
        v["rate"] = rate
        if v["blocked_n"] >= config.RUG_VENUE_MIN and v["blocked_rugs"] / v["blocked_n"] < config.RUG_VENUE_RATE / 2:
            v.update(on=False, why=f"the {dex} buys it blocked stopped rugging ({v['blocked_rugs']} of {v['blocked_n']})")
        elif n >= config.RUG_VENUE_MIN and rate >= config.RUG_VENUE_RATE:
            v.update(on=True, why=f"{r} of {n} buys on {dex} pools rugged ({100 * rate:.0f}%) in the last {config.RUG_VENUE_DAYS:g} days")
        else:
            v.update(on=False, why=f"{r} of {n} rugged ({100 * rate:.0f}%)")
    return out


def state(conn, now=None):
    now = now or time.time()
    t0 = day_start(now)
    realized = conn.execute("SELECT COALESCE(SUM(pnl_sol), 0) FROM trades WHERE status='closed' AND exit_ts >= ?",
                            (t0,)).fetchone()[0]
    opens = conn.execute("SELECT mint, size_sol, entry_price, last_price, side FROM trades WHERE status='open'").fetchall()
    unreal = sum(r["size_sol"] * ((r["last_price"] or r["entry_price"]) / r["entry_price"] - 1) * (-1 if r["side"] == "short" else 1)
                 for r in opens)
    exposure = sum(r["size_sol"] for r in opens)
    day = realized + unreal
    limit, cap = config.DAILY_LOSS_LIMIT, config.MAX_EXPOSURE
    paused = bool(limit) and day <= -limit
    return {
        "day_pnl": round(day, 4), "realized": round(realized, 4), "unrealized": round(unreal, 4),
        "limit": limit, "paused": paused,
        "exposure": round(exposure, 4), "cap": cap, "open": len(opens),
        "held": sorted({r["mint"] for r in opens}),
        "one_per_coin": bool(config.ONE_POSITION_PER_COIN),
        "resumes": t0 + 86400 if paused else None,
        "why": (f"daily loss limit hit ({day:+.3f} {config.UNIT} today, limit -{limit:g}): buying paused until midnight"
                if paused else None),
    }
