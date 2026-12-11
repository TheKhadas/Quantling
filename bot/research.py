"""Research brain: studies closed trades, invents new strategy ideas, and tests them hard before any trades live.

Every run:
 1. Autopsy: rebuilds the market features at the moment each recent trade opened and finds the ones that
    separate winners from losers (for example "trades opened with 1h change above +12% did much better").
 2. Ideas: builds new rule-based strategies from those findings, at random, and by mutating the best past
    ideas. It also builds "filters": one extra rule added to an existing desk.
 3. Backtest: each idea is walk-forward tested like the tuner (tuning slices + unseen slices). A new strategy
    must make money on the unseen slices. A filter must also beat the desk it filters.
 4. Forward test: testing dozens of ideas guarantees a few lucky ones, so an idea that passes must keep making
    money on market data that arrives *after* it was found. Only then can it trade.
 5. Lab desks: up to LAB_SLOTS ideas trade live on paper at reduced size. A lab desk that loses money over its
    first LAB_RETIRE_TRADES trades is retired and its slot goes to the next idea.

Crypto: ideas are screened on CRYPTO_RESEARCH_DAYS of 5-minute candles (the bars table, kept by the time machine)
instead of two weeks of 1-minute snapshots, with crypto features (4h trend, range position, volatility squeeze,
RSI, strength vs BTC) and idea templates per strategy family (FAMILIES). Each candle is replayed as low/high/close
points (stops and targets see the candle's range; buys only happen at the close).

Run:  python -m bot.research           (loop)
      python -m bot.research --once    (single run, prints results)
"""
import argparse
import bisect
import json
import logging
import math
import random
import signal
import statistics
import time

from . import config, db, strategies
from .backtest import SNAP_COLS, current_params, load_history, metrics, simulate
from .optimizer import robust, slices
from .strategies import FEATURE_WINDOW, FEATURES, clamp, describe_rule, features, fmt_value

log = logging.getLogger("research")
EXIT_KEYS = ("take_profit", "stop_loss", "trailing_stop", "trail_activate", "max_hold_min")
MAX_FORWARD = 12  # ideas in forward testing at once
CRYPTO_DAYS = config._f("CRYPTO_RESEARCH_DAYS", 60.0)  # all the candles the time machine keeps
CRYPTO_BASES = ("trend_follow",)  # crypto desks whose logic reads candles by time, so filters on them backtest fairly
# crypto strategy families: (name, [(feature, op, low quantile, high quantile), ...]); thresholds are drawn from the
# feature's own distribution, so a template works whatever the market's scale
SHORT_FAMILIES = [  # the mirror images, sold first and bought back (paper shorts, crypto only)
    ("breakdown", [("range_pos", "<", 0.02, 0.1), ("change_h1", "<", 0.15, 0.4)]),
    ("failed rally", [("rsi", ">", 0.7, 0.92), ("ret_4h", "<", 0.2, 0.45)]),
    ("weakness vs BTC", [("rel_btc", "<", 0.07, 0.25), ("btc_trend", "<", 0.4, 0.7)]),
    ("overbought fade", [("zscore", ">", 0.85, 0.97), ("btc_trend", "<", 0.35, 0.6)]),
    ("downtrend momentum", [("ret_4h", "<", 0.08, 0.3), ("btc_trend", "<", 0.15, 0.4), ("trend", "<", 0.2, 0.5)]),
    ("squeeze breakdown", [("squeeze", "<", 0.08, 0.3), ("range_pos", "<", 0.05, 0.2)]),
]
FAMILIES = [
    ("momentum", [("ret_4h", ">", 0.7, 0.92), ("trend", ">", 0.5, 0.8)]),
    ("trend pullback", [("rsi", "<", 0.08, 0.3), ("ret_4h", ">", 0.55, 0.8)]),
    ("squeeze breakout", [("squeeze", "<", 0.08, 0.3), ("range_pos", ">", 0.8, 0.95)]),
    ("range breakout", [("range_pos", ">", 0.9, 0.98), ("change_h1", ">", 0.6, 0.85)]),
    ("relative strength", [("rel_btc", ">", 0.75, 0.93), ("btc_trend", ">", 0.3, 0.6)]),
    ("oversold bounce", [("zscore", "<", 0.03, 0.15), ("btc_trend", ">", 0.4, 0.65)]),
    ("leader catch-up", [("rel_btc", "<", 0.1, 0.3), ("btc_trend", ">", 0.7, 0.9), ("rsi", "<", 0.3, 0.5)]),
]


def crypto_history(conn, since, until=None):
    """Crypto: {mint: points} from 5-minute candles, three points per candle (the extreme it most likely reached
    first, the other extreme, then the close; buys are only allowed at the close). Also loads BTC's closes into
    strategies.CONTEXT for the strength-vs-BTC features."""
    until = until or time.time()
    out, btc = {}, {}
    for r in conn.execute("SELECT b.mint, b.ts, b.o, b.h, b.l, b.c FROM bars b JOIN tokens t ON t.mint=b.mint "
                          "WHERE b.ts>=? AND b.ts<? AND t.status IN ('passed','traded') ORDER BY b.mint, b.ts",
                          (since, until)):
        if not r["c"]:
            continue
        if r["mint"] == config.REGIME_SYMBOL:
            btc[int(r["ts"])] = r["c"]
        pts = out.setdefault(r["mint"], [])
        a, b = (r["l"], r["h"]) if r["c"] >= r["o"] else (r["h"], r["l"])
        blank = {"liquidity_usd": None, "vol_m5": None, "vol_h1": None, "buys_m5": None, "sells_m5": None,
                 "change_m5": None, "change_h1": None, "pair_created_at": None, "hist": True}
        pts.append(dict(blank, ts=r["ts"] + 60, price_usd=a, _mid=True))
        pts.append(dict(blank, ts=r["ts"] + 150, price_usd=b, _mid=True))
        pts.append(dict(blank, ts=r["ts"] + 290, price_usd=r["c"]))
    strategies.CONTEXT["btc"].update(btc)
    return out


