"""Strategy leaderboard and live-readiness score (an indicator only: it switches nothing on, and the bot stays
paper-only whatever it says).

Leaderboard: every desk that ever traded (defaults, lab desks, graduated, retired), with its results over a period
(24h / 7d / all): trades, win rate, P/L, average return, profit factor, max drawdown, plus consistency, portfolio
tier, EV calibration, long/short and age.

Live readiness (0-100): how far the paper record would carry over to real money. Seven parts:
  sample        20  trades (200 = full), days active (14), separate days it traded (7)
  holds up      15  both halves of its record in profit (10) and the last 7 days too (5), after real-world costs
  steady        15  consistency score (10), worst drawdown in bets lost (5: 2 or less full, 10+ none)
  no lucky hit  15  still in profit with its best trade removed (7) and its best 3 (8), after real-world costs
  real costs    20  what is left of the edge once fills are re-priced the way a real trade would go (below)
  rug exposure  10  share of trades that ended in a pull or lost 60%+ (25%+ = none)
  capacity       5  how much size its pools could take before price impact eats the edge (4x today's size = full)
Real-world costs (memecoins): the paper fill charges price impact once at the linear rate; a real constant-product
pool charges about twice that on each side, there are priority fees and Jito tips (REAL_FEE_SOL per round trip) and
sandwich bots take MEV_PCT on buys. A trade that ended in a pull is valued at nothing (the pool was empty).
Crypto: REAL_SPREAD per side on top of the taker fee.
Caps: under MIN_TRADES trades or MIN_DAYS days of live trading it can't go past "Watch"; if it loses money after
real-world costs, or the portfolio manager sidelined / research retired it, it is "Not ready".
Labels: under 40 Not ready, 40-69 Watch, 70+ Candidate.
"""
import json
import math
import statistics
import time

from . import config
from .consistency import desk as consistency_desk

REAL_FEE_SOL = config._f("REAL_FEE_SOL", 0.002)  # priority fee + Jito tip, buy and sell together
MEV_PCT = config._f("MEV_PCT", 0.005)            # lost to sandwich bots on a memecoin buy
REAL_SPREAD = config._f("REAL_SPREAD", 0.0003)   # crypto: spread / slippage per side beyond the taker fee
MIN_TRADES = int(config._f("READY_MIN_TRADES", 100))
MIN_DAYS = config._f("READY_MIN_DAYS", 3.0)
PERIODS = {"24h": 86400, "7d": 7 * 86400, "all": None}


def label(score):
    return "Candidate" if score >= 70 else "Watch" if score >= 40 else "Not ready"


def _trades(conn, name):
    cols = [r[1] for r in conn.execute("PRAGMA table_info(trades)")]
    side = "side" if "side" in cols else "'long' AS side"
    rows = conn.execute(f"SELECT id, mint, entry_ts, exit_ts, entry_price, size_sol, pnl_sol, exit_reason, ev, params, {side} "
                        "FROM trades WHERE strategy=? AND status='closed' AND size_sol>0 AND pnl_sol IS NOT NULL "
                        "ORDER BY exit_ts", (name,)).fetchall()
    return [dict(r) for r in rows]


def _liq(conn, t):
    if config.CRYPTO:
        return None
    r = conn.execute("SELECT liquidity_usd FROM snapshots WHERE mint=? AND ts<=? AND liquidity_usd>0 ORDER BY ts DESC LIMIT 1",
                     (t["mint"], t["entry_ts"])).fetchone()
    return r[0] if r else None


def is_rug(t):
    return (t["exit_reason"] or "").startswith("liquidity pulled") or t["pnl_sol"] <= -0.6 * t["size_sol"]


def real_pnl(t, liq, sol_usd=None):
    """The trade re-priced the way a real one would likely have gone."""
    size = t["size_sol"]
    if config.CRYPTO:
        return t["pnl_sol"] - 2 * REAL_SPREAD * size
    if (t["exit_reason"] or "").startswith("liquidity pulled"):
        return -size - REAL_FEE_SOL  # nothing to sell into
    sol_usd = sol_usd or config.UNIT_USD
    impact = min(0.5, size * sol_usd / liq) if liq else 0.01  # what paper charged per side; real ≈ twice: once more
    return t["pnl_sol"] - 2 * impact * size - MEV_PCT * size - REAL_FEE_SOL


def drawdown(pnls):
    eq = peak = dd = 0.0
    for p in pnls:
        eq += p
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return dd


