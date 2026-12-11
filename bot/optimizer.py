"""Self-tuning loop: retunes each strategy's settings on recent data, then checks itself live.

Every run:
 1. Live check: if the last promoted settings are losing money in real paper trades and doing
    worse than the version before them, the previous version is put back (auto-rollback).
 2. Walk-forward search: the recent window is split into time slices. Candidates are scored on
    the older slices only, and ranked by how *consistently* they do well across them (average
    minus spread), not by one lucky stretch. The newest slices are never seen by the search.
 3. Promotion: the winner must beat the current settings on each of the unseen newest slices,
    and on all of them together by a margin, with enough trades to mean something.
 4. Memory: the best candidates are remembered and refined in the next run instead of
    starting from scratch.
 5. Capital: desk sizes are re-weighted toward desks that are making money live.
 Crypto: steps 2-4 run separately for "trend" and "range" market regimes (read from BTC).

Run:  python -m bot.optimizer           (loop)
      python -m bot.optimizer --once    (single run, prints results)
"""
import argparse
import logging
import math
import random
import signal
import statistics
import time

from . import config, db, learning
from .backtest import current_versions, load_history, simulate
from .strategies import BOUNDS, clamp

log = logging.getLogger("optimizer")


def candidates(base, memory, n, rng, step):
    """Remembered winners + tweaks around them and the current settings + a few fresh random picks."""
    out = [dict(m) for m in memory]
    anchors = [base] + memory[:3]
    while len(out) < n:
        r = rng.random()
        c = dict(rng.choice(anchors))
        for k in c:
            if k not in BOUNDS:
                continue
            lo, hi, _ = BOUNDS[k]
            if r < 0.8:                      # local refinement, step shrinks once memory fills up
                c[k] = c[k] * rng.uniform(1 - step, 1 + step)
            elif rng.random() < 0.5:         # exploration
                c[k] = rng.uniform(lo, hi)
        out.append(clamp(c))
    return out[:n]


def slices(hist, edges):
    """Split {mint: snaps} into time slices [edges[i], edges[i+1])."""
    out = []
    for a, b in zip(edges, edges[1:]):
        part = {m: [s for s in v if a <= s["ts"] < b] for m, v in hist.items()}
        out.append({m: v for m, v in part.items() if v})
    return out


def evaluate(name, params, parts, allow):
    return [simulate(name, params, p, allow_entry=allow)[0] for p in parts]


def robust(ms):
    sc = [m["score"] for m in ms]
    return statistics.fmean(sc) - 0.5 * (statistics.pstdev(sc) if len(sc) > 1 else 0.0)


def tune_one(conn, name, regime, cur_id, cur, parts_in, parts_out, allow, rng):
    memory = learning.recall(conn, name, regime)
    step = 0.25 if len(memory) < 3 else 0.12
    cands = candidates(cur, memory, int(config.OPT_CANDIDATES), rng, step)
    cur_in = evaluate(name, cur, parts_in, allow)
    if regime and not any(m["trades"] for m in cur_in):
        probe = evaluate(name, cands[0], parts_in, allow)
        if not any(m["trades"] for m in probe):  # this market type barely happened in the window: nothing to learn
            return {"promoted": False, "why": f"no {regime} market in the window", "skipped": True}
    cur_rob = robust(cur_in)
    scored = []
    for c in cands:
        if c == cur:
            continue
        ms = evaluate(name, c, parts_in, allow)
        wins = sum(a["score"] > b["score"] for a, b in zip(ms, cur_in))
        scored.append((robust(ms), c, ms, wins))
    learning.remember(conn, name, regime, [(s[0], s[1]) for s in scored])
    if not scored:
        return None
    best_rob, best, best_in, best_wins = max(scored, key=lambda x: x[0])

    cur_out = evaluate(name, cur, parts_out, allow)
    new_out = evaluate(name, best, parts_out, allow)
    new_total = sum(m["score"] for m in new_out)
    cur_total = sum(m["score"] for m in cur_out)
    new_trades = sum(m["trades"] for m in new_out)
    beats_each = all(a["score"] >= b["score"] for a, b in zip(new_out, cur_out))
    need = math.ceil(len(parts_in) * 2 / 3)
    consistent = best_wins >= need
    in_mean = statistics.fmean(m["score"] for m in best_in)
    out_mean = new_total / max(1, len(new_out))
    overfit_gap = in_mean - out_mean
    promoted = (best_rob > cur_rob and consistent and beats_each and new_trades >= config.OPT_MIN_TEST_TRADES
                and new_total > max(0.0, cur_total) + config.OPT_MARGIN)
    why = ("promoted" if promoted else
           "nothing beat current on the tuning slices" if best_rob <= cur_rob else
           f"inconsistent: beat current in {best_wins}/{len(parts_in)} tuning slices" if not consistent else
           f"too few trades on unseen slices ({new_trades})" if new_trades < config.OPT_MIN_TEST_TRADES else
           "lost to current on an unseen slice" if not beats_each else
           "not better than current by the margin on unseen slices")
    detail = {"regime": regime, "slices_in": [m["score"] for m in best_in], "cur_in": [m["score"] for m in cur_in],
              "slices_out": [m["score"] for m in new_out], "cur_out": [m["score"] for m in cur_out],
              "wins_in": best_wins, "n_in": len(parts_in), "trades_out": new_trades, "overfit_gap": round(overfit_gap, 3),
              "robust": round(best_rob, 3), "cur_robust": round(cur_rob, 3), "why": why, "replaces": cur_id,
              "memory": len(memory), "candidates": len(scored)}
    db.save_params(conn, name, best, round(best_rob, 4), round(new_total, 4), promoted, regime=regime, detail=detail)
    if promoted:
        learning.forget(conn, name, regime, best)  # it's live now; memory keeps the alternatives
    return {"promoted": promoted, "why": why, "robust": round(best_rob, 3), "cur_robust": round(cur_rob, 3),
            "unseen": round(new_total, 3), "cur_unseen": round(cur_total, 3), "gap": round(overfit_gap, 3)}


