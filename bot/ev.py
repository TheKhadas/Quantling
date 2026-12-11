"""Expected value of a buy, estimated right before it is made.

    EV (per unit bet) = p(win) * avg win - p(loss) * avg loss - costs + news

Where the numbers come from:
  past outcomes   every closed real trade and shadow trade (a buy something blocked, followed invisibly), with its
                  return before costs (the fees and slippage it paid are added back, so costs are counted once, for
                  this buy's own size and pool)
  similar setups  each past outcome is weighted by how much it looks like this buy: same desk (other desks count a
                  quarter), same venue (crypto: same coin), liquidity band, pool age band, market mood and rug-check
                  result; every attribute that differs halves the weight. Recent outcomes count more (half-life
                  EV_HALF_LIFE_H). Shadow trades count 0.7: their fills are modelled, not real.
  shrinkage       the similar-setup estimate is pulled toward the desk's own record, and that toward the record of all
                  desks, by EV_PRIOR_N outcomes' worth of weight, so a desk with 3 trades can't look like a sure thing
  costs           a round trip at this size in this pool: fee + price impact, both sides
  news            the news / smart-money brain's skeptical score (already discounted for hype, single sources and
                  unreliable sources: bot/skeptic.py) times EV_NEWS_W, capped at +-EV_REF

Act: buys with EV <= 0 are skipped (followed as shadow trades, blocked_by 'ev <= 0'); the rest are sized
EV / EV_REF (between x0.5 and x1.5) on top of the portfolio manager's sizing.

Self-check (like the rug check): every 15 min the skipped buys are compared with real trades. If they did better
than what was bought, the skip switches itself off (EV is still logged). If predicted EV stops lining up with what
trades really made (correlation below 0 on EV_CAL_MIN trades), EV sizing switches itself off too.
Every trade stores its EV, so the dashboard shows predicted vs realised (calibration).
"""
import json
import math
import time

from . import config, db

PRIOR_N = config._f("EV_PRIOR_N", 10.0)                    # outcomes' worth of weight given to the prior
HALF_LIFE_H = config._f("EV_HALF_LIFE_H", 72.0 if config.CRYPTO else 24.0)
CROSS_DESK = config._f("EV_CROSS_DESK", 0.25)              # weight of another desk's outcome
MISMATCH = config._f("EV_MISMATCH", 0.5)                   # per differing attribute
SHADOW_W = config._f("EV_SHADOW_W", 0.7)
MIN_DATA = config._f("EV_MIN_DATA", 10.0)                  # effective outcomes needed before EV can block a buy
REF = config._f("EV_REF", 0.002 if config.CRYPTO else 0.03)  # EV that earns a normal-size bet
MIN_MULT, MAX_MULT = config._f("EV_MIN_MULT", 0.5), config._f("EV_MAX_MULT", 1.5)
NEWS_W = config._f("EV_NEWS_W", 0.5)
GATE = int(config._f("EV_GATE", 1))                        # 0 = never skip, only size and log
GUARD_MIN = int(config._f("EV_GUARD_MIN", 40))             # finished skipped buys before the skip can switch itself off
GUARD_SE = config._f("EV_GUARD_SE", 2.0)                    # ...and they must beat real trades by this many standard errors
CAL_MIN = int(config._f("EV_CAL_MIN", 20))                 # trades with an EV before sizing can switch itself off
WINDOW_D = config._f("EV_WINDOW_D", 14.0)                  # outcomes older than this are ignored
BLOCK = "ev <= 0"                                          # shadow_trades.blocked_by
ATTRS = ("venue", "liq", "age", "mood", "rug")

_cache = {"ts": 0.0, "rows": [], "ids": set(), "mood": None}


def ensure(conn):
    for sql in ("ALTER TABLE trades ADD COLUMN ev REAL", "ALTER TABLE trades ADD COLUMN ev_detail TEXT",
                "ALTER TABLE shadow_trades ADD COLUMN ev REAL"):
        try:
            conn.execute(sql)
        except Exception:
            pass


# ---------------- setup attributes ----------------
def liq_band(liq):
    if config.CRYPTO or not liq:
        return None
    return "<20k" if liq < 20e3 else "20-50k" if liq < 50e3 else "50-150k" if liq < 150e3 else "150k+"


