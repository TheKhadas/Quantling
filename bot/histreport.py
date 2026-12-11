"""What months of history and the rug signals change, in backtests.

  python -m bot.histreport            current desk settings: live window vs history coins,
                                      and every desk's history trades split by launch signals
Paper trading research only.
"""
import json
import statistics
import time

from . import backfill, config, db
from .backtest import current_params, load_history, simulate
from .rugwatch import HSCHEMA


def summarize(trades):
    if not trades:
        return {"trades": 0}
    rets = [t["ret"] for t in trades]
    return {"trades": len(trades), "win": round(sum(r > 0 for r in rets) / len(rets), 3),
            "avg_ret": round(statistics.fmean(rets), 4), "pnl": round(sum(t["pnl"] for t in trades), 3),
            "big_losses": sum(r <= -0.5 for r in rets)}


def run(n_hist=1500):
    conn = db.connect()
    now = time.time()
    live = load_history(conn, now - config.OPT_WINDOW_H * 3600)
    hist = backfill.load(0, now - config.OPT_WINDOW_H * 3600, limit=n_hist, seed=1)
    h = backfill.connect()
    h.execute(HSCHEMA)
    prof = {}
    for m, lp in h.execute("SELECT mint, launch FROM hprofile"):
        d = json.loads(lp) if lp else None
        if d and "dev_pct" in d:
            prof["h:" + m] = d
    # make sure every profiled coin is in the sample (they are the ones we can split on)
    if prof:
        extra = backfill.load(0, now, seed=1)
        for k in prof:
            if k in extra:
                hist[k] = extra[k]
    out = {"live_coins": len(live), "history_coins": len(hist), "profiled_history_coins": len(prof), "desks": {}}
    for name, p in current_params(conn).items():
        if name.startswith("lab") or name == "copy":
            continue
        _, lt = simulate(name, p, live)
        _, ht = simulate(name, p, hist)
        d = {"live": summarize(lt), "history": summarize(ht)}
        split = {}
        for key, cut in (("early_pct", 30), ("bundle_pct", 10), ("dev_pct", 10), ("snipe_pct", 5)):
            hi = [t for t in ht if t["mint"] in prof and prof[t["mint"]].get(key, 0) > cut]
            lo = [t for t in ht if t["mint"] in prof and prof[t["mint"]].get(key, 0) <= cut]
            split[f"{key} > {cut}%"] = summarize(hi)
            split[f"{key} <= {cut}%"] = summarize(lo)
        d["by_launch_signal"] = split
        out["desks"][name] = d
    return out


if __name__ == "__main__":
    print(json.dumps(run(), indent=1))