def tune(conn, rng=None, log_events=True):
    rng = rng or random.Random()
    now = time.time()
    regimes = [None, "trend", "range"] if config.CRYPTO else [None, "hot", "cold"]
    rb = learning.check_rollbacks(conn, regimes)

    since = now - config.OPT_WINDOW_H * 3600
    hist = load_history(conn, since)
    n_snaps = sum(len(v) for v in hist.values())
    if n_snaps < config.OPT_MIN_SNAPSHOTS:
        msg = f"waiting for data ({n_snaps}/{config.OPT_MIN_SNAPSHOTS} snapshots)"
        db.beat(conn, "optimizer", "ok", msg)
        conn.commit()
        return {"skipped": msg, "_rollbacks": rb}
    first = min(s["ts"] for v in hist.values() for s in v)
    k = max(3, config.OPT_SEGMENTS)
    edges = [first + (now + 1 - first) * i / k for i in range(k + 1)]
    parts = slices(hist, edges)
    parts_in, parts_out = parts[:k - config.OPT_HOLDOUT], parts[k - config.OPT_HOLDOUT:]
    from .backfill import tuning_slices
    hparts = tuning_slices(since)  # memecoins: older launches as extra tuning slices; live data still judges
    parts_in = hparts + parts_in
    n_hist = sum(len(p) for p in hparts)

    db.beat(conn, "optimizer", "running", f"walk-forward retune on {len(hist)} tokens, {n_snaps} snapshots")
    db.log_event(conn, "optimizer", "start", f"Walk-forward retune on the last {config.OPT_WINDOW_H:g}h "
                                              f"({len(hist)} tokens, {k} slices, newest {config.OPT_HOLDOUT} unseen)"
                                              + (f" + {n_hist} history coins in {len(hparts)} more tuning slices" if hparts else ""))
    conn.commit()

    tune_regimes = ["trend", "range"] if config.CRYPTO else ["hot", "cold"]
    oldest = min([since] + [s["ts"] for p in hparts for v in p.values() for s in v[:1]])
    reg = learning.Regime(conn, since) if config.CRYPTO else learning.Mood(oldest)
    results = {}
    for regime in tune_regimes:
        allow = (lambda ts, r=regime: reg.at(ts) == r) if regime else None
        for name, (cur_id, cur) in current_versions(conn, regime).items():
            res = tune_one(conn, name, regime, cur_id, cur, parts_in, parts_out, allow, rng)
            results[f"{name}@{regime}" if regime else name] = res
            if res and log_events and not res.get("skipped"):
                tag = f" [{regime}]" if regime else ""
                if res["promoted"]:
                    msg = (f"{name}{tag}: new settings promoted (unseen slices {res['unseen']:.2f} vs "
                           f"{res['cur_unseen']:.2f}, consistent across tuning slices)")
                    kind = "promote"
                else:
                    msg = f"{name}{tag}: kept current settings ({res['why']})"
                    kind = "keep"
                db.log_event(conn, "optimizer", kind, msg)
            conn.commit()

    w = learning.desk_weights(conn)
    if log_events:
        db.log_event(conn, "optimizer", "allocate", "Capital: " + ", ".join(
            f"{n} ×{v['weight']:.2f}" for n, v in w.items()))
    db.beat(conn, "optimizer", "ok", f"idle, next run in {config.OPT_EVERY_MIN:g} min")
    conn.commit()
    results["_weights"] = w
    results["_rollbacks"] = rb
    return results


def main():
    import os
    try:
        os.nice(10)  # heavy number crunching yields to the trading workers
    except OSError:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    conn = db.connect()
    if args.once:
        t0 = time.time()
        for k, v in tune(conn).items():
            print(k, v)
        print(f"took {time.time() - t0:.1f}s")
        return
    stopped = []
    signal.signal(signal.SIGTERM, lambda *_: stopped.append(1))
    signal.signal(signal.SIGINT, lambda *_: stopped.append(1))
    log.info("Optimizer running on %s, every %g min. Ctrl+C to stop.", db.DB_PATH, config.OPT_EVERY_MIN)
    next_run = 0.0
    while not stopped:
        if time.time() >= next_run:
            try:
                t0 = time.time()
                config.refresh_unit_usd()
                res = tune(conn)
                log.info("tuning (%.0fs): %s", time.time() - t0,
                         {k: (v.get("promoted") if isinstance(v, dict) and "promoted" in v else "-")
                          for k, v in res.items() if not k.startswith("_")})
            except Exception:
                log.exception("tuning failed")
                db.beat(conn, "optimizer", "error", "tuning failed, will retry")
                conn.commit()
            next_run = time.time() + config.OPT_EVERY_MIN * 60
        if int(time.time()) % 60 == 0:  # keep the dashboard light green between runs
            db.beat(conn, "optimizer", "ok", f"idle, next run in {max(0, (next_run - time.time()) / 60):.0f} min")
            conn.commit()
        time.sleep(1)


if __name__ == "__main__":
    main()