def age_band(age_s):
    if config.CRYPTO or age_s is None or age_s < 0:
        return None
    m = age_s / 60
    return "<30m" if m < 30 else "30-60m" if m < 60 else "1-6h" if m < 360 else "6h+"


def rug_band(action):
    return {"ok": "clean", "shrink": "flagged", "block": "flagged"}.get(action)


def round_trip(size, liq):
    """Fee + price impact on both sides, as a share of the bet (the same model the paper fills use)."""
    if config.CRYPTO:
        return 2 * config.FEE
    impact = min(0.5, size * config.UNIT_USD / liq) if liq and liq > 0 else 0.01
    return 2 * (config.FEE + impact)


def _mood_at(ts):
    if config.CRYPTO:
        return None
    if _cache["mood"] is None or time.time() - _cache.get("mood_ts", 0) > 3600:  # new graduations arrive all the time
        _cache["mood_ts"] = time.time()
        try:
            from .learning import Mood
            _cache["mood"] = Mood(since=time.time() - WINDOW_D * 86400)
        except Exception:
            _cache["mood"] = False
    try:
        return _cache["mood"].at(ts) if _cache["mood"] else None
    except Exception:
        return None


def _entry_facts(conn, mint, ts):
    liq = None
    r = conn.execute("SELECT liquidity_usd FROM snapshots WHERE mint=? AND ts<=? AND ts>=? AND liquidity_usd>0 "
                     "ORDER BY ts DESC LIMIT 1", (mint, ts + 5, ts - 600)).fetchone()
    if r:
        liq = r[0]
    tk = conn.execute("SELECT dex, pair_created_at FROM tokens WHERE mint=?", (mint,)).fetchone()
    rug = None
    if not config.CRYPTO:
        try:
            rc = conn.execute("SELECT action FROM rug_checks WHERE mint=? AND ts BETWEEN ? AND ? ORDER BY ts DESC LIMIT 1",
                              (mint, ts - 120, ts + 5)).fetchone()
            rug = rug_band(rc[0]) if rc else None
        except Exception:
            pass
    venue = mint if config.CRYPTO else (tk[0] if tk else None)
    age = ts - tk[1] if tk and tk[1] else None
    return {"liq_usd": liq, "venue": venue, "liq": liq_band(liq), "age": age_band(age), "rug": rug}


def outcomes(conn, now=None):
    """Past outcomes with their setup, cached and grown incrementally. Each: ts (entry), exit_ts, desk, gross, net,
    shadow, and the setup attributes."""
    now = now or time.time()
    if now - _cache["ts"] < 120 and _cache["rows"]:
        return _cache["rows"]
    since = now - WINDOW_D * 86400
    new = []
    for r in conn.execute("SELECT id, strategy, mint, entry_ts, exit_ts, pnl_sol, size_sol, regime FROM trades "
                          "WHERE status='closed' AND size_sol>0 AND pnl_sol IS NOT NULL AND entry_ts>=?", (since,)):
        key = ("t", r["id"])
        if key not in _cache["ids"]:
            new.append((key, r["strategy"], r["mint"], r["entry_ts"], r["exit_ts"], r["pnl_sol"] / r["size_sol"],
                        r["size_sol"], r["regime"], 0))
    for r in conn.execute("SELECT id, strategy, mint, entry_ts, exit_ts, ret, size FROM shadow_trades WHERE status='closed' "
                          "AND ret IS NOT NULL AND blocked_by != 'rotated out' AND entry_ts>=?", (since,)):
        key = ("s", r["id"])
        if key not in _cache["ids"]:
            new.append((key, r["strategy"], r["mint"], r["entry_ts"], r["exit_ts"], r["ret"], r["size"] or config.POSITION_SOL,
                        None, 1))
    for key, desk, mint, ts, xts, net, size, regime, shadow in new:
        f = _entry_facts(conn, mint, ts)
        mood = (regime if config.CRYPTO else None) or _mood_at(ts)
        _cache["rows"].append({"key": key, "desk": desk, "ts": ts, "exit_ts": xts or ts, "net": net,
                               "gross": net + round_trip(size, f["liq_usd"]), "shadow": shadow, "mood": mood,
                               **{k: f[k] for k in ("venue", "liq", "age", "rug")}})
        _cache["ids"].add(key)
    _cache["rows"] = [o for o in _cache["rows"] if o["ts"] >= since]
    _cache["ids"] = {o["key"] for o in _cache["rows"]}
    _cache["ts"] = now
    return _cache["rows"]


