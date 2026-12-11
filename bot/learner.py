"""Self-learning loop (memecoins, paper only). Runs inside the research worker after each run; no extra process.

1. Trade-outcome model: a small logistic regression (pure Python, no numpy) trained on every closed paper trade and
   shadow trade (void and untradeable venues left out), with the entry-time market features. Target: did it rug.
   A second linear model predicts the trade's return. Walk-forward: trained on the older 80%, scored on the newest
   20%; a new model replaces the active one only if it beats it on that same held-out slice. Every model is versioned.
   Leakage guard: the model only learns from trades entered before the graduation checks' out-of-sample window, so
   the "holds up out of sample" check stays honest when an idea uses the model's score.
2. The active model adds a feature, p_rug, to every snapshot. Research can put it in ideas ("p_rug < 0.2"), and
   those ideas still face all 9 graduation checks: the model is an input, never a shortcut.
3. Self-steering research: Thompson sampling over idea generators and memecoin families. Reward = share of the
   9 checks an idea passed (plus a bonus if it graduated), decayed so old luck fades.
4. Self-calibration: each run records the re-estimated real-price gap and hidden-rug charge.
"""
import json
import logging
import math
import os
import random
import time
from pathlib import Path

from . import config, db

log = logging.getLogger("learner")
ROOT = Path(__file__).resolve().parent.parent
MODEL_FILE = Path(os.environ.get("LEARN_MODEL_FILE", str(ROOT / "data" / "model_active.json")))
FEATS = ["age_min", "liquidity", "buy_ratio", "change_m5", "change_h1", "vol_mult", "dist_hi", "zscore", "trend", "hour_eet"]
RETRAIN_MIN = config._f("LEARN_RETRAIN_MIN", 45.0)
MIN_SAMPLES = 200
DECAY = 0.97          # bandit memory per research run (~30 min): a result from a day ago weighs ~0.24
EXPLORE = 0.15        # share of picks made uniformly at random, so no arm is ever starved
FEATURE_WINDOW = 40

SCHEMA = """
CREATE TABLE IF NOT EXISTS learn_samples (src TEXT, ref INTEGER, ts REAL, feats TEXT, rug INTEGER, ret REAL,
    PRIMARY KEY (src, ref));
CREATE TABLE IF NOT EXISTS learn_models (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, n_train INTEGER, n_val INTEGER,
    rug_rate REAL, logloss REAL, auc REAL, prev_logloss REAL, ret_corr REAL, promoted INTEGER, note TEXT, model TEXT);
CREATE TABLE IF NOT EXISTS learn_arms (arm TEXT PRIMARY KEY, kind TEXT, a REAL, b REAL, n INTEGER, last_reward REAL, ts REAL);
CREATE TABLE IF NOT EXISTS learn_calib (ts REAL, gap REAL, hidden_rug REAL, n INTEGER);
CREATE TABLE IF NOT EXISTS learn_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, text TEXT);
"""


def ensure(conn):
    conn.executescript(SCHEMA)


def note(conn, text):
    conn.execute("INSERT INTO learn_log(ts, text) VALUES (?,?)", (time.time(), text))
    conn.execute("DELETE FROM learn_log WHERE id NOT IN (SELECT id FROM learn_log ORDER BY id DESC LIMIT 300)")


# ---------------- scoring (used by strategies.features in every worker) ----------------
_cache = {"mtime": None, "checked": 0.0, "model": None}


def active_model():
    now = time.time()
    if now - _cache["checked"] > 30:
        _cache["checked"] = now
        try:
            m = MODEL_FILE.stat().st_mtime
            if m != _cache["mtime"]:
                _cache["model"] = json.loads(MODEL_FILE.read_text())
                _cache["mtime"] = m
        except (OSError, ValueError):
            _cache["model"], _cache["mtime"] = None, None
    return _cache["model"]


def hour_eet(ts):
    return (time.gmtime(ts).tm_hour + 2) % 24


