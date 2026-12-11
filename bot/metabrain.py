"""Meta-brain: the brain that weighs the other brains.

Every buy records what each brain said at that moment:
  news   news brain score (crypto) / smart-money score (memecoins)   positive = bullish
  odds   time machine: average replayed result in R (0 when it abstained)
  edge   time machine: chance of target first minus chance of stop first
  form   the desk's recent live form (capital-allocation weight - 1)
  regime crypto: +1 when the desk's style fits the market regime, -1 when it doesn't; memecoins: smart buyers count
When trades close, a small ridge regression learns how much each input actually predicted the result, and a
leave-one-out test checks whether the combined score has any real skill. Until it has (enough trades, and
out-of-sample predictions that line up with outcomes) it only watches and records. Once it has, it:
  - sizes each buy by its predicted result (x0.5 .. x1.5), replacing the news and time machine size nudges
  - skips buys it predicts clearly lose
Hard safety blocks (severe news, odds against, guardrails) are never overridden.
"""
import json
import math
import time

from . import config

FEATURES = ("news", "odds", "edge", "form", "regime", "rug")
LABELS = {"rug": "Rug model (learned P(rug))", "news": "News brain" if config.CRYPTO else "Smart money", "odds": "Time machine (avg result)",
          "edge": "Time machine (target vs stop odds)", "form": "Desk form", "regime": "Regime fit" if config.CRYPTO
          else "Smart buyers"}
MIN_TRADES = 30          # closed trades with inputs before it may act
MIN_SKILL = 0.10         # leave-one-out correlation between predicted and real results needed to act
RIDGE = 8.0              # shrinkage: as if this many extra trades said "no effect"
CAP = (-0.10, 0.10) if config.CRYPTO else (-1.0, 3.0)   # clip extreme results so one moonshot can't dominate
TREND_DESKS = ("trend_follow", "range_breakout")
RANGE_DESKS = ("mean_reversion",)
_cache = {"ts": 0, "v": None}


def features(name, news_state, tm, weight, regime, p_rug=None):
    st = news_state or {}
    if config.CRYPTO:
        if regime == "trend":
            fit = 1 if name in TREND_DESKS else (-1 if name in RANGE_DESKS else 0)
        elif regime == "range":
            fit = 1 if name in RANGE_DESKS else (-1 if name in TREND_DESKS else 0)
        else:
            fit = 0
    else:
        fit = len(st.get("buyers") or {})
    ok = bool(tm and tm.get("ok"))
    return {"news": float(st.get("score") or 0.0),
            "odds": float(tm.get("avg_r") or 0.0) if ok else 0.0,
            "edge": float((tm.get("p_target") or 0) - (tm.get("p_stop") or 0)) if ok else 0.0,
            "form": float(weight) - 1.0, "regime": float(fit),
            **({"rug": float(p_rug)} if p_rug is not None else {})}  # absent = the rug model had no score


def record(conn, trade_id, name, feats, pred, mult, active):
    conn.execute("INSERT OR REPLACE INTO meta_inputs(trade_id, ts, strategy, features, pred, mult, active) "
                 "VALUES (?,?,?,?,?,?,?)", (trade_id, time.time(), name, json.dumps(feats), pred, mult, int(active)))


def _solve(A, b):
    n = len(b)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(M[r][c]))
        if abs(M[p][c]) < 1e-12:
            return None
        M[c], M[p] = M[p], M[c]
        for r in range(n):
            if r != c:
                f = M[r][c] / M[c][c]
                M[r] = [x - f * y for x, y in zip(M[r], M[c])]
    return [M[i][n] / M[i][i] for i in range(n)]


def _fit(X, y):
    """Ridge on standardized inputs. Returns (intercept, weights per sd, means, sds)."""
    n, k = len(X), len(X[0])
    mu = [sum(r[j] for r in X) / n for j in range(k)]
    sd = [math.sqrt(sum((r[j] - mu[j]) ** 2 for r in X) / n) or 1.0 for j in range(k)]
    Z = [[(r[j] - mu[j]) / sd[j] for j in range(k)] for r in X]
    ym = sum(y) / n
    A = [[sum(z[i] * z[j] for z in Z) + (RIDGE if i == j else 0) for j in range(k)] for i in range(k)]
    b = [sum(z[i] * (yy - ym) for z, yy in zip(Z, y)) for i in range(k)]
    w = _solve(A, b) or [0.0] * k
    return ym, w, mu, sd