# ---------------- the estimate ----------------
def _stats(pairs):
    """pairs: [(weight, gross)] -> (p_win, avg_win, avg_loss, n_eff, sum_w)."""
    sw = sum(w for w, _ in pairs)
    if sw <= 0:
        return None
    sw2 = sum(w * w for w, _ in pairs)
    ww = sum(w for w, g in pairs if g > 0)
    win = sum(w * g for w, g in pairs if g > 0) / ww if ww > 0 else 0.0
    lw = sw - ww
    loss = sum(w * -g for w, g in pairs if g <= 0) / lw if lw > 0 else 0.0
    return ww / sw, win, loss, sw * sw / sw2, sw


def _shrink(est, prior, k=PRIOR_N):
    """Blend (p, win, loss) toward a prior by k outcomes' worth of weight."""
    if est is None:
        return prior[:3]
    n = est[3]
    return tuple((n * est[i] + k * prior[i]) / (n + k) for i in range(3))


def estimate(rows, desk, setup, cost, news=0.0, now=None, before=None):
    """EV of one buy. setup: {venue, liq, age, mood, rug}; cost: round trip share; news: skeptical news score.
    before: only use outcomes that had finished by then (replays). Returns a dict (ev is None without enough data)."""
    now = now or time.time()
    cap = 3.0  # one moon can't dominate: returns capped at +300%
    half = HALF_LIFE_H * 3600
    allp, deskp, simp = [], [], []
    for o in rows:
        if before is not None and o["exit_ts"] >= before:
            continue
        g = max(-1.0, min(cap, o["gross"]))
        rec = 0.5 ** (max(0.0, now - o["exit_ts"]) / half) * (SHADOW_W if o["shadow"] else 1.0)
        allp.append((rec, g))
        same = o["desk"] == desk
        if same:
            deskp.append((rec, g))
        w = rec * (1.0 if same else CROSS_DESK)
        for a in ATTRS:
            x, y = setup.get(a), o.get(a)
            if x is not None and y is not None and x != y:
                w *= MISMATCH
        simp.append((w, g))
    g_all = _stats(allp)
    if g_all is None or g_all[3] < 3:
        return {"ev": None, "n": 0.0, "why": "not enough finished trades yet"}
    glob = g_all[:3]
    desk_est = _stats(deskp)
    prior = _shrink(desk_est, glob)
    sim = _stats(simp)
    p, win, loss = _shrink(sim, prior)
    nw = max(-REF, min(REF, NEWS_W * (news or 0.0)))
    ev = p * win - (1 - p) * loss - cost + nw
    n = sim[3] if sim else 0.0
    return {"ev": ev, "p": p, "win": win, "loss": loss, "cost": cost, "news": nw, "n": n,
            "desk_n": desk_est[3] if desk_est else 0.0, "gross": p * win - (1 - p) * loss}


def mult(ev):
    return max(MIN_MULT, min(MAX_MULT, ev / REF)) if ev and ev > 0 else MIN_MULT


def decide(conn, desk, mint, snap, size, rug_action=None, regime=None, news=0.0, state=None):
    """-> (action, size multiplier, info). action: 'buy' | 'skip' | 'unknown'."""
    f = _entry_facts(conn, mint, time.time())
    liq = snap.get("liquidity_usd") or f["liq_usd"]
    setup = {"venue": f["venue"], "liq": liq_band(liq), "age": f["age"], "mood": regime,
             "rug": rug_band(rug_action) if rug_action else None}
    e = estimate(outcomes(conn), desk, setup, round_trip(size, liq), news)
    e["setup"] = setup
    st = state or {}
    if e["ev"] is None or e["n"] + e["desk_n"] < MIN_DATA:
        return "unknown", 1.0, e
    if e["ev"] <= 0 and GATE and st.get("gate", {}).get("on", True):
        return "skip", None, e
    return "buy", (mult(e["ev"]) if st.get("sizing", {}).get("on", True) else 1.0), e


def detail(e):
    """The compact JSON stored with a trade."""
    keys = ("ev", "p", "win", "loss", "cost", "news", "n", "desk_n")
    out = {k: (round(e[k], 5) if isinstance(e.get(k), float) else e.get(k)) for k in keys}
    out["setup"] = e.get("setup")
    return json.dumps(out)