def vector(f, model):
    x = []
    for k, mu, sd in zip(model["feats"], model["mu"], model["sd"]):
        v = f.get(k)
        if v is None or (isinstance(v, float) and math.isnan(v)):
            v = mu
        if k in ("liquidity", "vol_mult", "buy_ratio", "age_min"):
            v = math.log1p(max(0.0, v))
        x.append(max(-6.0, min(6.0, (v - mu) / sd if sd else 0.0)))
    return x


def _sig(z):
    return 1 / (1 + math.exp(-max(-30, min(30, z))))


def predict(model, f):
    x = vector(f, model)
    return _sig(model["b"] + sum(w * v for w, v in zip(model["w"], x)))


def score(f, ts=None):
    """P(rug) for a feature dict, or None when no model is active."""
    m = active_model()
    if not m:
        return None
    g = dict(f)
    if ts is not None:
        g["hour_eet"] = hour_eet(ts)
    try:
        return round(predict(m, g), 4)
    except (TypeError, ValueError, KeyError):
        return None


# ---------------- training data ----------------
def _entry_features(conn, mint, ts):
    from .backtest import SNAP_COLS
    from .strategies import features
    rows = conn.execute(f"SELECT {SNAP_COLS} FROM snapshots WHERE mint=? AND ts<=? ORDER BY ts DESC LIMIT ?",
                        (mint, ts + 1, FEATURE_WINDOW)).fetchall()
    if not rows:
        return None
    created = conn.execute("SELECT pair_created_at FROM tokens WHERE mint=?", (mint,)).fetchone()
    hist = [dict(r) for r in reversed(rows)]
    for h in hist:
        h["pair_created_at"] = created[0] if created else None
    f = features(hist) or {}
    f.pop("p_rug", None)
    f["hour_eet"] = hour_eet(ts)
    return {k: f.get(k) for k in FEATS}


def collect(conn, limit=4000):
    """New closed trades -> learn_samples (features computed once per trade)."""
    from . import pipeline
    bad = pipeline.untradeable_venues(conn)
    ven = pipeline.venue_map(conn)
    srcs = [("paper", "SELECT id, mint, entry_ts, pnl_sol / size_sol AS ret, exit_reason FROM trades "
                      "WHERE status='closed' AND size_sol > 0"),
            ("shadow", "SELECT id, mint, entry_ts, ret, exit_reason FROM shadow_trades WHERE status='closed' AND ret IS NOT NULL"),
            ("pipeline", "SELECT id, mint, entry_ts, ret, exit_reason FROM pipeline_trades WHERE status='closed' AND ret IS NOT NULL")]
    added = 0
    for src, q in srcs:
        have = {r[0] for r in conn.execute("SELECT ref FROM learn_samples WHERE src=?", (src,))}
        for r in conn.execute(q + " ORDER BY id DESC LIMIT ?", (limit,)).fetchall():
            if r["id"] in have or ven.get(r["mint"]) in bad:
                continue
            f = _entry_features(conn, r["mint"], r["entry_ts"])
            if not f:
                continue
            ret = r["ret"] or 0.0
            conn.execute("INSERT OR IGNORE INTO learn_samples VALUES (?,?,?,?,?,?)",
                         (src, r["id"], r["entry_ts"], json.dumps(f), int(pipeline.is_rug(ret, r["exit_reason"])), ret))
            added += 1
    return added + collect_tracker(conn, limit, bad, ven)


