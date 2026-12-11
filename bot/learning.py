"""Learning-loop helpers shared by the optimizer, the trader and the dashboard.

- desk_weights: shifts position size toward desks that are making money live
- market regime (crypto): is BTC trending or moving sideways right now / at a past moment
- live scorecard: how each promoted setting actually did in paper trading, and auto-rollback
- tuner memory: the best candidates from earlier runs, carried into the next run
"""
import bisect
import json
import math
import statistics
import time

from . import config, db
from .strategies import DEFAULTS


# ---------------- capital allocation ----------------
def desk_weights(conn):
    """{strategy: {weight, n, mean_ret}}. Weight 1.0 = normal size. Recent live results, shrunk toward 0
    so a couple of lucky or unlucky trades can't swing it much. Weights average to at most 1: a winning desk takes size from losers, and if every desk is losing, all shrink."""
    out = {}
    for name in list(DEFAULTS) + sorted(graduated(conn)):  # core desks + lab desks that graduated to full desks
        try:  # real trades and shadow trades (blocked buys followed invisibly): the desk's signal quality either way
            rows = conn.execute(
                "SELECT ret, exit_ts FROM (SELECT pnl_sol / size_sol AS ret, exit_ts FROM trades WHERE strategy=? AND status='closed' "
                "AND size_sol > 0 AND pnl_sol IS NOT NULL UNION ALL SELECT ret, exit_ts FROM shadow_trades WHERE strategy=? "
                "AND status='closed' AND ret IS NOT NULL) ORDER BY exit_ts DESC LIMIT ?",
                (name, name, int(config.ALLOC_LOOKBACK)),
            ).fetchall()
        except Exception:
            rows = conn.execute(
                "SELECT pnl_sol / size_sol AS ret, exit_ts FROM trades WHERE strategy=? AND status='closed' AND size_sol > 0 "
                "AND pnl_sol IS NOT NULL ORDER BY exit_ts DESC LIMIT ?", (name, int(config.ALLOC_LOOKBACK)),
            ).fetchall()
        rets = [r["ret"] for r in rows]
        n = len(rets)
        shrunk = sum(rets) / (n + config.ALLOC_PRIOR)
        from .consistency import MIN_TRADES, desk as cons_desk
        cons = cons_desk(conn, name)  # same live-trade measure the Brain tab shows
        steady = 0.7 + 0.6 * cons["score"] / 100 if cons["n"] >= MIN_TRADES else 1.0  # x0.7 erratic .. x1.3 steady
        out[name] = {"n": n, "mean_ret": (sum(rets) / n) if n else 0.0, "raw": (1 + shrunk / config.RET_SCALE) * steady,
                     "consistency": cons["score"], "steady": round(steady, 2)}
    mean_raw = sum(max(config.ALLOC_MIN, min(config.ALLOC_MAX, v["raw"])) for v in out.values()) / len(out)
    for v in out.values():
        w = max(config.ALLOC_MIN, min(config.ALLOC_MAX, v.pop("raw"))) / max(1.0, mean_raw)  # never scale losers up; if all desks lose, total size shrinks
        v["weight"] = round(max(config.ALLOC_MIN, min(config.ALLOC_MAX, w)), 2)
    return out