def history(conn, since, until=None):
    return crypto_history(conn, since, until) if config.CRYPTO else load_history(conn, since, until)


# ---------------- helpers ----------------
def precompute(hist):
    """Compute features for every snapshot once (cached on the snapshot). Returns {feature: sorted values}."""
    vals = {}
    for snaps in hist.values():
        for i, s in enumerate(snaps):
            if s.get("_mid"):  # inside a candle: never a buy point
                continue
            if "_f" not in s:
                s["_f"] = features(snaps[max(0, i - FEATURE_WINDOW): i + 1]) or {}
            for k, v in s["_f"].items():
                if v is not None and math.isfinite(v):
                    vals.setdefault(k, []).append(v)
    out = {}
    for k, v in vals.items():
        v.sort()
        if len(v) >= 200 and quantile(v, 0.1) < quantile(v, 0.9):
            out[k] = v
    return out


def quantile(v, q):
    return v[min(len(v) - 1, max(0, int(q * len(v))))]


def nice(x):
    return float(f"{x:.3g}") if x and math.isfinite(x) else 0.0


def idea_key(base, rules, side="long"):
    return json.dumps([base, sorted(rules)] + (["short"] if side == "short" else []))


def side_in(params):
    """'short' or 'long' from a params dict or its JSON text."""
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except ValueError:
            params = None
    return strategies.side_of(params if isinstance(params, dict) else None)


def describe(base, rules, params=None):
    txt = " and ".join(describe_rule(r) for r in rules)
    if base:
        return f"{base}, only when {txt}"
    return f"{'Short' if side_in(params) == 'short' else 'Buy'} when {txt}"


def ret_pct(x):
    return f"{100 * x:+.2f}%" if config.CRYPTO else f"{100 * x:+.1f}%"


# ---------------- 1. autopsy ----------------
def entry_features(conn, t):
    rows = conn.execute(f"SELECT {SNAP_COLS} FROM snapshots WHERE mint=? AND ts<=? ORDER BY ts DESC LIMIT ?",
                        (t["mint"], t["entry_ts"] + 1, FEATURE_WINDOW)).fetchall()
    if not rows:
        return None
    created = conn.execute("SELECT pair_created_at FROM tokens WHERE mint=?", (t["mint"],)).fetchone()
    hist = [dict(r) for r in reversed(rows)]
    for h in hist:
        h["pair_created_at"] = created[0] if created else None
    return features(hist)


def autopsy(conn):
    trades = conn.execute("SELECT strategy, mint, entry_ts, pnl_sol, size_sol FROM trades WHERE status='closed' "
                          "AND size_sol > 0 AND pnl_sol IS NOT NULL ORDER BY exit_ts DESC LIMIT 400").fetchall()
    data = []
    for t in trades:
        f = entry_features(conn, t)
        if f:
            data.append((t["strategy"], t["pnl_sol"] / t["size_sol"], f))
    by = {}
    for d in data:
        by.setdefault(d[0], []).append(d)
    scopes = [("all", data)] + [(k, v) for k, v in by.items() if len(v) >= 10 and not k.startswith("lab")]
    out = []
    for scope, sub in scopes:
        for feat in FEATURES:
            pts = [(f[feat], r) for _, r, f in sub if f.get(feat) is not None and math.isfinite(f[feat])]
            if len(pts) < 12:
                continue
            split = nice(statistics.median(v for v, _ in pts))
            hi = [r for v, r in pts if v > split]
            lo = [r for v, r in pts if v <= split]
            if len(hi) < 6 or len(lo) < 6:
                continue
            mh, ml = statistics.fmean(hi), statistics.fmean(lo)
            se = math.sqrt(statistics.pvariance(hi) / len(hi) + statistics.pvariance(lo) / len(lo)) or 1e-9
            t = (mh - ml) / se
            if abs(t) < 2.0:  # roughly "unlikely to be chance" for one comparison
                continue
            who = "All desks" if scope == "all" else scope
            out.append({
                "scope": scope, "feature": feat, "split": split, "better": ">" if mh > ml else "<",
                "n_hi": len(hi), "n_lo": len(lo), "ret_hi": mh, "ret_lo": ml,
                "win_hi": sum(r > 0 for r in hi) / len(hi), "win_lo": sum(r > 0 for r in lo) / len(lo), "t": t,
                "text": (f"{who}: trades opened with {FEATURES[feat][0]} above {fmt_value(feat, split)} averaged "
                         f"{ret_pct(mh)} a trade, vs {ret_pct(ml)} below it ({len(hi)} vs {len(lo)} trades)"),
            })
    out.sort(key=lambda x: -abs(x["t"]))
    return out[:10], len(data)