def collect_tracker(conn, limit=4000, bad=(), ven=None):
    """Brain -> learning link: every coin the tracker followed to a settled outcome is one more rug example.
    Features are the coin's snapshots up to the moment it passed our filters (nothing later); the label is the
    tracker's verdict (rugged, or fell 90%+ below the pass price). ret stays NULL: these were not trades, so they
    teach the rug odds only, never the expected-return part of the model."""
    ven = ven or {}
    have = {r[0] for r in conn.execute("SELECT ref FROM learn_samples WHERE src='tracker'")}
    try:
        rows = conn.execute(
            "SELECT rowid AS id, mint, passed_at, verdict, low_ret FROM token_research WHERE passed_at IS NOT NULL "
            "AND (verdict IN ('rugged','mooned','dead') OR ret_4h IS NOT NULL) ORDER BY passed_at DESC LIMIT ?",
            (limit,)).fetchall()
    except Exception:  # database without the tracker
        return 0
    added = 0
    for r in rows:
        if r["id"] in have or ven.get(r["mint"]) in bad:
            continue
        f = _entry_features(conn, r["mint"], r["passed_at"])
        if not f:
            continue
        rug = int(r["verdict"] == "rugged" or (r["low_ret"] is not None and r["low_ret"] <= -0.9))
        conn.execute("INSERT OR IGNORE INTO learn_samples VALUES (?,?,?,?,?,NULL)",
                     ("tracker", r["id"], r["passed_at"], json.dumps(f), rug))
        added += 1
    return added


# ---------------- models ----------------
def fit_logistic(X, y, l2=0.01, epochs=300, lr=0.3):
    n, d = len(X), len(X[0])
    w, b = [0.0] * d, 0.0
    pos = sum(y) / n
    b = math.log(max(1e-3, pos) / max(1e-3, 1 - pos))
    for _ in range(epochs):
        gw, gb = [0.0] * d, 0.0
        for x, t in zip(X, y):
            e = _sig(b + sum(wi * xi for wi, xi in zip(w, x))) - t
            gb += e
            for j in range(d):
                gw[j] += e * x[j]
        b -= lr * gb / n
        w = [wi - lr * (g / n + l2 * wi) for wi, g in zip(w, gw)]
    return w, b


def fit_linear(X, y, l2=1.0):
    """Ridge regression by gradient descent (returns are clipped so one +900% fluke can't own the fit)."""
    y = [max(-1.0, min(1.5, v)) for v in y]
    n, d = len(X), len(X[0])
    w, b = [0.0] * d, sum(y) / n
    for _ in range(300):
        gw, gb = [0.0] * d, 0.0
        for x, t in zip(X, y):
            e = b + sum(wi * xi for wi, xi in zip(w, x)) - t
            gb += e
            for j in range(d):
                gw[j] += e * x[j]
        b -= 0.2 * gb / n
        w = [wi - 0.2 * (g / n + l2 * wi / n) for wi, g in zip(w, gw)]
    return w, b


def logloss(p, y):
    return -sum(t * math.log(max(1e-6, q)) + (1 - t) * math.log(max(1e-6, 1 - q)) for q, t in zip(p, y)) / len(y)


def auc(p, y):
    pos = [q for q, t in zip(p, y) if t]
    neg = [q for q, t in zip(p, y) if not t]
    if not pos or not neg:
        return None
    pairs = sorted([(q, 1) for q in pos] + [(q, 0) for q in neg])
    rank_sum, i = 0.0, 0
    while i < len(pairs):  # average ranks for ties
        j = i
        while j < len(pairs) and pairs[j][0] == pairs[i][0]:
            j += 1
        r = (i + j + 1) / 2
        rank_sum += r * sum(1 for k in range(i, j) if pairs[k][1])
        i = j
    return (rank_sum - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg))


def corr(a, b):
    n = len(a)
    if n < 3:
        return None
    ma, mb = sum(a) / n, sum(b) / n
    sa = math.sqrt(sum((x - ma) ** 2 for x in a))
    sb = math.sqrt(sum((x - mb) ** 2 for x in b))
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (sa * sb) if sa and sb else None