def ev_calibration(trades):
    """Correlation of the EV estimate at entry with what the trade really returned (None under 8 trades)."""
    xs = [(t["ev"], t["pnl_sol"] / t["size_sol"]) for t in trades if t["ev"] is not None]
    if len(xs) < 8:
        return None
    a, b = zip(*xs)
    try:
        return round(statistics.correlation(a, b), 2)
    except (statistics.StatisticsError, ValueError):
        return None


def stats(trades):
    n = len(trades)
    pnl = [t["pnl_sol"] for t in trades]
    gains, losses = sum(x for x in pnl if x > 0), -sum(x for x in pnl if x < 0)
    bet = sum(t["size_sol"] for t in trades)
    return {"n": n, "pnl": round(sum(pnl), 4), "win": round(sum(x > 0 for x in pnl) / n, 3) if n else None,
            "avg_ret": round(sum(pnl) / bet, 4) if bet else None,
            "pf": round(gains / losses, 2) if losses > 0 else (99.0 if gains > 0 else None),
            "max_dd": round(drawdown(pnl), 4)}


def readiness(trades, liqs, cons, tier=None, status=None, now=None, size_now=None):
    """-> {score, label, parts: {name: (points, max, why)}, holding_back}"""
    now = now or time.time()
    n = len(trades)
    parts = {}
    if not n:
        return {"score": 0, "label": "Not ready", "parts": {}, "holding_back": "no closed trades yet", "real_pnl": None}
    real = [real_pnl(t, l) for t, l in zip(trades, liqs)]
    paper_tot, real_tot = sum(t["pnl_sol"] for t in trades), sum(real)
    bet = sum(t["size_sol"] for t in trades)
    days = (now - trades[0]["entry_ts"]) / 86400
    sessions = len({int(t["entry_ts"] // 86400) for t in trades})
    parts["sample"] = (round(10 * min(1, n / 200) + 5 * min(1, days / 14) + 5 * min(1, sessions / 7), 1), 20,
                       f"{n} trades over {days:.1f} days, on {sessions} separate days")
    half = n // 2
    first, second = sum(real[:half]), sum(real[half:])
    recent = sum(r for t, r in zip(trades, real) if t["exit_ts"] >= now - 7 * 86400)
    pts = (10 if n >= 4 and first > 0 and second > 0 else 5 if n >= 4 and (first > 0 or second > 0) else 0) + (5 if recent > 0 else 0)
    parts["holds up"] = (pts, 15, f"after real costs: first half {first:+.3f}, second half {second:+.3f}, last 7 days {recent:+.3f}")
    avg_size = bet / n
    dd_bets = drawdown(real) / avg_size if avg_size else 0
    parts["steady"] = (round(10 * (cons.get("score") or 0) / 100 + 5 * max(0.0, min(1.0, (10 - dd_bets) / 8)), 1), 15,
                       f"consistency {cons.get('score') or 0}/100, worst drawdown {dd_bets:.1f} bets")
    top = sorted(real, reverse=True)
    no1, no3 = real_tot - sum(top[:1]), real_tot - sum(top[:3])
    parts["no lucky hit"] = ((7 if no1 > 0 else 0) + (8 if no3 > 0 else 0), 15,
                             f"after real costs, without its best trade {no1:+.3f}, without its best 3 {no3:+.3f}")
    if paper_tot <= 0:
        rc, why = 0.0, f"loses on paper already ({paper_tot:+.3f})"
    elif real_tot <= 0:
        rc, why = 0.0, f"paper {paper_tot:+.3f} turns into {real_tot:+.3f} with real-world fills"
    else:
        keep = real_tot / paper_tot
        rc, why = 8 + 12 * min(1.0, keep), f"keeps {100 * keep:.0f}% of its edge with real-world fills ({paper_tot:+.3f} -> {real_tot:+.3f})"
    parts["real costs"] = (round(rc, 1), 20, why)
    rugs = sum(is_rug(t) for t in trades) / n
    parts["rug exposure"] = (round(10 * max(0.0, 1 - rugs / 0.25), 1), 10, f"{100 * rugs:.0f}% of trades pulled or lost 60%+")
    edge = real_tot / bet if bet else 0
    known = sorted(l for l in liqs if l)
    if config.CRYPTO:
        parts["capacity"] = (5, 5, "deep exchange order books")
        cap = None
    elif edge <= 0 or not known:
        parts["capacity"] = (0, 5, "no edge left to scale" if edge <= 0 else "no pool readings")
        cap = 0.0
    else:
        med = known[len(known) // 2]
        cap = edge * med / 4 / config.UNIT_USD  # round trip ≈ 4 x size/liquidity: size where impact eats half the edge
        ref = size_now or avg_size
        parts["capacity"] = (round(5 * min(1.0, cap / (4 * ref)), 1), 5,
                             f"typical pool ${med:,.0f}: about {cap:.2f} {config.UNIT} a trade before impact eats half the edge")
    score = round(sum(p[0] for p in parts.values()))
    caps = []
    if real_tot <= 0 or status == "retired" or tier == "sidelined":
        score = min(score, 39)
        caps.append(f"loses money after real-world costs ({real_tot:+.3f})" if real_tot <= 0
                    else ("retired by research" if status == "retired" else "sidelined by the portfolio manager"))
    if n < MIN_TRADES or days < MIN_DAYS:
        score = min(score, 69)
        caps.append(f"too little record: {n} trades over {days:.1f} days (a candidate needs {MIN_TRADES}+ and {MIN_DAYS:g}+ days)")
    lost = sorted(((mx - pts, k, why) for k, (pts, mx, why) in parts.items()), reverse=True)
    gap = f"{lost[0][1]}: {lost[0][2]}" if lost and lost[0][0] > 0 else None
    holding = caps[0] if caps else (gap or "nothing big")
    return {"score": score, "label": label(score), "parts": {k: {"pts": p, "max": m, "why": w} for k, (p, m, w) in parts.items()},
            "caps": caps, "holding_back": holding, "biggest_gap": gap, "real_pnl": round(real_tot, 4), "paper_pnl": round(paper_tot, 4),
            "capacity": None if cap is None else round(cap, 3)}


def build(conn, period="all", now=None):
    """One row per desk, best first (by P/L in the period)."""
    now = now or time.time()
    since = now - PERIODS[period] if PERIODS.get(period) else 0
    names = [r[0] for r in conn.execute("SELECT DISTINCT strategy FROM trades")]
    hyp = {}
    try:
        for h in conn.execute("SELECT id, status, live_ts, params FROM hypotheses WHERE status IN ('live','graduated','retired')"):
            hyp[f"lab-{h['id']}"] = dict(h)
    except Exception:
        pass
    names += [n for n, h in hyp.items() if h["status"] in ("live", "graduated") and n not in names]
    pf = {}
    try:
        r = conn.execute("SELECT value FROM kv WHERE key='portfolio'").fetchone()
        pf = (json.loads(r[0]) if r else {}).get("desks", {})
    except Exception:
        pass
    bench = {}
    try:
        r = conn.execute("SELECT value FROM kv WHERE key='bench'").fetchone()
        bench = json.loads(r[0]) if r else {}
    except Exception:
        pass
    out = []
    for name in names:
        tr = _trades(conn, name)
        liqs = [_liq(conn, t) for t in tr]
        h = hyp.get(name)
        status = h["status"] if h else ("default" if not name.startswith("lab") else "retired")
        tier = (pf.get(name) or {}).get("tier")
        cons = consistency_desk(conn, name)
        per = [t for t in tr if t["exit_ts"] >= since]
        side = "short" if any(t["side"] == "short" for t in tr[-5:]) else "long"
        if not tr and h:
            try:
                side = "short" if json.loads(h["params"] or "{}").get("side") == "short" else "long"
            except ValueError:
                pass
        row = {"name": name, "kind": status, "tier": tier, "benched": name in bench, "side": side,
               "since": tr[0]["entry_ts"] if tr else (h or {}).get("live_ts"), "consistency": cons.get("score"),
               "verdict": cons.get("verdict"), "ev_calib": ev_calibration(tr), **stats(per),
               "ready": readiness(tr, liqs, cons, tier, status, now)}
        out.append(row)
    out.sort(key=lambda r: (-(r["pnl"] or 0), r["name"]))
    return out


def promising(conn, now=None):
    """{desk: why} for desks worth more attention: rated Watch or Candidate, still in profit after real-world costs,
    with at least PRIORITY_MIN_TRADES closed trades. Saved in kv 'promising' for the dashboard and research."""
    out = {}
    for r in build(conn, "all", now):
        R = r["ready"]
        if r["n"] >= config.PRIORITY_MIN_TRADES and R["label"] != "Not ready" and (R["real_pnl"] or 0) > 0:
            out[r["name"]] = {"score": R["score"], "label": R["label"], "real_pnl": R["real_pnl"],
                              "why": f"readiness {R['score']} ({R['label']}), {r['n']} trades, "
                                     f"{R['real_pnl']:+.3f} {config.UNIT} after real-world costs"}
    return out


def save_promising(conn, now=None):
    out = promising(conn, now)
    conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES ('promising', ?)", (json.dumps(out),))
    return out


def load_promising(conn):
    try:
        r = conn.execute("SELECT value FROM kv WHERE key='promising'").fetchone()
        return json.loads(r[0]) if r else {}
    except Exception:
        return {}