# ---------------- 2. ideas ----------------
# Memecoin idea families from the 2026-12-10 slice study (35 h of live snapshots, rug-scanned, real-price haircut):
# fresh launches rug ~47% of the time in their first 10 min and ~25% by 60 min, settled coins (>2 h) barely move in
# an hour, and the only slice with any edge before the luck check was pumpswap coins 10-60 min old with under $40k
# of liquidity on wider exits. Thresholds are absolute (feat, op, lo, hi): drawn uniformly in [lo, hi].
MEME_FAMILIES = [
    ("post-rug-window launch", [("age_min", ">", 8, 20), ("age_min", "<", 45, 90), ("liquidity", "<", 25000, 60000)]),
    ("post-rug-window, buyers in control", [("age_min", ">", 8, 20), ("age_min", "<", 45, 90), ("buy_ratio", ">", 1.5, 3.0)]),
    # 2026-12-10 evening: the best family (+24% to +74% a trade adjusted) failed only on trade count (5-21 < 30) in
    # the 16 h window: the same buyers-in-control bet with a wider age window (a lower buy bar rugged 28-37%), for more trades
    ("buyers in control, wider window", [("age_min", ">", 8, 15), ("age_min", "<", 90, 180), ("buy_ratio", ">", 2.0, 3.0)]),
    ("post-rug-window pullback", [("age_min", ">", 10, 25), ("age_min", "<", 60, 120), ("dist_hi", "<", -35, -10)]),
    ("settled launch, fresh momentum", [("age_min", ">", 30, 60), ("age_min", "<", 120, 360), ("change_m5", ">", 5, 20),
                                        ("liquidity", ">", 15000, 40000)]),
    ("young, deep pool", [("age_min", ">", 10, 20), ("age_min", "<", 60, 120), ("liquidity", ">", 30000, 80000)]),
    # self-learning (2026-12-10): the trade-outcome model's rug score as a filter. p_rug thresholds are quantiles of
    # today's scores, not absolute; the idea still has to pass all 9 graduation checks like any other
    # (the model already knows older coins rug less, so no upper age bound: low p_rug + past the first rug window)
    ("model says low rug risk", [("p_rug", "<", 0.3, 0.65), ("age_min", ">", 8, 20)]),
]
QUANTILE_FEATS = {"p_rug"}
ARMS = {}  # learner's bandit arms, loaded at the start of each run
MEME_EXITS = {  # (take_profit, stop_loss, trailing_stop, max_hold_min) ranges
    "fast": ((0.2, 0.4), (0.08, 0.15), (0.06, 0.12), (10, 20)),
    "standard": ((0.6, 1.0), (0.2, 0.3), (0.15, 0.25), (45, 75)),
    "wide": ((1.2, 2.0), (0.3, 0.45), (0.25, 0.35), (90, 150)),
}


def meme_family_idea(rng, dist):
    from . import learner
    fams = dict(MEME_FAMILIES)
    usable = [n for n, t in MEME_FAMILIES if all(f in dist for f, *_ in t)]
    name = learner.pick(ARMS, usable, "fam:", rng)
    if not name:
        return None
    rules = [[f, op, nice(quantile(dist[f], rng.uniform(lo, hi)) if f in QUANTILE_FEATS else rng.uniform(lo, hi))]
             for f, op, lo, hi in fams[name]]
    kind = rng.choice(list(MEME_EXITS))
    ex = clamp({k: rng.uniform(*r) for k, r in zip(("take_profit", "stop_loss", "trailing_stop", "max_hold_min"),
                                                     MEME_EXITS[kind])})
    return f"family:{name} ({kind} exits)", None, rules, ex


def random_rule(rng, dist, used=()):
    feats = [f for f in dist if f not in used]
    if not feats:
        return None
    feat = rng.choice(feats)
    op = rng.choice([">", "<"])
    q = rng.uniform(0.5, 0.92) if op == ">" else rng.uniform(0.08, 0.5)
    return [feat, op, nice(quantile(dist[feat], q))]


def exits(rng, p, jitter=True):
    e = {k: p[k] for k in EXIT_KEYS if k in p}
    if jitter:
        e = {k: v * rng.uniform(0.7, 1.4) for k, v in e.items()}
    e = clamp(e)
    if strategies.is_short(p):  # a short idea's mutations stay shorts
        e["side"] = "short"
    return e


def swing_exits(rng):
    """Crypto: wider, slower exits (hours to two days) so a family's edge isn't eaten by the round-trip fee."""
    sl = rng.uniform(0.015, 0.05)
    return clamp({"take_profit": sl * rng.uniform(1.2, 3.0), "stop_loss": sl, "trailing_stop": sl * rng.uniform(0.5, 1.0),
                  "trail_activate": sl * rng.uniform(0.8, 1.6), "max_hold_min": rng.choice([360, 720, 1440, 2880])})


def family_idea(rng, dist, desks):
    fams = [(n, t, "long") for n, t in FAMILIES]
    if config.SHORTS:
        fams += [(n, t, "short") for n, t in SHORT_FAMILIES]
    name, tmpl, side = rng.choice(fams)
    rules = []
    for feat, op, lo, hi in tmpl:
        if feat not in dist:
            return None
        rules.append([feat, op, nice(quantile(dist[feat], rng.uniform(lo, hi)))])
    if len(tmpl) > 1 and rng.random() < 0.25:  # sometimes just the core condition
        rules = rules[:1]
    ex = exits(rng, rng.choice(list(desks.values()))) if rng.random() < 0.4 else swing_exits(rng)
    if side == "short":
        ex["side"] = "short"
        name += " (short)"
    return "family:" + name, None, rules, ex