def build(rows):
    """rows: [(feats dict, rug, ret)] -> a model dict with standardisation stats."""
    cols = {k: [] for k in FEATS}
    for f, _, _ in rows:
        for k in FEATS:
            v = f.get(k)
            if v is not None:
                cols[k].append(math.log1p(max(0.0, v)) if k in ("liquidity", "vol_mult", "buy_ratio", "age_min") else v)
    mu = [sum(v) / len(v) if v else 0.0 for v in (cols[k] for k in FEATS)]
    sd = [math.sqrt(sum((x - m) ** 2 for x in v) / len(v)) or 1.0 if v else 1.0 for v, m in zip((cols[k] for k in FEATS), mu)]
    model = {"feats": FEATS, "mu": mu, "sd": sd, "w": [0.0] * len(FEATS), "b": 0.0}
    X = [vector(f, model) for f, _, _ in rows]
    model["w"], model["b"] = fit_logistic(X, [r for _, r, _ in rows])
    traded = [(x, ret) for x, (_, _, ret) in zip(X, rows) if ret is not None]  # tracker coins carry no trade return
    if traded and len(traded) < len(rows):
        # tracker coins rug more often than the coins desks actually buy: keep what they teach about WHICH features
        # mean rug (the weights), but re-centre the odds on our own trades' rug rate (the intercept)
        ty = [r for (_, r, ret) in rows if ret is not None]
        rate = min(0.99, max(0.01, sum(ty) / len(ty)))
        for _ in range(30):
            pm = sum(_sig(model["b"] + sum(w * v for w, v in zip(model["w"], x))) for x, _ in traded) / len(traded)
            pm = min(0.99, max(0.01, pm))
            model["b"] += math.log(rate / (1 - rate)) - math.log(pm / (1 - pm))
    model["rw"], model["rb"] = fit_linear([x for x, _ in traded], [ret for _, ret in traded]) if traded else ([0.0] * len(FEATS), 0.0)
    return model


def predict_ret(model, f):
    x = vector(f, model)
    return model["rb"] + sum(w * v for w, v in zip(model["rw"], x))