# ---------------- market regime (crypto) ----------------
class Regime:
    """Labels moments as 'trend' or 'range' from BTC's efficiency ratio over the last N minutes:
    |net move| / sum(|every move|). Near 1 = moving in one direction, near 0 = chopping sideways."""

    def __init__(self, conn, since=0):
        rows = conn.execute("SELECT ts, price_usd FROM snapshots WHERE mint=? AND ts >= ? ORDER BY ts",
                            (config.REGIME_SYMBOL, since - config.REGIME_LOOKBACK_MIN * 60)).fetchall()
        self.ts = [r["ts"] for r in rows]
        self.px = [r["price_usd"] for r in rows]
        self._cache = {}

    def efficiency(self, ts):
        i = bisect.bisect_right(self.ts, ts) - 1
        if i < 5:
            return None
        j = bisect.bisect_left(self.ts, self.ts[i] - config.REGIME_LOOKBACK_MIN * 60)
        seg = self.px[j:i + 1]
        if len(seg) < 10:
            return None
        path = sum(abs(b - a) for a, b in zip(seg, seg[1:]))
        return abs(seg[-1] - seg[0]) / path if path else 0.0

    def at(self, ts):
        key = int(ts // 60)
        if key not in self._cache:
            er = self.efficiency(ts)
            self._cache[key] = None if er is None else ("trend" if er >= config.REGIME_ER else "range")
        return self._cache[key]


class Mood:
    """Memecoin market mood: 'hot' when pump.fun graduations over the last MOOD_WINDOW_H run at or above their usual
    pace (median of the previous MOOD_BASE_H), else 'cold'. Built from the graduation list the history backfill
    keeps (data/history.db), so past moments can be labelled too and tuned on. None where that list has gaps."""

    def __init__(self, since=None):
        from . import backfill
        self.ts = []
        if backfill.DB.exists():
            c = backfill.connect()
            lo = (since or time.time()) - (config.MOOD_BASE_H + config.MOOD_WINDOW_H) * 3600
            self.ts = [r[0] for r in c.execute("SELECT ts FROM sigs WHERE ts>=? ORDER BY ts", (lo,))]
            c.close()
        self.first = self.ts[0] if self.ts else None
        self._cache = {}

    def count(self, a, b):
        return bisect.bisect_right(self.ts, b) - bisect.bisect_right(self.ts, a)

    def detail(self, ts):
        w, base = config.MOOD_WINDOW_H * 3600, config.MOOD_BASE_H * 3600
        if not self.ts or self.first > ts - base - w + 1800:  # list must reach back that far
            return None
        now = self.count(ts - w, ts)
        past = [self.count(ts - w - k * w, ts - k * w) for k in range(1, int(base // w) + 1)]
        med = statistics.median(past)
        if med <= 0:
            return None
        return {"mood": "hot" if now >= med else "cold", "now": now, "usual": med, "ratio": round(now / med, 2),
                "window_h": config.MOOD_WINDOW_H, "base_h": config.MOOD_BASE_H}

    def at(self, ts):
        key = int(ts // 600)  # one label per 10 minutes
        if key not in self._cache:
            d = self.detail(key * 600)
            self._cache[key] = d["mood"] if d else None
        return self._cache[key]


def current_regime(conn):
    if not config.CRYPTO:
        try:
            return Mood().at(time.time())
        except Exception:
            return None
    r = Regime(conn, time.time() - config.REGIME_LOOKBACK_MIN * 60)
    er = r.efficiency(time.time())
    return None if er is None else ("trend" if er >= config.REGIME_ER else "range")


def regime_detail(conn):
    if not config.CRYPTO:
        try:
            return Mood().detail(time.time())
        except Exception:
            return None
    if not config.CRYPTO:
        return None
    r = Regime(conn, time.time() - config.REGIME_LOOKBACK_MIN * 60)
    er = r.efficiency(time.time())
    return {"regime": None if er is None else ("trend" if er >= config.REGIME_ER else "range"),
            "efficiency": None if er is None else round(er, 3), "threshold": config.REGIME_ER,
            "lookback_min": config.REGIME_LOOKBACK_MIN, "symbol": config.REGIME_SYMBOL}


# ---------------- live scorecard + rollback ----------------
def live_stats(conn, params_id):
    rows = conn.execute("SELECT pnl_sol, size_sol FROM trades WHERE params_id=? AND status='closed'",
                        (params_id,)).fetchall()
    rets = [r["pnl_sol"] / r["size_sol"] for r in rows if r["size_sol"]]
    opens = conn.execute("SELECT COUNT(*) FROM trades WHERE params_id=? AND status='open'", (params_id,)).fetchone()[0]
    n = len(rets)
    return {"n": n, "open": opens, "pnl": round(sum(r["pnl_sol"] for r in rows), 6),
            "mean_ret": (sum(rets) / n) if n else None, "win_rate": (sum(x > 0 for x in rets) / n) if n else None}


def promotions(conn, strategy, regime):
    """Promoted versions for a strategy/regime, newest first (id, ts, params, kind)."""
    return conn.execute(
        "SELECT id, ts, params, COALESCE(kind, 'promote') AS kind FROM params_history "
        "WHERE strategy=? AND promoted=1 AND regime IS ? ORDER BY ts DESC", (strategy, regime),
    ).fetchall()


def check_rollbacks(conn, regimes):
    """If the latest promoted settings lose money live and do worse than the version before them,
    put the previous version back. Returns a list of messages."""
    msgs = []
    for name in DEFAULTS:
        for regime in regimes:
            vers = promotions(conn, name, regime)
            if not vers or vers[0]["kind"] not in ("promote",):
                continue
            new = vers[0]
            st = live_stats(conn, new["id"])
            if st["n"] < config.ROLLBACK_MIN_TRADES:
                continue
            prev = vers[1] if len(vers) > 1 else None
            prev_params = json.loads(prev["params"]) if prev else DEFAULTS[name]
            prev_st = live_stats(conn, prev["id"]) if prev else {"n": 0, "mean_ret": None}
            bar = min(0.0, prev_st["mean_ret"]) if prev_st["n"] >= 3 and prev_st["mean_ret"] is not None else 0.0
            from .consistency import version
            cv = version(conn, new["id"])
            steady_loss = cv["n"] >= 8 and cv["pf"] is not None and cv["pf"] < 0.5
            if st["mean_ret"] < bar or steady_loss:
                detail = {"rolled_back": new["id"], "live": st, "previous_live": prev_st}
                conn.execute(
                    "INSERT INTO params_history(ts, strategy, params, train_score, test_score, promoted, regime, kind, detail) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (time.time(), name, json.dumps(prev_params), None, None, 1, regime, "rollback", json.dumps(detail)))
                forget(conn, name, regime, json.loads(new["params"]))
                tag = f" [{regime}]" if regime else ""
                msg = (f"{name}{tag}: rolled back. Promoted settings lost live "
                       f"({st['n']} trades, avg {100 * st['mean_ret']:+.2f}%/trade"
                       + (f", profit factor {cv['pf']:.2f}" if cv["pf"] is not None else "") + ")")
                db.log_event(conn, "optimizer", "rollback", msg)
                msgs.append(msg)
    conn.commit()
    return msgs


# ---------------- tuner memory ----------------
def recall(conn, strategy, regime, k=None):
    rows = conn.execute("SELECT params FROM tuner_memory WHERE strategy=? AND regime IS ? ORDER BY score DESC LIMIT ?",
                        (strategy, regime, int(k or config.OPT_MEMORY))).fetchall()
    return [json.loads(r["params"]) for r in rows]


def remember(conn, strategy, regime, scored):
    """scored: list of (score, params). Keeps the best OPT_MEMORY."""
    conn.execute("DELETE FROM tuner_memory WHERE strategy=? AND regime IS ?", (strategy, regime))
    seen = set()
    for sc, p in sorted(scored, key=lambda x: -x[0]):
        key = json.dumps(p, sort_keys=True)
        if key in seen or not math.isfinite(sc):
            continue
        seen.add(key)
        conn.execute("INSERT INTO tuner_memory(strategy, regime, params, score, ts) VALUES (?,?,?,?,?)",
                     (strategy, regime, key, sc, time.time()))
        if len(seen) >= config.OPT_MEMORY:
            break


def forget(conn, strategy, regime, params):
    conn.execute("DELETE FROM tuner_memory WHERE strategy=? AND regime IS ? AND params=?",
                 (strategy, regime, json.dumps(params, sort_keys=True)))


# ---------------- research brain lab desks ----------------
def lab_desks(conn):
    """{desk name: (None, params)} for research ideas that earned a live paper desk."""
    try:
        rows = conn.execute("SELECT id, params FROM hypotheses WHERE status IN ('live', 'graduated')").fetchall()
    except Exception:
        return {}
    return {f"lab-{r['id']}": (None, json.loads(r["params"])) for r in rows}


def graduated(conn):
    """Lab desks that proved themselves (steady profit over GRAD_TRADES trades) and now trade as full desks:
    normal, performance-weighted size, benching like any core desk, and no lab slot taken."""
    try:
        return {f"lab-{r[0]}" for r in conn.execute("SELECT id FROM hypotheses WHERE status='graduated'")}
    except Exception:
        return set()