def make_idea(rng, dist, findings, top, desks):
    if config.CRYPTO:
        if rng.random() < 0.4:
            return family_idea(rng, dist, desks)
        desks = {k: v for k, v in desks.items() if k in CRYPTO_BASES} or desks
        idea = _make_idea(rng, dist, findings, top, desks)
        if idea and idea[0] in ("random", "finding") and idea[1] is None and config.SHORTS and rng.random() < 0.5:
            idea[3]["side"] = "short"  # a stand-alone idea is tried as a short half the time
        return idea
    from . import learner  # self-steering: Thompson sampling picks the generator that has come closest to passing
    gen = learner.pick(ARMS, learner.GENERATORS, "gen:", rng)
    if gen == "family":
        return meme_family_idea(rng, dist)
    return _make_idea(rng, dist, findings, top, desks, gen)


def mutate(rng, dist, par, source="mutation"):
    """A small change to a past idea: one threshold moved, a rule added or dropped, or new exits."""
    base, rules = par["base"], [list(x) for x in json.loads(par["rules"])]
    pp = json.loads(par["params"])
    ex = None if base else exits(rng, pp, jitter=False)
    m = rng.random()
    rules = [x for x in rules if x[0] in dist]
    if not rules:
        return None
    if m < 0.5:  # move one threshold a little
        x = rng.choice(rules)
        v = dist[x[0]]
        q = bisect.bisect_left(v, x[2]) / len(v) + rng.choice([-1, 1]) * rng.uniform(0.04, 0.15)
        x[2] = nice(quantile(v, min(0.97, max(0.03, q))))
    elif m < 0.7 and len(rules) < 3:
        extra = random_rule(rng, dist, {x[0] for x in rules})
        if extra:
            rules.append(extra)
    elif m < 0.85 and len(rules) > 1:
        rules.pop(rng.randrange(len(rules)))
    elif not base:
        ex = exits(rng, pp)
    return source, base, rules, ex


def _make_idea(rng, dist, findings, top, desks, gen=None):
    r = {"finding": 0.0, "mutation": 0.5, "filter": 0.7, "random": 0.9}.get(gen, None)
    r = rng.random() if r is None else r
    usable = [f for f in findings if f["feature"] in dist]
    if usable and r < 0.35:
        f = rng.choice(usable)
        rule = [f["feature"], f["better"], f["split"]]
        if f["scope"] in desks and rng.random() < 0.7:
            return "finding", f["scope"], [rule], None
        rules = [rule]
        extra = random_rule(rng, dist, {f["feature"]})
        if extra and rng.random() < 0.6:
            rules.append(extra)
        return "finding", None, rules, exits(rng, rng.choice(list(desks.values())))
    if top and r < 0.6:
        return mutate(rng, dist, rng.choice(top))
    if r < 0.75:
        base = rng.choice(list(desks))
        rule = random_rule(rng, dist)
        return ("filter", base, [rule], None) if rule else None
    rules, used = [], set()
    for _ in range(rng.choice([1, 2, 2, 3])):
        x = random_rule(rng, dist, used)
        if x:
            rules.append(x)
            used.add(x[0])
    return ("random", None, rules, exits(rng, rng.choice(list(desks.values())))) if rules else None


def build_params(base, rules, ex, desks):
    if base:
        p = dict(desks[base])
        p["base"] = base
    else:
        p = dict(ex)
    p["rules"] = rules
    return p


# ---------------- 3. backtest ----------------
_control = {}


def control(p, parts_out, res):
    """Score of a 'buy everything' strategy with the same exits on the unseen slices. A new strategy's rules
    must add something over that, or it only looks good because the whole market went up."""
    key = (id(parts_out), json.dumps({k: p.get(k) for k in EXIT_KEYS + ("side",)}, sort_keys=True))
    if key not in _control:
        cp = dict(p, rules=[])
        _control[key] = sum(simulate("lab", cp, part)[0]["score"] for part in parts_out)
    res["base_unseen"] = _control[key]
    return _control[key]


HIST_MISSING = {"buy_ratio"}  # history candles carry no buy/sell counts


def backtest(p, base, parts_in, parts_out, base_out):
    if any(r[0] in HIST_MISSING for r in p.get("rules") or []):  # judge such ideas on live slices only
        parts_in = [q for q in parts_in if not next(iter(q), "").startswith("h:")]
    ms_in = [simulate("lab", p, part)[0] for part in parts_in]
    tr_in = sum(m["trades"] for m in ms_in)
    res = {"trades_in": tr_in, "robust": robust(ms_in), "pos": sum(m["score"] > 0 for m in ms_in),
           "n_in": len(parts_in), "unseen": None, "trades_out": None, "base_unseen": base_out.get(base)}
    if tr_in < config.RESEARCH_MIN_TRADES:
        res["why"] = f"too few backtest trades ({tr_in})"
        return res
    if res["robust"] <= 0:
        res["why"] = "lost money on the tuning slices"
        return res
    need = math.ceil(len(parts_in) * 2 / 3)
    if res["pos"] < need:
        res["why"] = f"only worked in {res['pos']} of {len(parts_in)} tuning slices"
        return res
    ms_out = [simulate("lab", p, part)[0] for part in parts_out]
    res["unseen"] = sum(m["score"] for m in ms_out)
    res["trades_out"] = sum(m["trades"] for m in ms_out)
    pnl_out = sum(m["pnl_sol"] for m in ms_out)
    if res["trades_out"] < config.OPT_MIN_TEST_TRADES:
        res["why"] = f"too few trades on unseen slices ({res['trades_out']})"
    elif pnl_out <= 0 or res["unseen"] <= config.OPT_MARGIN:
        res["why"] = "didn't hold up on unseen slices"
    elif base and res["unseen"] <= (res["base_unseen"] or 0) + config.OPT_MARGIN:
        res["why"] = f"no better than {base} on its own"
    elif not base and res["unseen"] <= control(p, parts_out, res) + config.OPT_MARGIN:
        res["why"] = "no better than buying everything with the same exits"
    else:
        res["why"] = None
    return res