def train(conn, now=None, force=False):
    """Walk-forward retrain. Returns the learn_models row dict (promoted or not), or None if skipped."""
    now = now or time.time()
    last = conn.execute("SELECT MAX(ts) FROM learn_models").fetchone()[0]
    if not force and last and now - last < RETRAIN_MIN * 60:
        return None
    from . import pipeline
    cutoff = now - pipeline.WINDOW_H * 3600 * pipeline.HOLDOUT / pipeline.SEGMENTS  # never learn the checks' holdout
    allr = [(json.loads(r[0]), r[1], r[2], r[3], r[4]) for r in conn.execute(
        "SELECT feats, rug, ret, src, ts FROM learn_samples WHERE ts < ? ORDER BY ts", (cutoff,))]
    rows = [(f, y, ret) for f, y, ret, _, _ in allr]
    trades = [i for i, r in enumerate(allr) if r[3] != "tracker"]
    if len(trades) < MIN_SAMPLES:
        return None
    # walk-forward: train on everything (trades + tracker coins) before the newest 20% of TRADES; judge only on those
    # trades, so the score stays comparable with older versions and is about the coins we actually buy
    k = trades[int(len(trades) * 0.8)]
    tr, va = rows[:k], [rows[i] for i in trades if i >= k]
    model = build(tr)
    y = [r for _, r, _ in va]
    p = [predict(model, f) for f, _, _ in va]
    ll, a = logloss(p, y), auc(p, y)
    rc = corr([predict_ret(model, f) for f, _, _ in va], [max(-1, min(1.5, r)) for _, _, r in va])
    cur = active_model()
    ttr = [r for _, r, ret in tr if ret is not None] or [r for _, r, _ in tr]
    rate = sum(ttr) / len(ttr)
    prev, judge = None, y
    if cur:
        # fair duel: the active model was refit on everything before ITS cutoff, so on trades it has already seen
        # it looks better than it is. Compare on trades newer than that (at least 100), else keep the incumbent.
        seen_until = (cur.get("ts") or 0) - (now - cutoff)
        fresh = [i for i in trades if i >= k and allr[i][4] >= seen_until]
        if len(fresh) >= 100:
            judge = [allr[i][1] for i in fresh]
            ll = logloss([predict(model, allr[i][0]) for i in fresh], judge)
            prev = logloss([predict(cur, allr[i][0]) for i in fresh], judge)
        else:
            prev = 0.0  # not enough unseen trades to judge fairly: the active model stays
    base = logloss([rate] * len(judge), judge)  # "always say the average rug rate"
    better = ll < base and (prev is None or ll < prev)
    final = build(rows) if better else None  # promoted: refit on everything before the cutoff
    vid = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM learn_models").fetchone()[0]
    if final:
        final.update({"version": vid, "ts": now, "logloss": ll, "auc": a})
        tmp = MODEL_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(final))
        os.replace(tmp, MODEL_FILE)
        _cache["checked"] = 0
    top = sorted(zip(FEATS, (final or model)["w"]), key=lambda t: -abs(t[1]))[:4]
    why = ("beat " + (f"v{cur.get('version')} ({prev:.4f})" if cur else f"the no-skill baseline ({base:.4f})")) if better else \
          ("did not beat " + (f"v{cur.get('version')} ({prev:.4f})" if cur and prev is not None and ll >= prev else f"the baseline ({base:.4f})"))
    conn.execute("INSERT INTO learn_models(ts, n_train, n_val, rug_rate, logloss, auc, prev_logloss, ret_corr, promoted, note, model) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (now, len(tr), len(va), sum(y) / len(y), ll, a, prev, rc, int(better), why, json.dumps(final or model)))
    feats_txt = ", ".join(f"{'higher' if w > 0 else 'lower'} {k}" for k, w in top)
    msg = (f"Model v{vid} {'promoted' if better else 'kept on the shelf'}: rug log-loss {ll:.4f} on the newest {len(va)} trades, "
           f"{why}; AUC {a:.2f}" if a is not None else f"Model v{vid}: log-loss {ll:.4f}, {why}")
    msg += f". Strongest rug signals: {feats_txt}"
    note(conn, msg)
    if better:
        db.log_event(conn, "research", "learn", msg)
    return {"version": vid, "promoted": better, "logloss": ll, "auc": a, "prev": prev, "baseline": base}


# ---------------- self-steering research (Thompson sampling) ----------------
GENERATORS = ["family", "finding", "mutation", "filter", "random"]


def arm_of(source):
    """pipeline_research.source -> (generator arm, family arm or None)."""
    s = source or ""
    if s.startswith("family:"):
        fam = s[7:].rsplit(" (", 1)[0]
        return "gen:family", "fam:" + fam
    return "gen:" + (s if s in GENERATORS else "other"), None


def reward(failed, graduated):
    n_fail = len([x for x in (failed or "").split(", ") if x])
    return min(1.0, (9 - min(9, n_fail)) / 9 + (0.5 if graduated else 0.0))


def update_bandit(conn, since, now=None, duds=()):
    """Fold this run's pipeline checks into the arms. Older evidence decays first. duds: sources of ideas that
    barely traded in the backtest (never reached the checks): reward 0."""
    now = now or time.time()
    rows = [(r["source"], reward(r["failed"], r["graduated"])) for r in conn.execute(
        "SELECT source, failed, graduated FROM pipeline_research WHERE ts >= ?", (since,))]
    rows += [(d, 0.0) for d in duds]
    if not rows:
        return 0
    conn.execute("UPDATE learn_arms SET a = 1 + (a - 1) * ?, b = 1 + (b - 1) * ?", (DECAY, DECAY))
    for source, rw in rows:
        for arm in arm_of(source):
            if not arm:
                continue
            conn.execute("INSERT INTO learn_arms(arm, kind, a, b, n, last_reward, ts) VALUES (?,?,?,?,1,?,?) "
                         "ON CONFLICT(arm) DO UPDATE SET a = a + ?, b = b + ?, n = n + 1, last_reward = ?, ts = ?",
                         (arm, arm.split(":")[0], 1 + rw, 1 + (1 - rw), rw, now, rw, 1 - rw, rw, now))
    return len(rows)


def pick(conn_or_arms, options, prefix, rng=None):
    """Thompson draw among options (names without prefix). Unknown arms start at Beta(1, 1)."""
    rng = rng or random
    if not options:
        return None
    if rng.random() < EXPLORE:
        return rng.choice(options)
    arms = conn_or_arms if isinstance(conn_or_arms, dict) else load_arms(conn_or_arms)
    best, bv = None, -1
    for o in options:
        a, b = arms.get(prefix + o, (1.0, 1.0))
        v = rng.betavariate(max(0.05, a), max(0.05, b))
        if v > bv:
            best, bv = o, v
    return best


def load_arms(conn):
    try:
        return {r[0]: (r[1], r[2]) for r in conn.execute("SELECT arm, a, b FROM learn_arms")}
    except Exception:
        return {}


def allocation(conn, draws=2000, seed=1):
    """Share of research picks each arm would get now (simulated draws, exploration included)."""
    arms = load_arms(conn)
    rng = random.Random(seed)
    out = {}
    for prefix, opts in (("gen:", GENERATORS), ("fam:", families())):
        cnt = {o: 0 for o in opts}
        for _ in range(draws):
            cnt[pick(arms, opts, prefix, rng)] += 1
        out[prefix[:-1]] = {o: round(c / draws, 3) for o, c in cnt.items()}
    return out


def families():
    from .research import MEME_FAMILIES
    return [n for n, _ in MEME_FAMILIES]


# ---------------- the hook ----------------
def after_run(conn, run_started, now=None, duds=()):
    """Called by research after each memecoin run. Each step is independent: one failing never stops the others."""
    now = now or time.time()
    ensure(conn)
    out = {}
    try:
        out["bandit"] = update_bandit(conn, run_started - 1, now, duds)
        conn.commit()
    except Exception:
        log.exception("bandit update failed")
        conn.rollback()
    try:
        hc = json.loads((conn.execute("SELECT value FROM kv WHERE key='pipeline_haircut'").fetchone() or ["{}"])[0])
        if hc:
            last = conn.execute("SELECT gap, hidden_rug, n FROM learn_calib ORDER BY ts DESC LIMIT 1").fetchone()
            conn.execute("INSERT INTO learn_calib VALUES (?,?,?,?)", (now, hc.get("gap"), hc.get("hidden_rug"), hc.get("n")))
            if last and (abs((hc.get("gap") or 0) - (last[0] or 0)) > 0.002 or abs((hc.get("hidden_rug") or 0) - (last[1] or 0)) > 0.002):
                note(conn, f"Recalibrated real-price charges from {hc.get('n')} dryrun pairs: gap {100 * last[0]:.1f}% -> "
                           f"{100 * hc['gap']:.1f}%, hidden rugs {100 * last[1]:.1f}% -> {100 * hc['hidden_rug']:.1f}%")
        conn.commit()
    except Exception:
        log.exception("calibration record failed")
        conn.rollback()
    try:
        out["samples_added"] = collect(conn)
        conn.commit()
        out["model"] = train(conn, now)
        conn.commit()
    except Exception:
        log.exception("model training failed")
        conn.rollback()
    try:
        al = allocation(conn)
        g = sorted(al["gen"].items(), key=lambda t: -t[1])[:2]
        f = sorted(al["fam"].items(), key=lambda t: -t[1])[:2]
        if out.get("bandit"):
            note(conn, f"Research budget now leans to {g[0][0]} ideas ({100 * g[0][1]:.0f}%) and the family "
                       f"'{f[0][0]}' ({100 * f[0][1]:.0f}%), from {out['bandit']} ideas scored this run ({len(duds)} barely traded)")
        conn.commit()
    except Exception:
        log.exception("allocation note failed")
        conn.rollback()
    return out