# ---------------- self-check + calibration ----------------
def self_check(conn, now=None, prev=None):
    """Gate: on unless the buys it skipped (shadow trades) did better than real trades over the last 3 days.
    Sizing: on unless predicted EV and realised return point opposite ways over the last CAL_MIN+ trades."""
    now = now or time.time()
    prev = prev or {}
    since = now - 3 * 86400
    real = [r[0] for r in conn.execute("SELECT pnl_sol / size_sol FROM trades WHERE status='closed' AND size_sol>0 "
                                       "AND exit_ts>=?", (since,)) if r[0] is not None]
    skipped = [r[0] for r in conn.execute("SELECT ret FROM shadow_trades WHERE blocked_by=? AND status='closed' "
                                          "AND exit_ts>=? AND ret IS NOT NULL", (BLOCK, since))]
    rn, n = len(real), len(skipped)
    ra, a = (sum(real) / rn if rn else 0.0), (sum(skipped) / n if n else None)

    def var(x, m):
        return sum((v - m) ** 2 for v in x) / (len(x) - 1) if len(x) > 1 else 0.0
    # Memecoin returns are very noisy (a few rugs or moonshots move an average by many points), so the skip only
    # switches itself off when the skipped buys beat real trades clearly: by GUARD_SE standard errors, on GUARD_MIN+.
    se = math.sqrt(var(skipped, a) / n + var(real, ra) / rn) if n and rn else None
    gate = {"on": True, "n": n, "avg": a, "real_avg": ra, "se": se,
            "why": f"{n} skipped buys finished" + (f", averaging {100 * a:+.1f}% vs {100 * ra:+.1f}% for real trades"
                                                   + (f" (± {100 * se:.1f}%)" if se else "") if n else "")}
    if n >= GUARD_MIN and rn >= 10 and a > ra + GUARD_SE * (se or 0.0):
        gate["on"] = False
        gate["why"] = (f"the buys it skipped averaged {100 * a:+.1f}% vs {100 * ra:+.1f}% for real trades ({n} vs {rn}, "
                       f"more than {GUARD_SE:g} standard errors apart): switched off")
    pts = [(r[0], r[1]) for r in conn.execute(
        "SELECT ev, pnl_sol / size_sol FROM trades WHERE status='closed' AND size_sol>0 AND ev IS NOT NULL "
        "ORDER BY exit_ts DESC LIMIT 200")]
    pts += [(r[0], r[1]) for r in conn.execute(
        "SELECT ev, ret FROM shadow_trades WHERE status='closed' AND ret IS NOT NULL AND ev IS NOT NULL "
        "ORDER BY exit_ts DESC LIMIT 200")]
    c = corr(pts)
    sizing = {"on": True, "n": len(pts), "corr": c,
              "why": f"predicted vs realised correlation {c:+.2f} on {len(pts)} trades" if c is not None
              else f"{len(pts)} of {CAL_MIN} trades with an EV finished"}
    if c is not None and len(pts) >= CAL_MIN and c < 0:
        sizing["on"] = False
        sizing["why"] += ": predictions point the wrong way, sizing by EV switched off"
    out = {"gate": gate, "sizing": sizing, "ts": now}
    for k in ("gate", "sizing"):
        was = (prev.get(k) or {}).get("on")
        if was is not None and was != out[k]["on"]:
            db.log_event(conn, "strategy", "guard", f"EV {k} {'on' if out[k]['on'] else 'off'}: {out[k]['why']}")
    conn.execute("INSERT INTO kv(key, value) VALUES ('ev_state', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (json.dumps(out),))
    return out


def corr(pts):
    if len(pts) < 5:
        return None
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if sx == 0 or sy == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy)