# ---------------- 4. forward test, 5. lab desks ----------------
def forward_tests(conn, now):
    rows = conn.execute("SELECT * FROM hypotheses WHERE status='forward'").fetchall()
    if not rows:
        return []
    hist = history(conn, min(r["found_ts"] for r in rows) - (8 if config.CRYPTO else 1) * 3600)  # crypto: 6 h of candles to warm up
    msgs = []
    for h in rows:
        p = json.loads(h["params"])
        _, trades = simulate("lab", p, hist, allow_entry=lambda ts, t0=h["found_ts"]: ts >= t0)
        done = [t for t in trades if t["reason"] != "end of data"]
        m = metrics(done)
        status = "forward"
        if m["trades"] >= config.RESEARCH_FWD_TRADES:
            status = "ready" if m["pnl_sol"] > 0 and m["score"] > 0 else "faded"
        elif now - h["found_ts"] > config.RESEARCH_FWD_MAX_H * 3600:
            status = "expired"
        conn.execute("UPDATE hypotheses SET fwd_trades=?, fwd_pnl=?, fwd_score=?, status=?, ended_ts=? WHERE id=?",
                     (m["trades"], m["pnl_sol"], m["score"], status,
                      now if status in ("faded", "expired") else None, h["id"]))
        if status != "forward":
            what = {"ready": "passed its forward test", "faded": "failed its forward test",
                    "expired": "ran out of time in its forward test"}[status]
            msgs.append(f"Idea #{h['id']} {what} ({m['trades']} trades, {m['pnl_sol']:+.3f} {config.UNIT})")
    return msgs


def lab_live_stats(conn, hid):
    rows = conn.execute("SELECT pnl_sol, size_sol FROM trades WHERE strategy=? AND status='closed'",
                        (f"lab-{hid}",)).fetchall()
    rets = [r["pnl_sol"] / r["size_sol"] for r in rows if r["size_sol"]]
    opens = conn.execute("SELECT COUNT(*) FROM trades WHERE strategy=? AND status='open'", (f"lab-{hid}",)).fetchone()[0]
    return {"n": len(rets), "open": opens, "pnl": sum(r["pnl_sol"] for r in rows),
            "mean_ret": statistics.fmean(rets) if rets else None,
            "win_rate": sum(r > 0 for r in rets) / len(rets) if rets else None}


ZERO_NOTE = "retired: no trades"


def _exec_protected():
    """Desks the executor runs in live or dryrun mode: never auto-retired."""
    try:
        x = db.connect_exec(readonly=True)
        try:
            return {r[0] for r in x.execute("SELECT strategy FROM exec_modes WHERE mode IN ('live','dryrun')")}
        finally:
            x.close()
    except Exception:
        return None  # can't tell: retire nothing this run


def zero_trade_candidates(conn, now, hours=None, kept=None):
    """Lab desks trading on paper for >= hours with <= RETIRE_MAX_TRADES paper trades, not in profit and not winning
    >= RETIRE_KEEP_WINRATE, not in live/dryrun mode and holding nothing: safe to retire."""
    hours = config.RETIRE_ZERO_TRADE_H if hours is None else hours
    if not hours:
        return []
    prot = _exec_protected()
    if prot is None:
        return []
    out = []
    for h in conn.execute("SELECT id, live_ts FROM hypotheses WHERE status IN ('live','graduated') AND live_ts IS NOT NULL "
                          "AND live_ts <= ?", (now - hours * 3600,)).fetchall():
        name = f"lab-{h['id']}"
        if name in prot:
            continue
        n = conn.execute("SELECT COUNT(*) FROM trades WHERE strategy=?", (name,)).fetchone()[0]
        hrs = (now - h["live_ts"]) / 3600
        if n > config.RETIRE_MAX_TRADES:
            continue
        cl = conn.execute("SELECT COUNT(*), COALESCE(SUM(pnl_sol), 0), SUM(pnl_sol > 0) FROM trades "
                          "WHERE strategy=? AND status='closed'", (name,)).fetchone()
        wr = (cl[2] or 0) / cl[0] if cl[0] else None
        keep = ("in profit" if cl[0] and cl[1] > 0 else
                f"wins {wr:.0%}" if cl[0] >= 5 and wr >= config.RETIRE_KEEP_WINRATE else None)
        if keep:
            if kept is not None:
                kept.append({"name": name, "n": n, "why": keep, "pnl": cl[1]})
            continue
        if conn.execute("SELECT 1 FROM trades WHERE strategy=? AND status='open' LIMIT 1", (name,)).fetchone():
            continue  # holding a position: let it close first
        out.append({"id": h["id"], "name": name, "hours": hrs, "n": n, "tph": n / hrs})
    return out


