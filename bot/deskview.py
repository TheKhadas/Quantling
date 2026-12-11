"""Everything about one desk on one page (dashboard Strategy tab): its rule, where it came from, its settings and
learned exits, live results, readiness, every trade, the buys it didn't make, and what it holds now. Read only."""
import json
import time

from . import config, exits, leaderboard, learning
from .consistency import desk as consistency_desk
from .strategies import DEFAULTS

EXIT_KEYS = ("take_profit", "stop_loss", "trailing_stop", "trail_activate", "max_hold_min")


def _kv(conn, key):
    try:
        r = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else {}
    except Exception:
        return {}


def _bucket(rule):
    reason = (rule or "").lower()
    for k in ("liquidity pulled", "liquidity draining", "take profit", "stop loss", "trailing", "max hold", "rotated",
              "short loss cap", "partial"):
        if reason.startswith(k):
            return k
    return reason.split(" (")[0].split(":")[0][:40] or "other"


def detail(conn, name, now=None):
    now = now or time.time()
    out = {"name": name, "unit": config.UNIT, "paper_only": True}
    hyp = None
    if name.startswith("lab-") and name[4:].isdigit():
        r = conn.execute("SELECT * FROM hypotheses WHERE id=?", (int(name[4:]),)).fetchone()
        hyp = dict(r) if r else None
    if hyp:
        from .research import describe
        rules = json.loads(hyp["rules"] or "[]")
        params = json.loads(hyp["params"] or "{}")
        out["rule_text"] = describe(hyp["base"], rules, params)
        out["rules"] = rules
        out["origin"] = {k: hyp.get(k) for k in ("source", "base", "status", "found_ts", "live_ts", "ended_ts", "robust", "unseen",
                                                 "trades_in", "trades_out", "pos_slices", "n_in", "base_unseen", "fwd_trades",
                                                 "fwd_pnl", "fwd_score", "note")}
    elif name in DEFAULTS:
        from .backtest import current_versions
        params = dict(current_versions(conn).get(name, (None, DEFAULTS[name]))[1])  # optimizer's promoted settings
        out["rule_text"] = f"built-in {name.replace('_', ' ')} desk (settings tuned by the optimizer)"
        out["rules"] = []
        out["origin"] = {"source": "built-in", "status": "default"}
    else:
        params, out["rule_text"], out["rules"], out["origin"] = {}, name, [], {"source": "unknown"}
    learned = exits.load(conn).get(name)
    out["exits"] = {"own": {k: params.get(k) for k in EXIT_KEYS if params.get(k) is not None},
                    "in_use": {k: v for k, v in exits.apply(params, learned).items() if k in EXIT_KEYS},
                    "learned": learned}
    out["params"] = {k: v for k, v in params.items() if k != "rules"}

    pf = (_kv(conn, "portfolio").get("desks") or {}).get(name) or {}
    weights = {}
    try:
        weights = learning.desk_weights(conn).get(name) or {}
    except Exception:
        pass
    prio = leaderboard.load_promising(conn)
    out["standing"] = {"tier": pf.get("tier"), "tier_why": pf.get("why"), "size_mult": pf.get("mult"),
                       "weight": weights.get("weight"), "position_size": config.POSITION_SOL,
                       "benched": name in _kv(conn, "bench"), "graduated": name in learning.graduated(conn),
                       "promising": prio.get(name), "reserve": config.PRIORITY_RESERVE if config.PRIORITY else 0}

    tr = leaderboard._trades(conn, name)
    liqs = [leaderboard._liq(conn, t) for t in tr]
    cons = consistency_desk(conn, name)
    out["stats"] = leaderboard.stats(tr)
    out["consistency"] = cons
    out["readiness"] = leaderboard.readiness(tr, liqs, cons, pf.get("tier"), (hyp or {}).get("status"), now)
    out["ev_calib"] = leaderboard.ev_calibration(tr)

    rows, eq, eq_real = [], 0.0, 0.0
    curve, reasons = [], {}
    for t, liq in zip(tr, liqs):
        real = leaderboard.real_pnl(t, liq)
        eq += t["pnl_sol"]
        eq_real += real
        curve.append([t["exit_ts"], round(eq, 4), round(eq_real, 4)])
        k = _bucket(t["exit_reason"])
        b = reasons.setdefault(k, {"reason": k, "n": 0, "pnl": 0.0, "wins": 0})
        b["n"] += 1
        b["pnl"] += t["pnl_sol"]
        b["wins"] += t["pnl_sol"] > 0
        tok = conn.execute("SELECT symbol, dex, pair_created_at FROM tokens WHERE mint=?", (t["mint"],)).fetchone()
        rc = None
        try:
            rc = conn.execute("SELECT hits, action FROM rug_checks WHERE mint=? AND ts<=? ORDER BY ts DESC LIMIT 1",
                              (t["mint"], t["entry_ts"] + 5)).fetchone()
        except Exception:
            pass
        rows.append({"id": t["id"], "mint": t["mint"], "symbol": tok["symbol"] if tok else t["mint"][:6],
                     "dex": tok["dex"] if tok else None, "entry_ts": t["entry_ts"], "exit_ts": t["exit_ts"],
                     "hold_min": round((t["exit_ts"] - t["entry_ts"]) / 60, 1), "size": t["size_sol"],
                     "ret": round(t["pnl_sol"] / t["size_sol"], 4), "pnl": round(t["pnl_sol"], 4), "real_pnl": round(real, 4),
                     "liq": liq, "pool_age_min": round((t["entry_ts"] - tok["pair_created_at"]) / 60, 1)
                     if tok and tok["pair_created_at"] else None, "ev": t["ev"], "exit_reason": t["exit_reason"],
                     "rug": leaderboard.is_rug(t), "rug_hits": json.loads(rc["hits"]) if rc and rc["hits"] else [],
                     "side": t["side"]})
    out["trades"] = rows[::-1]
    out["equity"] = curve
    out["exit_reasons"] = sorted(({**b, "pnl": round(b["pnl"], 4)} for b in reasons.values()), key=lambda b: -b["n"])
    edges = [-1.0, -0.6, -0.3, -0.15, -0.05, 0, 0.05, 0.15, 0.3, 0.6, 1.0, 1e9]
    hist = [0] * (len(edges) - 1)
    for t in rows:
        for i in range(len(edges) - 1):
            if edges[i] <= t["ret"] < edges[i + 1] or (i == 0 and t["ret"] < edges[0]):
                hist[i] += 1
                break
    out["distribution"] = [{"lo": edges[i], "hi": edges[i + 1], "n": hist[i]} for i in range(len(hist))]

    try:
        sh = conn.execute("SELECT blocked_by, COUNT(*) n, SUM(status='closed') closed, AVG(CASE WHEN status='closed' THEN ret END) avg, "
                          "SUM(CASE WHEN status='closed' THEN ret * size END) pnl, SUM(CASE WHEN status='closed' AND ret > 0 THEN 1 END) wins, "
                          "SUM(CASE WHEN status='closed' AND (exit_reason LIKE 'liquidity pulled%' OR ret <= -0.6) THEN 1 END) rugs "
                          "FROM shadow_trades WHERE strategy=? GROUP BY blocked_by ORDER BY n DESC", (name,)).fetchall()
        out["blocked"] = [{k: (round(r[k], 4) if isinstance(r[k], float) else r[k]) for k in r.keys()} for r in sh]
    except Exception:
        out["blocked"] = []

    op = []
    for t in conn.execute("SELECT * FROM trades WHERE strategy=? AND status='open' ORDER BY entry_ts", (name,)):
        last = t["last_price"] or t["entry_price"]
        g = (last / t["entry_price"] - 1) * (-1 if (t["side"] if "side" in t.keys() else "long") == "short" else 1)
        op.append({"symbol": t["symbol"], "mint": t["mint"], "entry_ts": t["entry_ts"], "size": t["size_sol"],
                   "entry_price": t["entry_price"], "last_price": last, "ret": round(g, 4), "upnl": round(g * t["size_sol"], 4),
                   "age_min": round((now - t["entry_ts"]) / 60, 1)})
    out["open"] = op
    return out


def desks(conn):
    """Names to pick from: every desk that traded or holds a lab slot."""
    names = {r[0] for r in conn.execute("SELECT DISTINCT strategy FROM trades")}
    try:
        names |= {f"lab-{r[0]}" for r in conn.execute("SELECT id FROM hypotheses WHERE status IN ('live','graduated')")}
    except Exception:
        pass
    return sorted(names, key=lambda n: (not n.startswith("lab"), int(n[4:]) if n[4:].isdigit() else 0, n))