def calibration(conn):
    """Predicted EV vs realised return, bucketed, for real trades and shadow trades that carry an EV."""
    pts = [("real", r[0], r[1]) for r in conn.execute(
        "SELECT ev, pnl_sol / size_sol FROM trades WHERE status='closed' AND size_sol>0 AND ev IS NOT NULL")]
    try:
        pts += [("shadow", r[0], r[1]) for r in conn.execute(
            "SELECT ev, ret FROM shadow_trades WHERE status='closed' AND ret IS NOT NULL AND ev IS NOT NULL")]
    except Exception:
        pass
    edges = [-1e9, -REF, 0.0, REF / 2, REF, 2 * REF, 1e9]
    names = [f"< {-100 * REF:.1f}%", f"{-100 * REF:.1f}% to 0", f"0 to {50 * REF:.2g}%", f"{50 * REF:.2g}% to {100 * REF:.2g}%",
             f"{100 * REF:.2g}% to {200 * REF:.2g}%", f"> {200 * REF:.2g}%"]
    buckets = []
    for i in range(len(names)):
        sub = [p for p in pts if edges[i] <= p[1] < edges[i + 1]]
        buckets.append({"range": names[i], "n": len(sub), "real": sum(1 for p in sub if p[0] == "real"),
                        "pred": sum(p[1] for p in sub) / len(sub) if sub else None,
                        "actual": sum(p[2] for p in sub) / len(sub) if sub else None})
    return {"n": len(pts), "corr": corr([(p[1], p[2]) for p in pts]), "buckets": buckets}


def load(conn):
    row = conn.execute("SELECT value FROM kv WHERE key='ev_state'").fetchone()
    return json.loads(row[0]) if row else {}


# ---------------- replay: what EV would have done to past buys ----------------
def replay(conn, hours=24.0, now=None):
    """Every real buy opened in the last `hours`, re-scored with only the outcomes that had finished before it.
    Returns the buys and what skipping EV <= 0 would have changed."""
    now = now or time.time()
    _cache.update(ts=0.0)
    rows = outcomes(conn, now)
    out = []
    for t in conn.execute("SELECT id, strategy, mint, symbol, entry_ts, size_sol, pnl_sol, regime FROM trades "
                          "WHERE status='closed' AND size_sol>0 AND entry_ts>=? ORDER BY entry_ts", (now - hours * 3600,)):
        f = _entry_facts(conn, t["mint"], t["entry_ts"])
        mood = t["regime"] if config.CRYPTO else _mood_at(t["entry_ts"])
        setup = {"venue": f["venue"], "liq": f["liq"], "age": f["age"], "mood": mood, "rug": f["rug"]}
        e = estimate(rows, t["strategy"], setup, round_trip(t["size_sol"], f["liq_usd"]), 0.0, now=t["entry_ts"],
                     before=t["entry_ts"])
        known = e["ev"] is not None and e["n"] + e["desk_n"] >= MIN_DATA
        out.append({"id": t["id"], "desk": t["strategy"], "symbol": t["symbol"], "ev": e["ev"], "known": known,
                    "skip": known and e["ev"] <= 0, "pnl": t["pnl_sol"], "ret": t["pnl_sol"] / t["size_sol"],
                    "mult": mult(e["ev"]) if known and e["ev"] > 0 else (0.0 if known else 1.0)})
    sk = [x for x in out if x["skip"]]
    kept = [x for x in out if not x["skip"]]
    return {"buys": len(out), "skipped": len(sk), "skipped_pnl": sum(x["pnl"] for x in sk),
            "kept_pnl": sum(x["pnl"] for x in kept), "total_pnl": sum(x["pnl"] for x in out),
            "sized_pnl": sum(x["pnl"] * x["mult"] for x in out),
            "corr": corr([(x["ev"], x["ret"]) for x in out if x["known"]]), "rows": out}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Replay the EV gate on recent buys")
    ap.add_argument("--hours", type=float, default=24.0)
    a = ap.parse_args()
    c = db.connect()
    ensure(c)
    r = replay(c, a.hours)
    print(f"{r['buys']} buys in the last {a.hours:g} h: EV <= 0 would have skipped {r['skipped']} "
          f"(their P/L {r['skipped_pnl']:+.3f} {config.UNIT}); kept {r['kept_pnl']:+.3f}, all {r['total_pnl']:+.3f}, "
          f"with EV sizing {r['sized_pnl']:+.3f}; EV vs return correlation {r['corr']}")
    by = {}
    for x in r["rows"]:
        d = by.setdefault(x["desk"], [0, 0, 0.0, 0.0])
        d[0] += 1
        d[1] += x["skip"]
        d[2] += x["pnl"] if x["skip"] else 0
        d[3] += x["pnl"]
    for k, (n, s, sp, tp) in sorted(by.items()):
        print(f"  {k:20s} {n:3d} buys, {s:3d} skipped (P/L {sp:+.3f}), desk P/L {tp:+.3f}")