def _why(c):
    if not c["n"]:
        return f"{ZERO_NOTE} in {c['hours']:.1f} h (limit {config.RETIRE_ZERO_TRADE_H:g} h)"
    return (f"retired: too few trades, {c['n']} in {c['hours']:.1f} h (needs more than {config.RETIRE_MAX_TRADES} "
            f"after {config.RETIRE_ZERO_TRADE_H:g} h, or a profit, or a {config.RETIRE_KEEP_WINRATE:.0%}+ win rate)")


def retire_zero_trade(conn, now, push=True):
    done = []
    for c in zero_trade_candidates(conn, now):
        conn.execute("UPDATE hypotheses SET status='retired', ended_ts=?, note=? WHERE id=?",
                     (now, _why(c), c["id"]))
        db.log_event(conn, "research", "lab", f"{c['name']} {_why(c)}; its slot goes to the next idea. "
                     "Restorable from the Leaderboard tab")
        done.append(c)
    if done and push:
        try:
            from .alerts import Push
            Push().send(f"Retired {len(done)} idle strateg{'y' if len(done) == 1 else 'ies'}",
                        ", ".join(f"{c['name']} ({c['n']} trades in {c['hours']:.0f} h)" for c in done), tags="broom")
        except Exception as e:
            log.warning("retire alert failed: %s", e)
    return done


def restore(conn, hid):
    r = conn.execute("SELECT status FROM hypotheses WHERE id=?", (hid,)).fetchone()
    if not r or r["status"] != "retired":
        raise ValueError(f"lab-{hid} is not retired")
    conn.execute("UPDATE hypotheses SET status='live', live_ts=?, ended_ts=NULL, note=? WHERE id=?",
                 (time.time(), f"restored {time.strftime('%Y-%m-%d %H:%M')}", hid))
    db.log_event(conn, "research", "lab", f"lab-{hid} restored from the dashboard: trading on paper again")
    conn.commit()


def manage_lab(conn, now):
    msgs, retired, graduated = [], 0, 0
    for h in conn.execute("SELECT id FROM hypotheses WHERE status='live'").fetchall():
        st = lab_live_stats(conn, h["id"])
        from .consistency import desk as cons_desk
        cons = cons_desk(conn, f"lab-{h['id']}")
        losing = st["n"] >= config.LAB_RETIRE_TRADES and st["mean_ret"] < 0
        erratic = cons["verdict"] == "inconsistent"
        if (not losing and cons["n"] >= config.GRAD_TRADES and (cons["score"] or 0) >= config.GRAD_SCORE
                and (cons["no_best"] or 0) > 0 and cons["pnl"] > 0):  # proved itself: becomes a full desk
            conn.execute("UPDATE hypotheses SET status='graduated', note=? WHERE id=?",
                         (f"graduated {time.strftime('%Y-%m-%d %H:%M')}: consistency {cons['score']}/100 over {cons['n']} trades", h["id"]))
            dp = 2 if config.CRYPTO else 3
            db.log_event(conn, "research", "graduate",
                         f"lab-{h['id']} graduated to a full desk: consistency {cons['score']}/100 over its last {cons['n']} trades, "
                         f"{cons['pnl']:+.{dp}f} {config.UNIT}, still in profit without its best trade "
                         f"({cons['no_best']:+.{dp}f}). It now trades at full size and its lab slot goes to a new idea")
            continue
        if losing or erratic:
            why = (f"avg {ret_pct(st['mean_ret'])} a trade" if losing else
                   f"inconsistent: consistency {cons['score']}/100, profit factor {cons['pf'] or 0:.2f}")
            conn.execute("UPDATE hypotheses SET status='retired', ended_ts=?, note=? WHERE id=?",
                         (now, f"retired live: {st['n']} trades, {why}", h["id"]))
            msgs.append(f"Lab desk lab-{h['id']} retired after {st['n']} live trades ({why})")
            retired += 1
    for c in retire_zero_trade(conn, now):
        msgs.append(f"Lab desk {c['name']} {_why(c)}")
        retired += 1
    def shape(h):  # same desk + same conditions (thresholds aside) = basically the same idea
        return h["base"], sorted((r[0], r[1]) for r in json.loads(h["rules"])), side_in(h["params"])
    live_rows = conn.execute("SELECT base, rules, params FROM hypotheses WHERE status='live'").fetchall()
    live, shapes = len(live_rows), [shape(h) for h in live_rows]
    per_base = {}
    for h in live_rows:
        per_base[h["base"]] = per_base.get(h["base"], 0) + 1
    for h in ([] if config.LADDER else conn.execute("SELECT * FROM hypotheses WHERE status='ready' ORDER BY fwd_score DESC").fetchall()):
        # one ladder: lab slots are filled by pipeline candidates (pipeline.ladder_to_lab), never straight from research
        if live >= config.LAB_SLOTS:
            break
        if shape(h) in shapes or per_base.get(h["base"], 0) >= config.LAB_MAX_PER_BASE:
            continue  # the same idea again, or too many slots on one base desk (they all make the same bet)
        shapes.append(shape(h))
        per_base[h["base"]] = per_base.get(h["base"], 0) + 1
        conn.execute("UPDATE hypotheses SET status='live', live_ts=? WHERE id=?", (now, h["id"]))
        msgs.append(f"New lab desk lab-{h['id']} is trading: {describe(h['base'], json.loads(h['rules']), h['params'])}")
        live += 1
        graduated += 1
    return msgs, retired, graduated