def _predict(model, x):
    ym, w, mu, sd = model
    return ym + sum(wj * (xj - m) / s for wj, xj, m, s in zip(w, x, mu, sd))


def _corr(a, b):
    n = len(a)
    if n < 3:
        return None
    ma, mb = sum(a) / n, sum(b) / n
    va, vb = sum((x - ma) ** 2 for x in a), sum((x - mb) ** 2 for x in b)
    if va <= 0 or vb <= 0:
        return None
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / math.sqrt(va * vb)


def learn(conn, force=False, persist=True):
    if not force and _cache["v"] and time.time() - _cache["ts"] < 600:
        return _cache["v"]
    # real trades plus shadow trades (buys a cap or brain blocked, followed invisibly): the most recent 400
    try:
        rows = conn.execute(
            "SELECT * FROM (SELECT m.features, t.pnl_sol / t.size_sol AS ret, t.exit_ts, 0 AS shadow FROM meta_inputs m "
            "JOIN trades t ON t.id = m.trade_id WHERE t.status='closed' AND t.size_sol > 0 "
            "UNION ALL SELECT features, ret, exit_ts, 1 FROM shadow_trades WHERE status='closed' AND ret IS NOT NULL "
            "AND features IS NOT NULL) ORDER BY exit_ts DESC LIMIT 400").fetchall()[::-1]
    except Exception:  # an older database without the shadow table
        rows = conn.execute(
            "SELECT m.features, t.pnl_sol / t.size_sol AS ret, t.exit_ts, 0 AS shadow FROM meta_inputs m JOIN trades t "
            "ON t.id = m.trade_id WHERE t.status='closed' AND t.size_sol > 0 ORDER BY t.exit_ts DESC LIMIT 400").fetchall()[::-1]
    X, y, has_rug = [], [], []
    for r in rows:
        f = json.loads(r["features"])
        X.append([float(f.get(k, 0.0)) for k in FEATURES])
        has_rug.append("rug" in f)
        y.append(max(CAP[0], min(CAP[1], r["ret"])))
    n = len(y)
    RJ = FEATURES.index("rug")
    rug_vals = [x[RJ] for x, h in zip(X, has_rug) if h]
    rug_mean = sum(rug_vals) / len(rug_vals) if rug_vals else 0.0
    for x, h in zip(X, has_rug):  # trades from before the link (or with no score) count as "average rug risk"
        if not h:
            x[RJ] = rug_mean
    n_shadow = sum(r["shadow"] for r in rows)
    informed = sum(1 for x in X if any(x))  # trades where at least one brain had something to say
    v = {"n": n, "informed": informed, "min_trades": MIN_TRADES, "active": False, "skill": None, "inputs": [],
         "ts": time.time(), "shadow": n_shadow}
    def loo_skill(XX):
        loo = []
        for i in range(n):  # leave-one-out: predict each trade from a model that never saw it
            m = _fit(XX[:i] + XX[i + 1:], y[:i] + y[i + 1:])
            loo.append(_predict(m, XX[i]))
        return _corr(loo, y)

    # the rug model's score is used only once enough trades carry it AND it improves the out-of-sample skill;
    # otherwise its column is held constant (weight 0)
    v["rug"] = {"used": len(rug_vals), "needs": MIN_TRADES, "on": False, "skill_with": None, "skill_without": None}
    X_on = X
    X_off = [x[:RJ] + [rug_mean] + x[RJ + 1:] for x in X]
    if n >= 8:
        base_skill = loo_skill(X_off)
        v["rug"]["skill_without"] = base_skill
        if len(rug_vals) >= MIN_TRADES:
            with_skill = loo_skill(X)
            v["rug"]["skill_with"] = with_skill
            v["rug"]["on"] = (with_skill or -1) > (base_skill or 0) + 0.01
        if not v["rug"]["on"]:
            X = X_off
        model = _fit(X, y)
        v["skill"] = v["rug"]["skill_with"] if v["rug"]["on"] else base_skill
        v["rug_mean"] = rug_mean
        ysd = math.sqrt(sum((t - model[0]) ** 2 for t in y) / n) or 1.0
        for j, k in enumerate(FEATURES):
            col = [x[j] for x in X]
            c = _corr(col, y)
            used = len(rug_vals) if k == "rug" else sum(1 for x in col if x != 0)
            if k == "rug":
                c = _corr([x[j] for x, h in zip(X_on, has_rug) if h], [t for t, h in zip(y, has_rug) if h]) if len(rug_vals) >= 3 else None
            v["inputs"].append({"key": k, "label": LABELS[k], "weight": model[1][j], "per_sd": model[1][j] / ysd,
                                "corr": c, "used": used,
                                "verdict": ("not enough data" if used < 10 or c is None else
                                            "helps" if c > 0.1 else "hurts" if c < -0.1 else "no clear effect")})
        v["model"] = [model[0], model[1], model[2], model[3]]
        v["ysd"] = ysd
        v["active"] = informed >= MIN_TRADES and (v["skill"] or 0) >= MIN_SKILL
    v["why"] = (f"acting: {informed} trades with brain inputs, out-of-sample skill {v['skill']:+.2f}" if v["active"] else
                f"watching: {informed}/{MIN_TRADES} closed trades where a brain had a say" if informed < MIN_TRADES else
                f"watching: out-of-sample skill {(v['skill'] or 0):+.2f} is below {MIN_SKILL}, its score isn't trusted yet")
    if n_shadow:
        v["why"] += f" (learning from {n - n_shadow} real + {n_shadow} shadow trades)"
    if persist:  # only the trader writes (the dashboard must never hold a write lock)
        conn.execute("INSERT INTO kv(key, value) VALUES ('meta_brain', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (json.dumps(v),))
    _cache.update(ts=time.time(), v=v)
    return v


def decide(conn, feats):
    """(predicted result, size multiplier or None to skip, active). Inactive: (pred or None, 1.0, False)."""
    v = learn(conn)
    if not v.get("model"):
        return None, 1.0, False
    ym, w, mu, sd = v["model"]
    x = [feats.get(k, v.get("rug_mean", 0.0) if k == "rug" else 0.0) for k in FEATURES]
    pred = _predict((ym, w, mu, sd), x)
    j = FEATURES.index("rug")
    lift = w[j] * (x[j] - mu[j]) / sd[j]
    if lift > 0:  # the rug score may only lower the prediction (shrink or skip a buy), never raise it
        pred -= lift
    if not v["active"]:
        return pred, 1.0, False
    z = (pred - ym) / (v["ysd"] or 1.0)
    if pred < -config.RET_SCALE and z < -1.0:  # clearly below its usual result and negative in absolute terms
        return pred, None, True
    return pred, round(max(0.5, min(1.5, 1 + 0.5 * z)), 2), True


def backfill(conn):
    """Give trades made before the meta-brain existed the inputs we can still recover (time machine odds, regime)."""
    rows = conn.execute(
        "SELECT t.id, t.strategy, t.regime, c.ok, c.avg_r, c.p_target, c.p_stop FROM trades t "
        "LEFT JOIN tm_checks c ON c.trade_id = t.id WHERE t.status IN ('open','closed') "
        "AND t.id NOT IN (SELECT trade_id FROM meta_inputs)").fetchall()
    for r in rows:
        tm = {"ok": r["ok"], "avg_r": r["avg_r"], "p_target": r["p_target"], "p_stop": r["p_stop"]}
        f = features(r["strategy"], None, tm, 1.0, r["regime"])
        conn.execute("INSERT OR IGNORE INTO meta_inputs(trade_id, ts, strategy, features, pred, mult, active) "
                     "VALUES (?,?,?,?,NULL,1.0,0)", (r["id"], time.time(), r["strategy"], json.dumps(f)))
    return len(rows)