# ---------------- one run ----------------
def research(conn, rng=None):
    rng = rng or random.Random()
    t0 = now = time.time()
    db.beat(conn, "research", "running", "studying trades and testing ideas")
    conn.commit()

    msgs = forward_tests(conn, now)
    lab_msgs, retired, graduated = manage_lab(conn, now)
    msgs += lab_msgs
    if config.LADDER and not config.CRYPTO:
        try:
            from . import pipeline
            moved = pipeline.ladder_to_lab(conn, now)
            msgs += moved
            graduated += len(moved)
        except Exception:
            log.exception("ladder: candidate -> lab failed")

    conn.commit()  # release the write lock: the backtests below take minutes and other workers must keep writing
    if config.CRYPTO:  # load the candles first: the autopsy's strength-vs-BTC feature needs BTC's closes
        hist = history(conn, now - CRYPTO_DAYS * 86400)
    findings, n_studied = autopsy(conn)
    conn.execute("DELETE FROM findings")
    for f in findings:
        conn.execute("INSERT INTO findings(ts, scope, feature, split, better, n_hi, n_lo, ret_hi, ret_lo, win_hi, "
                     "win_lo, t, text) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (now, f["scope"], f["feature"], f["split"], f["better"], f["n_hi"], f["n_lo"], f["ret_hi"],
                      f["ret_lo"], f["win_hi"], f["win_lo"], f["t"], f["text"]))

    if not config.CRYPTO:
        hist = load_history(conn, now - config.RESEARCH_WINDOW_H * 3600)
        if config._f("RESEARCH_SKIP_BAD_VENUES", 1):  # venues Jupiter can't really trade (FluxBeam's fake ramps) made
            from . import pipeline                     # almost every idea look +100% a trade: leave them out
            ven, bad = pipeline.venue_map(conn), pipeline.untradeable_venues(conn)
            hist = {m: v for m, v in hist.items() if ven.get(m) not in bad}
    n_snaps = sum(len(v) for v in hist.values())
    result = {"findings": [f["text"] for f in findings], "trades_studied": n_studied, "events": msgs}
    if n_snaps < config.OPT_MIN_SNAPSHOTS:
        for m in msgs:
            db.log_event(conn, "research", "lab", m)
        db.beat(conn, "research", "ok", f"waiting for data ({n_snaps}/{config.OPT_MIN_SNAPSHOTS} snapshots)")
        conn.commit()
        result["skipped"] = "not enough data"
        return result

    dist = precompute(hist)
    first = min(s["ts"] for v in hist.values() for s in v)
    k = max(3, config.OPT_SEGMENTS)
    edges = [first + (now + 1 - first) * i / k for i in range(k + 1)]
    parts = slices(hist, edges)
    parts_in, parts_out = parts[:k - config.OPT_HOLDOUT], parts[k - config.OPT_HOLDOUT:]
    from .backfill import tuning_slices
    parts_in = tuning_slices(now - config.RESEARCH_WINDOW_H * 3600) + parts_in  # memecoins: months of launches too
    desks = current_params(conn)
    bases = [n for n in desks if not config.CRYPTO or n in CRYPTO_BASES]
    base_out = {n: sum(simulate(n, desks[n], part)[0]["score"] for part in parts_out) for n in bases}

    top = conn.execute("SELECT * FROM hypotheses WHERE robust > 0 AND trades_in >= ? ORDER BY ts DESC, robust DESC "
                       "LIMIT 40", (config.RESEARCH_MIN_TRADES,)).fetchall()
    top = sorted(top, key=lambda r: -(r["robust"] or 0))[:8]
    seen = {idea_key(r["base"], [list(x) for x in json.loads(r["rules"])], side_in(r["params"])) for r in conn.execute(
        "SELECT base, rules, params FROM hypotheses WHERE status IN ('forward','ready','live')")}
    if not config.CRYPTO:  # graduation pipeline: strategies the owner dropped are never regenerated
        from . import pipeline
        seen |= pipeline.blacklist_keys(conn)
    n_forward = conn.execute("SELECT COUNT(*) FROM hypotheses WHERE status='forward'").fetchone()[0]
    focus = []
    if config.PRIORITY:  # promising desks (leaderboard): their own idea, as a parent for variants
        from .leaderboard import load_promising
        for name in load_promising(conn):
            if name.startswith("lab-") and name[4:].isdigit():
                h = conn.execute("SELECT * FROM hypotheses WHERE id=?", (int(name[4:]),)).fetchone()
                if h and json.loads(h["rules"] or "[]"):
                    focus.append(h)
            elif name in desks:  # a default desk: add one filter rule to it
                focus.append({"base": name, "rules": json.dumps([random_rule(rng, dist) or []]), "params": json.dumps(desks[name])})
        focus = [f for f in focus if json.loads(f["rules"]) and json.loads(f["rules"])[0]]
        if focus:
            msgs.append(f"Research focus: {round(100 * config.RESEARCH_FOCUS)}% of ideas are variants of promising desks "
                        f"({', '.join(sorted(load_promising(conn)))})")

    if not config.CRYPTO:
        from . import learner
        learner.ensure(conn)
        ARMS.clear()
        ARMS.update(learner.load_arms(conn))
    conn.commit()  # findings saved; no write transaction stays open during the backtests
    tested, passed, misses, duds = 0, [], [], []
    tries = 0
    while tested < config.RESEARCH_IDEAS and tries < config.RESEARCH_IDEAS * 4:
        tries += 1
        if focus and rng.random() < config.RESEARCH_FOCUS:  # promising desks: try close variants of them
            f = rng.choice(focus)
            idea = mutate(rng, dist, f, "focus") if f is not None else None
        else:
            idea = make_idea(rng, dist, findings, top, desks)
        if not idea:
            continue
        source, base, rules, ex = idea
        key = idea_key(base, rules, strategies.side_of(ex))
        if key in seen:
            continue
        seen.add(key)
        tested += 1
        p = build_params(base, rules, ex, desks)
        res = backtest(p, base, parts_in, parts_out, base_out)
        if res["trades_in"] < config.RESEARCH_MIN_TRADES:
            duds.append(source)  # the learner scores an idea that barely trades as a zero, so its arm loses budget
        row = (source, base, rules, p, res)
        (passed if res["why"] is None else misses).append(row)

    hids = {}  # fingerprint -> hypothesis id, for the graduation pipeline

    def save(row, status, note):
        source, base, rules, p, res = row
        conn.execute(
            "INSERT INTO hypotheses(ts, source, base, rules, params, status, robust, unseen, trades_in, trades_out, "
            "pos_slices, n_in, base_unseen, found_ts, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now, source, base, json.dumps(rules), json.dumps(p), status, round(res["robust"], 4),
             None if res["unseen"] is None else round(res["unseen"], 4), res["trades_in"], res["trades_out"],
             res["pos"], res["n_in"], None if res["base_unseen"] is None else round(res["base_unseen"], 4),
             now, note))
        hid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        hids[idea_key(base, rules, strategies.side_of(p))] = hid
        return hid

    passed.sort(key=lambda r: -(r[4]["unseen"] or 0))
    room = max(0, MAX_FORWARD - n_forward)
    for row in passed[:room]:
        hid = save(row, "forward", "passed backtest, now forward testing on new data")
        msgs.append(f"Idea #{hid} passed its backtest and is now forward testing: {describe(row[1], row[2], row[3])}")
    for row in passed[room:]:
        save(row, "rejected", "passed backtest, but the forward-test queue was full")
    misses = [r for r in misses if r[4]["trades_in"] >= config.RESEARCH_MIN_TRADES]  # ideas that actually traded
    misses.sort(key=lambda r: -r[4]["robust"])
    for row in misses[:5]:  # keep the closest misses so the next run can mutate them
        save(row, "rejected", row[4]["why"])
    conn.execute("DELETE FROM hypotheses WHERE status='rejected' AND id NOT IN "
                 "(SELECT id FROM hypotheses WHERE status='rejected' ORDER BY ts DESC LIMIT 200)")
    conn.commit()
    if not config.CRYPTO:  # graduation pipeline: rug-aware checks on this run's ideas; passing ones become Newbies
        try:
            from . import pipeline
            msgs += pipeline.research_hook(conn, passed, misses, parts_in, parts_out, rng, now, hids,
                                           recent=hist, recent_since=now - config.RESEARCH_WINDOW_H * 3600)
        except Exception:
            log.exception("graduation pipeline research step failed")
            conn.rollback()
        try:  # self-learning: bandit credit, calibration record, model retrain (each step guarded)
            from . import learner
            result["learner"] = learner.after_run(conn, t0, duds=duds)
        except Exception:
            log.exception("learner step failed")
            conn.rollback()

    took = time.time() - t0
    conn.execute("INSERT INTO research_runs VALUES (?,?,?,?,?,?,?,?,?)",
                 (now, tested, len(passed), graduated, retired, len(findings), took, n_snaps,
                  (now - first) / 3600))
    db.log_event(conn, "research", "run", f"Research: studied {n_studied} trades ({len(findings)} findings), "
                                          f"tested {tested} new ideas, {len(passed)} passed the backtest")
    for m in msgs:
        db.log_event(conn, "research", "lab", m)
    db.beat(conn, "research", "ok", f"idle, next run in {config.RESEARCH_EVERY_MIN:g} min")
    conn.commit()
    result.update({"tested": tested, "passed": len(passed), "took": round(took, 1),
                   "closest_misses": [(describe(r[1], r[2], r[3]), r[4]["why"], round(r[4]["robust"], 2)) for r in misses[:5]]})
    return result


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
        for k, v in research(conn).items():
            print(k, json.dumps(v, indent=1, default=str) if isinstance(v, list) else v)
        return
    stopped = []
    signal.signal(signal.SIGTERM, lambda *_: stopped.append(1))
    signal.signal(signal.SIGINT, lambda *_: stopped.append(1))
    log.info("Research brain running on %s, every %g min. Ctrl+C to stop.", db.DB_PATH, config.RESEARCH_EVERY_MIN)
    next_run = 0.0
    while not stopped:
        if time.time() >= next_run:
            try:
                config.refresh_unit_usd()
                res = research(conn)
                log.info("research: tested %s, passed %s, took %ss", res.get("tested"), res.get("passed"), res.get("took"))
            except Exception:
                log.exception("research run failed")
                db.beat(conn, "research", "error", "run failed, will retry")
                conn.commit()
            next_run = time.time() + config.RESEARCH_EVERY_MIN * 60
        if int(time.time()) % 10 == 0 and next_run - time.time() > 60:  # control centre: "run research now"
            try:
                from . import control
                asked = control.get(conn, ttl=0).get("research_now") or 0
                if asked > (next_run - config.RESEARCH_EVERY_MIN * 60):
                    next_run = 0.0
            except Exception:
                pass
        if int(time.time()) % 60 == 0:
            db.beat(conn, "research", "ok", f"idle, next run in {max(0, (next_run - time.time()) / 60):.0f} min")
            conn.commit()
        time.sleep(1)


if __name__ == "__main__":
    main()
