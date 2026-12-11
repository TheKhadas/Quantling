"""Strategy graduation pipeline (memecoins). PAPER ONLY: nothing in here can place a real trade.

Three stages:
  1. Research   the research brain (bot/research.py) hands every idea that passed its own backtest to research_hook().
                Each one (and a time-of-day variant of it) is re-tested here on rug-aware, real-price-adjusted
                results and must pass EVERY check in CHECKS. Passing ideas graduate.
  2. Newbie     a graduate gets its own paper desk "nb-<id>" that trades for exactly NEWBIE_H hours, then stops
                ("awaiting" a decision). The owner promotes it or drops it at any time. Drop is permanent: its
                fingerprint goes on a blacklist and research never brings it back.
  3. Candidate  promoted strategies get an ongoing paper desk "pc-<id>" (no lifespan) until retired.

Paper-only guarantee (several independent layers):
  - pipeline desks book their trades in pipeline_trades, a table the executor never reads (it only turns rows of
    `trades` into orders), so there is nothing for it to execute;
  - executor.set_mode() refuses any mode but paper for a pipeline desk, executor.modes() ignores pipeline desks even
    if a row is written into exec_modes by hand, and migrate.activate() refuses them;
  - this module imports nothing that can sign or send (no executor, live, signer or wallet code). The tests check it.

Run:  python -m bot.pipeline           (the 24/7 keeper runs it: the newbie / candidate paper desks)
      python -m bot.pipeline --status
"""
import argparse
import json
import logging
import math
import os
import signal
import statistics
import time
from datetime import datetime

from . import config, db, fees, strategies
from .strategies import exit_signal, fill_price, sane_price

log = logging.getLogger("pipeline")

PAPER_ONLY = True                       # hard-coded: there is no switch for this
PREFIXES = ("nb-", "pc-")               # nb-<id>: newbie desk, pc-<id>: promising-candidate desk

NEWBIE_H = config._f("PIPE_NEWBIE_H", 12.0)               # newbie lifespan, hours from graduation
MAX_NEWBIES = int(config._f("PIPE_MAX_NEWBIES", 6))       # newbie + awaiting-decision desks at once
MAX_GRAD_PER_RUN = int(config._f("PIPE_MAX_GRAD_PER_RUN", 2))
DESK_EQUITY = config._f("PIPE_DESK_EQUITY", config.START_EQUITY_SOL)   # paper balance of each pipeline desk
DESK_SIZE = config._f("PIPE_DESK_SIZE", config.POSITION_SOL)          # paper buy size
MAX_OPEN = int(config._f("PIPE_MAX_OPEN", config.MAX_OPEN_PER_STRATEGY))
EVERY = config._f("PIPE_EVERY", 15.0)                     # seconds between desk cycles
PRICE_EVERY = config._f("PIPE_PRICE_EVERY", 2.0)
FAST_EXITS = int(config._f("PIPE_FAST_EXITS", 1))  # exits on live prices between cycles (2026-12-11)          # seconds between live price refreshes of open positions (display)
TZ_NAME = os.environ.get("PIPE_TZ", "Asia/Famagusta")    # EET (the Mac's own zone)

# ---- graduation thresholds (all must pass) ----
TH = {
    "min_trades": int(config._f("PIPE_MIN_TRADES", 30)),        # closed backtest trades, all slices
    "min_oos_trades": int(config._f("PIPE_MIN_OOS_TRADES", 8)),  # ... of which on the unseen (most recent) slices
    "min_expectancy": config._f("PIPE_MIN_EXPECTANCY", 0.01),   # adjusted mean return a trade (+1.0%)
    "trim_top": config._f("PIPE_TRIM_TOP", 0.05),               # top 5% of trades removed: still > 0
    "oos_keep": config._f("PIPE_OOS_KEEP", 0.25),               # unseen mean > 0 and >= 25% of the in-sample mean
    "max_dd": config._f("PIPE_MAX_DD", 0.20),                   # max drawdown, share of the desk's balance
    "max_rug_rate": config._f("PIPE_MAX_RUG_RATE", 0.10),       # rugs / trades
    "peak_min_n": int(config._f("PIPE_PEAK_MIN_N", 5)),          # trades in rug-peak hours needed to judge them
    "peak_max_rug_rate": config._f("PIPE_PEAK_MAX_RUG_RATE", 0.15),
    "dup_tol": config._f("PIPE_DUP_TOL", 0.25),                 # thresholds within 25% = near-duplicate
}
# haircut defaults (used until the dryrun has enough real Jupiter quotes to calibrate them)
GAP_DEFAULT = config._f("PIPE_GAP_DEFAULT", 0.02)       # real round trip vs paper, per non-rug trade
HIDDEN_RUG_DEFAULT = config._f("PIPE_HIDDEN_RUG", 0.05)  # share of paper "non-rugs" that were really rugs
HAIRCUT_PRIOR_N = 20                                      # shrinkage weight of the defaults
RUG_HOURS = (19, 20, 21)                                  # rug rate peaks 19:00-21:59 EET
BUSY_HOURS = (17, 18, 19, 20, 21, 22, 23, 0, 1, 2)        # busiest 17:00-03:00 EET
WINDOWS = {
    "all": None,
    "busy": BUSY_HOURS,
    "no_peak": tuple(h for h in range(24) if h not in RUG_HOURS),
    "busy_no_peak": tuple(h for h in BUSY_HOURS if h not in RUG_HOURS),
}
WINDOW_LABEL = {"all": "any hour", "busy": "17:00-03:00 EET only", "no_peak": "skips 19:00-22:00 EET",
                "busy_no_peak": "17:00-03:00 EET, skipping 19:00-22:00"}
ACTIVE = ("newbie", "candidate")          # stages whose desk trades
LIVE_STAGES = ("newbie", "awaiting", "candidate")


class PaperOnlyError(RuntimeError):
    pass


def is_pipeline_desk(name):
    return isinstance(name, str) and name.startswith(PREFIXES)


def assert_paper(name, mode):
    """Raise if anything tries to give a pipeline desk a mode other than paper."""
    if is_pipeline_desk(name) and mode != "paper":
        raise PaperOnlyError(f"{name} is a graduation-pipeline desk: paper only, it can never be {mode}")


# ---------------- storage ----------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS pipeline_strategies (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, hypothesis_id INTEGER, research_id INTEGER, source TEXT, base TEXT,
    rules TEXT, params TEXT, fingerprint TEXT, summary TEXT,
    stage TEXT,                 -- newbie | awaiting | candidate | dropped | retired
    graduated_ts REAL, expires_ts REAL, awaiting_ts REAL, promoted_ts REAL, ended_ts REAL, note TEXT,
    checks TEXT, metrics TEXT
);
CREATE INDEX IF NOT EXISTS idx_pipe_stage ON pipeline_strategies(stage);
CREATE TABLE IF NOT EXISTS pipeline_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, sid INTEGER, desk TEXT, stage TEXT, mint TEXT, symbol TEXT, status TEXT,
    entry_ts REAL, entry_price REAL, size_sol REAL, qty_raw TEXT, last_price REAL, peak_price REAL,
    exit_ts REAL, exit_price REAL, pnl_sol REAL, ret REAL, exit_reason TEXT, rug INTEGER DEFAULT 0,
    fill_src TEXT, fee_sol REAL, params TEXT
);
CREATE INDEX IF NOT EXISTS idx_pipe_trades_desk ON pipeline_trades(desk, status);
CREATE TABLE IF NOT EXISTS pipeline_research (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, hypothesis_id INTEGER, source TEXT, base TEXT, rules TEXT,
    params TEXT, fingerprint TEXT, summary TEXT, passed INTEGER, graduated INTEGER DEFAULT 0, sid INTEGER,
    failed TEXT, checks TEXT, metrics TEXT
);
CREATE INDEX IF NOT EXISTS idx_pipe_research_ts ON pipeline_research(ts);
CREATE TABLE IF NOT EXISTS pipeline_blacklist (
    fingerprint TEXT PRIMARY KEY, ts REAL, sid INTEGER, base TEXT, rules TEXT, params TEXT, note TEXT
);
"""


def ensure(conn):
    conn.executescript(SCHEMA)
    try:  # one ladder: a lab desk remembers which pipeline strategy (#N) it came from
        cols = {r[1] for r in conn.execute("PRAGMA table_info(hypotheses)")}
        if cols and "pipeline_sid" not in cols:
            conn.execute("ALTER TABLE hypotheses ADD COLUMN pipeline_sid INTEGER")
        pcols = {r[1] for r in conn.execute("PRAGMA table_info(pipeline_strategies)")}
        if "lab_id" not in pcols:
            conn.execute("ALTER TABLE pipeline_strategies ADD COLUMN lab_id INTEGER")
    except Exception:
        pass


def desk_name(sid, stage):
    return f"pc-{sid}" if stage in ("candidate", "retired") else f"nb-{sid}"


def _j(x, default=None):
    if x is None:
        return default
    try:
        return json.loads(x)
    except (TypeError, ValueError):
        return default


# ---------------- fingerprints, duplicates, blacklist ----------------
def fingerprint(base, rules, params=None):
    """Exact identity of an idea: base desk + rules (+ side). Same format as research.idea_key, so the research loop
    can skip blacklisted ideas before it tests them. The time window and exits are not part of it."""
    side = strategies.side_of(params if isinstance(params, dict) else _j(params, {}))
    return json.dumps([base, sorted([list(r) for r in rules])] + (["short"] if side == "short" else []))


def _close(a, b, tol):
    if a == b:
        return True
    m = max(abs(a), abs(b))
    return m > 0 and abs(a - b) / m <= tol


def near_duplicate(a, b, tol=None):
    """Same base desk, same side, same conditions (feature + direction) and every threshold within tol of the
    other's: basically the same bet."""
    tol = TH["dup_tol"] if tol is None else tol
    pa, pb = _j(a["params"], {}) if isinstance(a["params"], str) else a["params"], \
        _j(b["params"], {}) if isinstance(b["params"], str) else b["params"]
    if a["base"] != b["base"] or strategies.side_of(pa) != strategies.side_of(pb):
        return False
    ra = sorted(_j(a["rules"], []) if isinstance(a["rules"], str) else a["rules"])
    rb = sorted(_j(b["rules"], []) if isinstance(b["rules"], str) else b["rules"])
    if [(r[0], r[1]) for r in ra] != [(r[0], r[1]) for r in rb]:
        return False
    return all(_close(float(x[2]), float(y[2]), tol) for x, y in zip(ra, rb))


def blacklisted(conn, idea):
    """The exact fingerprint, or a near-duplicate of a dropped strategy -> the dropped row, else None."""
    ensure(conn)
    fp = fingerprint(idea["base"], idea["rules"] if not isinstance(idea["rules"], str) else _j(idea["rules"], []),
                     idea["params"])
    r = conn.execute("SELECT * FROM pipeline_blacklist WHERE fingerprint=?", (fp,)).fetchone()
    if r:
        return dict(r)
    for r in conn.execute("SELECT * FROM pipeline_blacklist").fetchall():
        if near_duplicate(idea, dict(r)):
            return dict(r)
    return None


def blacklist_keys(conn):
    ensure(conn)
    return {r[0] for r in conn.execute("SELECT fingerprint FROM pipeline_blacklist")}


def duplicate_of(conn, idea):
    """An active pipeline strategy (newbie, awaiting or candidate) this idea nearly duplicates -> its row."""
    for r in conn.execute("SELECT * FROM pipeline_strategies WHERE stage IN ('newbie','awaiting','candidate')").fetchall():
        if near_duplicate(idea, dict(r)):
            return dict(r)
    return None


# ---------------- time of day ----------------
_tz = None


def tz():
    global _tz
    if _tz is None:
        try:
            from zoneinfo import ZoneInfo
            _tz = ZoneInfo(TZ_NAME)
        except Exception:
            _tz = False  # fall back to the Mac's local time (EET)
    return _tz or None


def hour(ts):
    z = tz()
    return datetime.fromtimestamp(ts, z).hour if z else time.localtime(ts).tm_hour


def window_ok(params, ts):
    hrs = WINDOWS.get((params or {}).get("tod") or "all")
    return hrs is None or hour(ts) in hrs


# ---------------- rug-aware, real-price adjustment ----------------
def calibrate(conn=None):
    """Haircut from the dryrun: every desk trade that was also quoted on Jupiter (real prices) vs its paper result.
    gap = median (paper - real) return on trades that weren't rugs; hidden = share of paper non-rugs that were
    really rugs (real quote <= -90%). Both shrunk toward the defaults so a handful of quotes can't swing them."""
    pairs = []
    try:
        x = db.connect_exec(readonly=True)
        try:
            pairs = [(r[0], r[1]) for r in x.execute(
                "SELECT o.pnl_sol / o.size_sol, t.pnl_sol / t.size_sol FROM orders o JOIN bot.trades t ON t.id=o.paper_trade_id "
                "WHERE o.side='sell' AND o.mode='dryrun' AND o.state='dryrun_ok' AND o.size_sol > 0 AND t.size_sol > 0 "
                "AND t.pnl_sol IS NOT NULL AND o.pnl_sol IS NOT NULL")]
        finally:
            x.close()
    except Exception:
        pairs = []
    return haircut_from(pairs)


def haircut_from(pairs):
    """pairs: [(real_ret, paper_ret)] -> {"gap", "hidden_rug", "n", ...}."""
    non_rug = [(r, p) for r, p in pairs if p > -0.5]
    gaps = [p - r for r, p in non_rug if r > -0.9]
    hidden = sum(1 for r, p in non_rug if r <= -0.9)
    n_g, n_h = len(gaps), len(non_rug)
    gap_raw = statistics.median(gaps) if gaps else None
    gap = ((gap_raw or 0) * n_g + GAP_DEFAULT * HAIRCUT_PRIOR_N) / (n_g + HAIRCUT_PRIOR_N)
    hid = (hidden + HIDDEN_RUG_DEFAULT * HAIRCUT_PRIOR_N) / (n_h + HAIRCUT_PRIOR_N)
    return {"gap": round(max(GAP_DEFAULT / 2, gap), 4), "hidden_rug": round(max(0.0, hid), 4), "n": len(pairs),
            "gap_raw": None if gap_raw is None else round(gap_raw, 4),
            "hidden_raw": round(hidden / n_h, 4) if n_h else None, "hidden_n": hidden}


def adjust(ret, rug, hc):
    """A paper return made honest: a rug is -100%; otherwise pay the real-vs-paper gap, and price in the chance
    that a 'normal' paper trade was really a rug the paper feed didn't see."""
    if rug:
        return -1.0
    h = hc["hidden_rug"]
    return (1 - h) * (ret - hc["gap"]) + h * -1.0


RUG_REASONS = ("liquidity pulled", "rug")
BAD_VENUES = frozenset(x for x in os.environ.get("PIPE_BAD_VENUES", "fluxbeam").split(",") if x)


def untradeable_venues(conn, days=7, min_n=5, min_share=0.5):
    """Venues where Jupiter usually can't price a real trade: the live paper trader asks Jupiter for every fill and
    falls back to a model price when there is no route. A venue whose fills were mostly model prices (FluxBeam: 12
    of 15 on 2026-12-10, with fake-looking +60% paper trades) can't be traded for real, so its backtest trades don't
    count. Plus PIPE_BAD_VENUES."""
    bad = set(BAD_VENUES)
    try:
        for dex, n, jup in conn.execute(
                "SELECT k.dex, COUNT(*), SUM(t.fill_src LIKE 'jupiter%') FROM trades t JOIN tokens k ON k.mint=t.mint "
                "WHERE t.entry_ts > ? AND t.fill_src IS NOT NULL GROUP BY k.dex", (time.time() - days * 86400,)):
            if dex and n >= min_n and (jup or 0) / n < min_share:
                bad.add(dex)
    except Exception:
        pass
    return bad


def venue_map(conn):
    return {r[0]: r[1] for r in conn.execute("SELECT mint, dex FROM tokens WHERE dex IS NOT NULL")}


def is_rug(ret, reason):
    return (reason or "").startswith(RUG_REASONS) or ret <= -0.9


def rug_scan(trades, part, venues=None, bad=(), skipped=None):
    """Backtest trades with pulled pools found: the simulator follows the stale price of an emptied pool (liquidity
    reads 0) and can book it as a win; here any trade whose pool died while it was held becomes -100%.
    Trades on venues Jupiter can't really trade (bad) are dropped: they could not have been made at a real price."""
    out = []
    for t in trades:
        if t["reason"] == "end of data":
            continue
        if bad and venues and venues.get(t["mint"]) in bad:
            if skipped is not None:
                skipped.append(t["mint"])
            continue
        t = dict(t)
        snaps = part.get(t["mint"]) or []
        if not t["mint"].startswith("h:"):  # history candles carry no real liquidity reading
            for i, s in enumerate(snaps):
                if s["ts"] <= t["entry_ts"] or s["ts"] > t["exit_ts"]:
                    continue
                if s.get("liquidity_usd") == 0 and strategies.pool_dead(snaps[max(0, i - 40): i + 1]):
                    t["ret"], t["reason"] = -1.0, "rug (pool emptied while held)"
                    break
        t["rug"] = is_rug(t["ret"], t["reason"])
        out.append(t)
    return out


# ---------------- checks ----------------
def _mean(x):
    return statistics.fmean(x) if x else None


def max_drawdown(rets, equity=None, size=None):
    """Worst peak-to-trough fall of a desk betting `size` per trade from `equity`, as a share of the peak."""
    eq = peak = equity or DESK_EQUITY
    size = size or DESK_SIZE
    dd = 0.0
    for r in rets:
        eq += size * r
        peak = max(peak, eq)
        dd = max(dd, (peak - eq) / peak if peak > 0 else 1.0)
    return dd


def trimmed_mean(rets, top=None):
    top = TH["trim_top"] if top is None else top
    if not rets:
        return None
    k = max(1, int(math.ceil(top * len(rets))))
    keep = sorted(rets)[:-k] if len(rets) > k else []
    return _mean(keep)


def pct(x, d=1):
    return "–" if x is None else f"{100 * x:+.{d}f}%"


def run_checks(tin, tout, hc, control=None, dup=None, black=None):
    """Every graduation check on rug-scanned backtest trades (tin = tuning slices, tout = unseen slices).
    control: adjusted mean of the same exits buying every coin (no rules), on the same data.
    -> (checks, metrics). checks: [{key, label, ok, value, need}]"""
    for t in tin + tout:
        t["adj"] = adjust(t["ret"], t["rug"], hc)
    allt = sorted(tin + tout, key=lambda t: t["exit_ts"])
    adj = [t["adj"] for t in allt]
    a_in, a_out = [t["adj"] for t in tin], [t["adj"] for t in tout]
    n, rugs = len(allt), sum(t["rug"] for t in allt)
    m = {
        "n": n, "n_in": len(tin), "n_out": len(tout), "rugs": rugs,
        "rug_rate": rugs / n if n else None,
        "mean_raw": _mean([t["ret"] for t in allt]), "mean_adj": _mean(adj),
        "trimmed": trimmed_mean(adj), "is_mean": _mean(a_in), "oos_mean": _mean(a_out),
        "win_rate": sum(x > 0 for x in adj) / n if n else None,
        "max_dd": max_drawdown([t["adj"] for t in allt]) if n else None,
        "gap": hc["gap"], "hidden_rug": hc["hidden_rug"],
    }
    peak = [t for t in allt if hour(t["entry_ts"]) in RUG_HOURS]
    m["peak_n"], m["peak_mean"] = len(peak), _mean([t["adj"] for t in peak])
    m["peak_rug_rate"] = sum(t["rug"] for t in peak) / len(peak) if peak else None
    C = []

    def add(key, label, ok, value, need):
        C.append({"key": key, "label": label, "ok": bool(ok), "value": value, "need": need})

    m["control"] = control
    add("edge", "Rules add an edge", m["mean_adj"] is not None and (control is None or m["mean_adj"] > control),
        f"{pct(m['mean_adj'])} vs {pct(control)} without its rules",
        "better than the same exits without the rules")
    add("min_trades", "Enough trades", n >= TH["min_trades"] and len(tout) >= TH["min_oos_trades"],
        f"{n} trades, {len(tout)} unseen", f">= {TH['min_trades']}, >= {TH['min_oos_trades']} unseen")
    add("expectancy", "Expectancy after fees, slippage, rugs",
        m["mean_adj"] is not None and m["mean_adj"] >= TH["min_expectancy"],
        f"{pct(m['mean_adj'])} a trade (paper {pct(m['mean_raw'])})", f">= {pct(TH['min_expectancy'])}")
    add("top5", f"Profitable without its top {TH['trim_top']:.0%} trades", (m["trimmed"] or -1) > 0,
        pct(m["trimmed"]), "> 0")
    ok_oos = (m["oos_mean"] is not None and m["oos_mean"] > 0 and
              (m["is_mean"] is None or m["is_mean"] <= 0 or m["oos_mean"] >= TH["oos_keep"] * m["is_mean"]))
    add("walk_forward", "Holds up out of sample", ok_oos, f"unseen {pct(m['oos_mean'])} vs tuning {pct(m['is_mean'])}",
        f"unseen > 0 and >= {TH['oos_keep']:.0%} of tuning")
    add("drawdown", "Max drawdown", m["max_dd"] is not None and m["max_dd"] <= TH["max_dd"],
        "–" if m["max_dd"] is None else f"{100 * m['max_dd']:.1f}%",
        f"<= {100 * TH['max_dd']:.0f}% of a {DESK_EQUITY:g} SOL desk at {DESK_SIZE:g} SOL a trade")
    add("rug_rate", "Rug rate", m["rug_rate"] is not None and m["rug_rate"] <= TH["max_rug_rate"],
        "–" if m["rug_rate"] is None else f"{100 * m['rug_rate']:.1f}% ({rugs})", f"<= {100 * TH['max_rug_rate']:.0f}%")
    if len(peak) < TH["peak_min_n"]:
        ok_p, val = True, f"{len(peak)} trades in 19-22h EET (too few to hurt)"
    else:
        ok_p = (m["peak_mean"] or 0) >= 0 and (m["peak_rug_rate"] or 0) <= TH["peak_max_rug_rate"]
        val = f"{len(peak)} trades, {pct(m['peak_mean'])}, rugs {100 * (m['peak_rug_rate'] or 0):.0f}%"
    add("rug_hours", "Rug-peak hours (19:00-22:00 EET)", ok_p, val,
        f"< {TH['peak_min_n']} trades there, or >= 0% and rugs <= {100 * TH['peak_max_rug_rate']:.0f}%")
    add("unique", "Not a near-duplicate", not dup and not black,
        (f"near-duplicate of #{dup['id']} ({dup['stage']})" if dup else
         "blacklisted (dropped before)" if black else "unique"), "no active or dropped strategy alike")
    return C, m


# ---------------- research stage ----------------
def describe(row):
    from .research import describe as rdesc
    rules = row["rules"] if not isinstance(row["rules"], str) else _j(row["rules"], [])
    p = row["params"] if isinstance(row["params"], dict) else _j(row["params"], {})
    txt = rdesc(row["base"], rules, p)
    ex = []
    if p.get("take_profit") is not None:
        ex.append(f"take profit +{100 * p['take_profit']:.0f}%")
    if p.get("stop_loss") is not None:
        ex.append(f"stop -{100 * p['stop_loss']:.0f}%")
    if p.get("trailing_stop") is not None:
        ex.append(f"trail {100 * p['trailing_stop']:.0f}%")
    if p.get("max_hold_min") is not None:
        ex.append(f"max {strategies.max_hold(p):g} min")
    w = p.get("tod") or "all"
    return f"{txt}. Exits: {', '.join(ex) or 'base desk'}. Hours: {WINDOW_LABEL.get(w, w)}."


def evaluate(p, parts_in, parts_out, hc, venues=None, bad=(), skipped=None):
    """Backtest p on every slice with its time window, then find the rugs and drop untradeable venues.
    -> (tuning trades, unseen trades)."""
    from .backtest import simulate
    from .research import HIST_MISSING
    if any(r[0] in HIST_MISSING for r in p.get("rules") or []):
        parts_in = [q for q in parts_in if not next(iter(q), "").startswith("h:")]
    allow = (lambda ts: window_ok(p, ts)) if (p.get("tod") or "all") != "all" else None
    tin, tout = [], []
    for part in parts_in:
        tin += rug_scan(simulate("lab", p, part, allow_entry=allow)[1], part, venues, bad, skipped)
    for part in parts_out:
        tout += rug_scan(simulate("lab", p, part, allow_entry=allow)[1], part, venues, bad, skipped)
    return tin, tout


EVAL_MAX = int(config._f("PIPE_EVAL_MAX", 16))     # ideas re-tested per research run (x2: a time-of-day variant)
WINDOW_H = config._f("PIPE_WINDOW_H", 24.0)        # live snapshots the checks run on (research itself uses 8 h); 16 h until 2026-12-10 (crypto off to free RAM)
SEGMENTS, HOLDOUT = 5, 2                           # walk-forward: the last 2 of 5 time slices are unseen


def honest_parts(conn, parts_in, now, recent=None, recent_since=None):
    """Slices for the checks: research's history slices (months of pump.fun launches) + the first SEGMENTS-HOLDOUT
    slices of the last WINDOW_H hours of live snapshots for tuning, the last HOLDOUT slices unseen.
    recent: snapshots research already loaded from recent_since on: reused, so only the older part is read again
    (half the load time, and no second copy of the recent hours in memory)."""
    from .backtest import load_history
    from .optimizer import slices
    since = now - WINDOW_H * 3600
    if recent and recent_since and since < recent_since < now:
        hist = load_history(conn, since, recent_since)
        for m, v in recent.items():  # older part first, then research's: each coin stays oldest-first
            hist.setdefault(m, []).extend(s for s in v if s["ts"] >= recent_since)
    else:
        hist = load_history(conn, since)
    if not hist:
        return [], []
    first = min(s["ts"] for v in hist.values() for s in v)
    edges = [first + (now + 1 - first) * i / SEGMENTS for i in range(SEGMENTS + 1)]
    parts = slices(hist, edges)
    hist_parts = [q for q in parts_in if next(iter(q), "").startswith("h:")]
    return hist_parts + parts[:SEGMENTS - HOLDOUT], parts[SEGMENTS - HOLDOUT:]


def research_hook(conn, passed, misses, parts_in, parts_out, rng, now, hids=None, recent=None, recent_since=None):
    """Called by research() with this run's ideas: (source, base, rules, params, backtest result) tuples.
    The ideas that passed research's own backtest and its closest misses are re-tested (all hours, plus one
    time-of-day variant) on rug-aware, real-price-adjusted results, without the venues Jupiter can't trade, against
    every check. Ideas that pass everything graduate to the Newbie stage. -> messages for the event log."""
    if config.CRYPTO:
        return []
    ensure(conn)
    ideas = list(passed) + sorted(misses, key=lambda r: -(r[4].get("robust") or 0))
    ideas = ideas[:EVAL_MAX]
    if not ideas:
        return []
    pin, pout = honest_parts(conn, parts_in, now, recent, recent_since)
    if not pout:
        return []
    hc = calibrate(conn)
    conn.execute("INSERT INTO kv(key, value) VALUES ('pipeline_haircut', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (json.dumps(dict(hc, ts=now)),))
    conn.commit()
    hids = hids or {}
    venues, bad = venue_map(conn), untradeable_venues(conn)
    rows, controls = [], {}

    def control(v):
        """Adjusted mean of the same idea without its rules: every coin (or the base desk alone) with v's exits and
        hours. The rules must beat it."""
        cp = dict(v, rules=[])
        key = json.dumps(cp, sort_keys=True)
        if key not in controls:
            a, b = evaluate(cp, pin, pout, hc, venues, bad)
            for t in a + b:
                t["adj"] = adjust(t["ret"], t["rug"], hc)
            controls[key] = _mean([t["adj"] for t in a + b])
        return controls[key]

    for source, base, rules, p, res in ideas:
        variants = [dict(p, tod="all"), dict(p, tod=rng.choice([w for w in WINDOWS if w != "all"]))]
        for v in variants:
            skipped = []
            tin, tout = evaluate(v, pin, pout, hc, venues, bad, skipped)
            idea = {"base": base, "rules": rules, "params": v}
            checks, m = run_checks(tin, tout, hc, control(v), duplicate_of(conn, idea),
                                   blacklisted(conn, idea))
            m.update({"skipped_venue": len(skipped), "bad_venues": sorted(bad), "research_why": res.get("why"),
                      "window_h": WINDOW_H})
            rows.append((source, base, rules, v, checks, m))
    msgs, grads = [], 0
    room = MAX_NEWBIES - conn.execute("SELECT COUNT(*) FROM pipeline_strategies WHERE stage IN ('newbie','awaiting')").fetchone()[0]
    rows.sort(key=lambda r: (not all(c["ok"] for c in r[4]), -(r[5].get("mean_adj") or -9)))
    for source, base, rules, p, checks, m in rows:
        ok = all(c["ok"] for c in checks)
        idea = {"base": base, "rules": rules, "params": p}
        summ = describe(idea)
        fp = fingerprint(base, rules, p)
        failed = ", ".join(c["label"] for c in checks if not c["ok"])
        cur = conn.execute("INSERT INTO pipeline_research(ts, hypothesis_id, source, base, rules, params, fingerprint, summary, "
                           "passed, failed, checks, metrics) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                           (now, hids.get(fp), source, base, json.dumps(rules), json.dumps(p), fp, summ, int(ok), failed,
                            json.dumps(checks), json.dumps(m)))
        rid = cur.lastrowid
        if not ok:
            continue
        if grads >= MAX_GRAD_PER_RUN or room <= 0:
            conn.execute("UPDATE pipeline_research SET failed=? WHERE id=?",
                         ("passed every check, waiting for a free newbie slot", rid))
            continue
        if duplicate_of(conn, idea):  # a variant graduated a moment ago in this same run
            conn.execute("UPDATE pipeline_research SET passed=0, failed=? WHERE id=?", ("Not a near-duplicate", rid))
            continue
        sid = graduate(conn, idea, source, checks, m, now, rid, hids.get(fp))
        grads += 1
        room -= 1
        msgs.append(f"Strategy #{sid} graduated to Newbie (paper desk nb-{sid}, {NEWBIE_H:g} h): {summ}")
    conn.execute("DELETE FROM pipeline_research WHERE id NOT IN (SELECT id FROM pipeline_research ORDER BY ts DESC, id DESC LIMIT 400)")
    for mm in msgs:
        db.log_event(conn, "research", "graduate", mm)
    conn.commit()
    return msgs


def graduate(conn, idea, source, checks, metrics, now, research_id=None, hypothesis_id=None):
    ensure(conn)
    p = dict(idea["params"])
    cur = conn.execute(
        "INSERT INTO pipeline_strategies(ts, hypothesis_id, research_id, source, base, rules, params, fingerprint, summary, "
        "stage, graduated_ts, expires_ts, checks, metrics) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (now, hypothesis_id, research_id, source, idea["base"], json.dumps(idea["rules"]), json.dumps(p),
         fingerprint(idea["base"], idea["rules"], p), describe(idea), "newbie", now, now + NEWBIE_H * 3600,
         json.dumps(checks), json.dumps(metrics)))
    sid = cur.lastrowid
    if research_id:
        conn.execute("UPDATE pipeline_research SET graduated=1, sid=? WHERE id=?", (sid, research_id))
    return sid


# ---------------- owner decisions ----------------
def _get(conn, sid):
    ensure(conn)
    r = conn.execute("SELECT * FROM pipeline_strategies WHERE id=?", (int(sid),)).fetchone()
    if not r:
        raise ValueError(f"no pipeline strategy #{sid}")
    return dict(r)


def promote(conn, sid, now=None):
    """Newbie (trading or awaiting a decision) -> Promising Candidate with its own ongoing paper desk."""
    now = now or time.time()
    r = _get(conn, sid)
    if r["stage"] not in ("newbie", "awaiting"):
        raise ValueError(f"#{sid} is {r['stage']}: only newbies can be promoted")
    conn.execute("UPDATE pipeline_strategies SET stage='candidate', promoted_ts=?, note=? WHERE id=?",
                 (now, f"promoted by the owner {time.strftime('%Y-%m-%d %H:%M', time.localtime(now))}", r["id"]))
    stop_desk(conn, f"nb-{r['id']}", "promoted", now)
    db.log_event(conn, "research", "graduate", f"Strategy #{r['id']} promoted to Promising Candidates: paper desk pc-{r['id']}")
    conn.commit()
    return _get(conn, sid)


def drop(conn, sid, now=None, note=None):
    """Permanent: the strategy stops and its fingerprint is blacklisted, so research never regenerates it."""
    now = now or time.time()
    r = _get(conn, sid)
    if r["stage"] not in ("newbie", "awaiting"):
        raise ValueError(f"#{sid} is {r['stage']}: only newbies can be dropped")
    conn.execute("UPDATE pipeline_strategies SET stage='dropped', ended_ts=?, note=? WHERE id=?",
                 (now, note or "dropped by the owner (blacklisted)", r["id"]))
    conn.execute("INSERT OR REPLACE INTO pipeline_blacklist(fingerprint, ts, sid, base, rules, params, note) VALUES (?,?,?,?,?,?,?)",
                 (r["fingerprint"], now, r["id"], r["base"], r["rules"], r["params"], note or "dropped by the owner"))
    stop_desk(conn, f"nb-{r['id']}", "dropped", now)
    db.log_event(conn, "research", "graduate", f"Strategy #{r['id']} dropped for good: blacklisted, research won't bring it back")
    conn.commit()
    return _get(conn, sid)


def retire(conn, sid, now=None):
    now = now or time.time()
    r = _get(conn, sid)
    if r["stage"] != "candidate":
        raise ValueError(f"#{sid} is {r['stage']}: only promising candidates can be retired")
    conn.execute("UPDATE pipeline_strategies SET stage='retired', ended_ts=?, note=? WHERE id=?",
                 (now, "retired by the owner", r["id"]))
    stop_desk(conn, f"pc-{r['id']}", "retired", now)
    db.log_event(conn, "research", "graduate", f"Promising candidate #{r['id']} retired: desk pc-{r['id']} stopped")
    conn.commit()
    return _get(conn, sid)


# ---------------- one ladder: candidate -> lab desk ----------------
def lab_ready(conn, r, hc=None):
    """(ok, why) for a candidate taking a lab slot: enough trades on its pc- desk, real-price-adjusted mean return above
    LADDER_LAB_MIN_ADJ, few rugs."""
    trades = [dict(t) for t in conn.execute("SELECT ret, rug, exit_reason FROM pipeline_trades WHERE desk=? AND status='closed'",
                                             (f"pc-{r['id']}",))]
    n = len(trades)
    if n < config.LADDER_LAB_MIN_TRADES:
        return False, f"{n}/{config.LADDER_LAB_MIN_TRADES} candidate trades"
    hc = hc or calibrate(conn)
    adj = _mean([adjust(t["ret"] or 0, t["rug"] or is_rug(t["ret"] or 0, t["exit_reason"] or ""), hc) for t in trades])
    rugs = sum(1 for t in trades if t["rug"] or is_rug(t["ret"] or 0, t["exit_reason"] or "")) / n
    if adj <= config.LADDER_LAB_MIN_ADJ:
        return False, f"adjusted {pct(adj)} a trade"
    if rugs > config.LADDER_LAB_MAX_RUG:
        return False, f"rugs {rugs:.0%}"
    return True, f"{n} candidate trades, adjusted {pct(adj)} a trade, rugs {rugs:.0%}"


def to_lab(conn, sid, now=None, why="", by="ladder"):
    """Candidate #sid -> a lab desk in the main trader (same rules and exits). Its pc- desk stops."""
    now = now or time.time()
    ensure(conn)
    r = _get(conn, sid)
    if r["stage"] != "candidate":
        raise ValueError(f"#{sid} is {r['stage']}: only promising candidates can move to a lab desk")
    cur = conn.execute("INSERT INTO hypotheses(ts, source, base, rules, params, status, live_ts, note, pipeline_sid) "
                       "VALUES (?,?,?,?,?,?,?,?,?)",
                       (now, "ladder", r["base"], r["rules"], r["params"], "live", now,
                        f"Strategy #{sid} from the pipeline ({by}): {why}", sid))
    hid = cur.lastrowid
    conn.execute("UPDATE pipeline_strategies SET stage='lab', lab_id=?, note=? WHERE id=?",
                 (hid, f"moved to lab desk lab-{hid} {time.strftime('%Y-%m-%d %H:%M', time.localtime(now))} ({by})", sid))
    stop_desk(conn, f"pc-{sid}", "moved to lab", now)
    msg = f"Strategy #{sid} moved up to lab desk lab-{hid} in the main trader ({why})"
    db.log_event(conn, "research", "graduate", msg)
    conn.commit()
    return hid, msg


def owner_to_lab(conn, sid, now=None):
    """The owner moves a candidate into a lab slot now, bar met or not (the dashboard asks to confirm)."""
    live = conn.execute("SELECT COUNT(*) FROM hypotheses WHERE status='live'").fetchone()[0]
    if live >= config.LAB_SLOTS:
        raise ValueError(f"all {config.LAB_SLOTS} lab slots are taken: retire a lab desk first")
    ok, why = lab_ready(conn, _get(conn, sid))
    hid, _ = to_lab(conn, sid, now, ("met the bar: " if ok else "owner's call, bar not met: ") + why, by="owner")
    return {"lab_id": hid, "desk": f"lab-{hid}"}


def ladder_to_lab(conn, now=None):
    """Each research run: proven candidates take free lab slots, best adjusted record first. -> messages."""
    now = now or time.time()
    ensure(conn)
    live = conn.execute("SELECT COUNT(*) FROM hypotheses WHERE status='live'").fetchone()[0]
    room = config.LAB_SLOTS - live
    if room <= 0:
        return []
    hc = calibrate(conn)
    ready = []
    for r in conn.execute("SELECT * FROM pipeline_strategies WHERE stage='candidate' ORDER BY promoted_ts").fetchall():
        ok, why = lab_ready(conn, dict(r), hc)
        if ok:
            ready.append((dict(r), why))
    out = []
    for r, why in ready[:room]:
        out.append(to_lab(conn, r["id"], now, why)[1])
    return out


def expire(conn, now=None):
    """Newbies past their lifespan stop trading and wait for the owner's decision."""
    now = now or time.time()
    out = []
    for r in conn.execute("SELECT id FROM pipeline_strategies WHERE stage='newbie' AND expires_ts <= ?", (now,)).fetchall():
        conn.execute("UPDATE pipeline_strategies SET stage='awaiting', awaiting_ts=? WHERE id=?", (now, r["id"]))
        stop_desk(conn, f"nb-{r['id']}", "lifespan over", now)
        db.log_event(conn, "research", "graduate", f"Newbie #{r['id']} finished its {NEWBIE_H:g} h: awaiting your decision")
        out.append(r["id"])
    conn.commit()
    return out


def stop_desk(conn, desk, why, now=None, price_of=None):
    """Close a desk's open paper positions at their last price (no new quotes: the desk is done)."""
    now = now or time.time()
    for t in conn.execute("SELECT * FROM pipeline_trades WHERE desk=? AND status='open'", (desk,)).fetchall():
        px = (price_of(t) if price_of else None) or t["last_price"] or t["entry_price"]
        book_close(conn, dict(t), px, None, f"desk stopped ({why})", now, quote=None)


# ---------------- paper desks ----------------
def book_close(conn, t, price, liq, reason, now, quote=None, limit=None, check_limit=False):
    """Book the sale of an open pipeline trade. quote: Jupiter's {"out"} for the exact coins (real price), else the
    model fill. An emptied pool sells for nothing. check_limit: a limit sell (bot/limits.py) that can't fill yet
    books nothing and returns None."""
    p = _j(t["params"], {})
    size = t["size_sol"]
    if reason.startswith("liquidity pulled") and not liq:
        fill, src = 0.0, "rug"
    elif quote:
        fill, src = t["entry_price"] * (quote["out"] / 1e9) / size, "jupiter"
    elif liq:
        fill, src = fill_price(price, size, liq, "sell"), "model"
    else:
        fill, src = price * (1 - config.FEE), "model"
    if check_limit:
        from . import limits
        ok, reason = limits.check(conn, "pipeline_trades", t["id"], fill, price, reason, now, limit=limit)
        if not ok:
            conn.execute("UPDATE pipeline_trades SET last_price=? WHERE id=?", (price, t["id"]))
            return None
    if reason.startswith(("take profit", "trailing stop")) and t["entry_price"] and fill / t["entry_price"] - 1 <= -0.5:
        reason = "liquidity pulled (price spike on a drained pool)"
    pnl = size * (fill / t["entry_price"] - 1) if t["entry_price"] else -size
    fee = t["fee_sol"] or 0.0
    proceeds = size + pnl
    fee += fees.swap_fee(proceeds, None) if proceeds > 0 else config.NETWORK_FEE_SOL
    pnl -= fee
    ret = pnl / size if size else 0.0
    conn.execute("UPDATE pipeline_trades SET status='closed', exit_ts=?, exit_price=?, pnl_sol=?, ret=?, exit_reason=?, "
                 "last_price=?, rug=?, fee_sol=?, fill_src=COALESCE(fill_src,'') || ? WHERE id=?",
                 (now, fill, pnl, ret, reason, price, int(is_rug(ret, reason)), fee, "/" + src, t["id"]))
    db.log_event(conn, "research", "pipeline", f"Paper SELL {t['symbol'] or t['mint'][:6]} ({reason}) {pnl:+.3f} SOL "
                                               f"{100 * ret:+.1f}% · {t['desk']}", t["mint"])
    return pnl


from . import control  # noqa: E402  (control centre: paused desks take no new entries)


class Desks:
    """Runs every active pipeline desk on the live snapshots. Paper only: books into pipeline_trades."""

    def __init__(self, conn, http=None, quote_fn=None):
        self.conn, self.http, self.quote_fn = conn, http, quote_fn
        self.last_seen = {}
        self.stopped = False
        ensure(conn)
        conn.commit()

    def history(self):
        from .backtest import SNAP_COLS
        since = time.time() - config.TRADER_HISTORY_MIN * 60
        out = {}
        for r in self.conn.execute(
                f"SELECT s.mint, t.symbol, t.pair_created_at, {', '.join('s.' + c.strip() for c in SNAP_COLS.split(','))} "
                "FROM snapshots s JOIN tokens t ON t.mint = s.mint WHERE s.ts >= ? AND t.status IN ('passed', 'traded') "
                "ORDER BY s.mint, s.ts", (since,)).fetchall():
            out.setdefault(r["mint"], []).append(dict(r))
        return out

    def desks(self):
        out = {}
        for r in self.conn.execute("SELECT * FROM pipeline_strategies WHERE stage IN ('newbie','candidate')").fetchall():
            out[desk_name(r["id"], r["stage"])] = (r["id"], r["stage"], _j(r["params"], {}))
        return out

    def quote(self, mint, side, amount_raw, model, liq):
        if not config.JUPITER_FILLS or (self.quote_fn is None and self.http is None):
            return None
        try:
            if self.quote_fn:
                q = self.quote_fn(mint, side, amount_raw)
            else:
                from . import quotes
                q = quotes.jupiter(self.http, mint, side, amount_raw)
        except Exception:
            log.exception("jupiter quote failed")
            return None
        if q and (liq or 0) >= config.MIN_LIQUIDITY_USD and q["cost"] > max(0.05, 10 * model):
            return None  # Jupiter couldn't reach the main pool: that quote says nothing about the real market
        return q

    def step(self, now=None):
        now = now or time.time()
        c = self.conn
        expire(c, now)
        desks = self.desks()
        for t in c.execute("SELECT * FROM pipeline_trades WHERE status='open'").fetchall():  # stage changed meanwhile
            if t["desk"] not in desks:
                book_close(c, dict(t), t["last_price"] or t["entry_price"], None, "desk stopped", now)
        hist = self.history()
        if now - getattr(self, "venue_ts", 0) > 900:
            self.venue_ts, self.venues, self.bad = now, venue_map(c), untradeable_venues(c)
        # 1. exits
        from . import manual
        sells = manual.pending(c, "pipeline_trades")  # manual sells asked for on the dashboard's Open positions tab
        for t in c.execute("SELECT * FROM pipeline_trades WHERE status='open'").fetchall():
            t = dict(t)
            tp = _j(t["params"], {})
            hh = hist.get(t["mint"]) or []
            snap = hh[-1] if hh else None
            good = next((x for x in reversed(hh[:-1]) if (x.get("liquidity_usd") or 0) > 0), None)
            if snap and good:
                snap = dict(snap, price_usd=sane_price(good, snap))
            held = (now - t["entry_ts"]) / 60
            if not snap or not snap.get("price_usd"):
                if held >= strategies.max_hold(tp) or t["id"] in sells:
                    book_close(c, t, t["last_price"] or t["entry_price"], None,
                               "time exit (no data)" if held >= strategies.max_hold(tp) else manual.REASON + " (no data)", now)
                    manual.done(c, "pipeline_trades", t["id"])
                continue
            pos = {"entry_ts": t["entry_ts"], "entry_price": t["entry_price"],
                   "peak_price": max(t["peak_price"] or t["entry_price"], snap["price_usd"])}
            reason = (("liquidity pulled (pool reads empty)" if strategies.pool_dead(hh) else None)
                      or exit_signal(tp, pos, snap) or ("liquidity draining" if strategies.lp_draining(hh) else None)
                      or ("time exit" if held >= strategies.max_hold(tp) else None)
                      or (manual.REASON if t["id"] in sells else None))
            if reason:
                liq = snap.get("liquidity_usd")
                q = None
                c.commit()  # never hold the write lock through a network call
                if t["qty_raw"] and not reason.startswith("liquidity pulled"):
                    model = config.FEE + (min(0.5, t["size_sol"] * config.UNIT_USD / liq) if liq else 0.01)
                    q = self.quote(t["mint"], "sell", int(t["qty_raw"]), model, liq)
                lim = sells[t["id"]]["limit"] if reason == manual.REASON else None
                if book_close(c, t, snap["price_usd"], liq, reason, now, quote=q, limit=lim, check_limit=True) is not None:
                    manual.done(c, "pipeline_trades", t["id"])
                c.commit()
            else:
                c.execute("UPDATE pipeline_trades SET last_price=?, peak_price=? WHERE id=?",
                          (snap["price_usd"], pos["peak_price"], t["id"]))
        if sells:
            manual.sweep(c, "pipeline_trades")
        from . import limits
        limits.sweep(c, "pipeline_trades", now)
        c.commit()
        # 2. entries (each fresh snapshot once)
        opened = 0
        for mint, h in hist.items():
            snap = h[-1]
            if self.last_seen.get(mint) == snap["ts"] or now - snap["ts"] > 90:
                continue
            self.last_seen[mint] = snap["ts"]
            if (snap.get("liquidity_usd") or 0) < config.MIN_LIQUIDITY_USD:
                continue
            sym = snap.get("symbol") or mint[:6]
            if config.excluded(mint, sym) or self.venues.get(mint) in self.bad:
                continue
            for name, (sid, stage, p) in desks.items():
                if not window_ok(p, now) or strategies.is_short(p) or control.paused(c, name):
                    continue
                if c.execute("SELECT 1 FROM pipeline_trades WHERE desk=? AND mint=? AND (status='open' OR exit_ts > ?) LIMIT 1",
                             (name, mint, now - config.REENTRY_COOLDOWN_MIN * 60)).fetchone():
                    continue
                if c.execute("SELECT COUNT(*) FROM pipeline_trades WHERE desk=? AND status='open'", (name,)).fetchone()[0] >= MAX_OPEN:
                    continue
                window = h[max(0, len(h) - 1 - strategies.lookback("lab", p)):]
                if not strategies.entry_signal("lab", p, window):
                    continue
                opened += bool(self.open(name, sid, stage, mint, sym, snap, p, now))
        db.beat(c, "pipeline", "ok", f"{len(desks)} pipeline paper desks, {opened} new paper buys")
        c.commit()
        return opened

    def open(self, name, sid, stage, mint, sym, snap, p, now):
        size = DESK_SIZE
        if config.RISK_PER_TRADE > 0:  # 2% of this desk's equity (the graduation checks keep measuring at DESK_SIZE)
            real = self.conn.execute("SELECT COALESCE(SUM(pnl_sol), 0) FROM pipeline_trades WHERE desk=? AND status='closed'",
                                     (name,)).fetchone()[0]
            size = round(config.RISK_PER_TRADE * max(0.0, DESK_EQUITY + real), 4)
        elif config.STAKE_SOL > 0:  # fixed stake (the graduation checks keep measuring at DESK_SIZE = 0.5 SOL)
            real = self.conn.execute("SELECT COALESCE(SUM(pnl_sol), 0) FROM pipeline_trades WHERE desk=? AND status='closed'",
                                     (name,)).fetchone()[0]
            size = round(min(config.STAKE_SOL, config.STAKE_MAX_SHARE * max(0.0, DESK_EQUITY + real)), 4)
        from . import concentration
        if concentration.check(self.conn, mint, sym, size, now):
            return False  # token / copycat cap across all desks
        liq = snap.get("liquidity_usd")
        model = config.FEE + (min(0.5, size * config.UNIT_USD / liq) if liq else 0.01)
        quoting = config.JUPITER_FILLS and (self.quote_fn is not None or self.http is not None)
        self.conn.commit()  # never hold the write lock through a network call
        q = self.quote(mint, "buy", size * 1e9, model, liq) if quoting else None
        if q:
            fill, src, qty = snap["price_usd"] * (1 + q["cost"]), "jupiter", str(q["out"])
        elif quoting:
            return False  # no real route at a sane price right now: a real buyer couldn't do it either
        else:
            fill, src, qty = fill_price(snap["price_usd"], size, liq, "buy"), "model", None
        fee = fees.swap_fee(size, snap.get("pair_created_at"))
        self.conn.execute(
            "INSERT INTO pipeline_trades(sid, desk, stage, mint, symbol, status, entry_ts, entry_price, size_sol, qty_raw, "
            "last_price, peak_price, fill_src, fee_sol, params) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, name, stage, mint, sym, "open", now, fill, size, qty, snap["price_usd"], snap["price_usd"], src, fee,
             json.dumps(p)))
        db.log_event(self.conn, "research", "pipeline", f"Paper BUY {size:g} SOL of {sym} ({name}, {stage} desk)", mint)
        self.conn.commit()
        return True

    def run(self):
        import httpx
        self.http = self.http or httpx.Client(headers={"user-agent": "quantling/0.1"})
        while not self.stopped:
            try:
                config.refresh_unit_usd()
                t0, age = time.time(), time.time() - db.snapshot_round(self.conn)
                self.step()
                log.info("cycle %.1f s, prices %.1f s old at start", time.time() - t0, age)
            except Exception:
                log.exception("pipeline step failed")
                try:
                    self.conn.rollback()
                    db.beat(self.conn, "pipeline", "error", "step failed, retrying")
                except Exception:
                    pass
            started, seen = time.time(), db.snapshot_round(self.conn)
            end, next_px = started + EVERY, started + PRICE_EVERY
            while not self.stopped and time.time() < end:
                time.sleep(0.25)
                now = time.time()
                if (config.EVENT_DRIVEN and now - started >= config.EVENT_MIN_GAP_S
                        and db.snapshot_round(self.conn) > seen):
                    break  # fresh prices just landed: decide now
                if now >= next_px and now < end - 1:
                    next_px = now + PRICE_EVERY
                    try:
                        self.refresh_prices()
                    except Exception:
                        log.exception("pipeline price refresh failed")

    def refresh_prices(self):
        """Between cycles: live prices for open positions, and (FAST_EXITS) stops / targets / trailing / break-even
        fired on them right away, as the main trader does, instead of waiting up to 15 s for the next snapshot.
        Time limits and liquidity-trend exits stay with the full cycle."""
        from . import quotes
        c = self.conn
        opens = [dict(t) for t in c.execute("SELECT * FROM pipeline_trades WHERE status='open'").fetchall()]
        if not opens or self.http is None:
            return 0
        pairs = {r[0]: r[1] for r in c.execute(
            "SELECT mint, pair_address FROM tokens WHERE mint IN (SELECT mint FROM pipeline_trades WHERE status='open')")}
        q = quotes.fetch(self.http, [t["mint"] for t in opens], pairs)
        from . import manual
        sells = manual.pending(c, "pipeline_trades")
        n, now = 0, time.time()
        for t in opens:
            px, liq = (q.get(t["mint"]) or (None, None))[:2]
            if not px or px <= 0:
                continue
            r = c.execute("SELECT price_usd, liquidity_usd FROM snapshots WHERE mint=? AND liquidity_usd > 0 "
                          "ORDER BY ts DESC LIMIT 1", (t["mint"],)).fetchone()
            if not liq:
                liq = r[1] if r else None
            if r:  # a spike the pool's liquidity doesn't back up is a feed glitch
                px = sane_price({"price_usd": r[0], "liquidity_usd": r[1]}, {"price_usd": px, "liquidity_usd": liq})
            tp = _j(t["params"], {})
            pos = {"entry_ts": t["entry_ts"], "entry_price": t["entry_price"],
                   "peak_price": max(t["peak_price"] or t["entry_price"], px)}
            reason = exit_signal(tp, pos, {"price_usd": px, "liquidity_usd": liq, "ts": now}) if FAST_EXITS and tp else None
            if reason and (reason.startswith(("time exit", "max hold"))):
                reason = None
            if not reason and t["id"] in sells:
                reason = manual.REASON  # manual sells go out on the next live price, not the next full cycle
            if reason:
                c.commit()  # never hold the write lock through a network call
                qq = None
                if t["qty_raw"] and not reason.startswith("liquidity pulled"):
                    model = config.FEE + (min(0.5, t["size_sol"] * config.UNIT_USD / liq) if liq else 0.01)
                    qq = self.quote(t["mint"], "sell", int(t["qty_raw"]), model, liq)
                lim = sells[t["id"]]["limit"] if reason == manual.REASON else None
                if book_close(c, t, px, liq, reason, now, quote=qq, limit=lim, check_limit=True) is not None:
                    manual.done(c, "pipeline_trades", t["id"])
                    n += 1
                c.commit()
            else:
                c.execute("UPDATE pipeline_trades SET last_price=?, peak_price=? WHERE id=? AND status='open'",
                          (px, pos["peak_price"], t["id"]))
        c.commit()
        return n


# ---------------- views (dashboard) ----------------
def desk_stats(conn, desk, now=None):
    now = now or time.time()
    rows = [dict(r) for r in conn.execute("SELECT * FROM pipeline_trades WHERE desk=? ORDER BY entry_ts", (desk,))]
    closed = [r for r in rows if r["status"] == "closed"]
    opens = [r for r in rows if r["status"] == "open"]
    realized = sum(r["pnl_sol"] or 0 for r in closed)
    unreal = sum(r["size_sol"] * ((r["last_price"] or r["entry_price"]) / r["entry_price"] - 1) - (r["fee_sol"] or 0)
                 for r in opens if r["entry_price"])
    wins = sum((r["pnl_sol"] or 0) > 0 for r in closed)
    curve, eq = [], 0.0
    for r in sorted(closed, key=lambda r: r["exit_ts"]):
        eq += r["pnl_sol"] or 0
        curve.append([r["exit_ts"], round(eq, 5)])
    recent = [{k: r[k] for k in ("symbol", "mint", "status", "entry_ts", "exit_ts", "ret", "pnl_sol", "exit_reason", "rug",
                                 "last_price", "entry_price", "fill_src")}
              for r in sorted(rows, key=lambda r: -(r["exit_ts"] or r["entry_ts"]))[:12]]
    return {"desk": desk, "trades": len(closed), "open": len(opens), "realized": round(realized, 5),
            "unrealized": round(unreal, 5), "pnl": round(realized + unreal, 5),
            "win_rate": wins / len(closed) if closed else None, "rugs": sum(r["rug"] or 0 for r in closed),
            "mean_ret": _mean([r["ret"] for r in closed if r["ret"] is not None]),
            "equity": DESK_EQUITY + realized + unreal, "curve": curve, "recent": recent}


def _card(conn, r, now):
    r = dict(r)
    for k in ("checks", "metrics", "rules", "params"):
        r[k] = _j(r[k], [] if k in ("checks", "rules") else {})
    r["newbie"] = desk_stats(conn, f"nb-{r['id']}", now)
    if r["stage"] in ("candidate", "retired"):
        r["desk"] = desk_stats(conn, f"pc-{r['id']}", now)
    r["remaining_s"] = max(0.0, (r["expires_ts"] or now) - now) if r["stage"] == "newbie" else 0.0
    if r["stage"] == "candidate":
        ok, why = lab_ready(conn, r)
        r["lab_ready"] = {"ok": ok, "why": why}
    return r


def view_newbies(conn, now=None):
    now = now or time.time()
    ensure(conn)
    rows = conn.execute("SELECT * FROM pipeline_strategies WHERE stage IN ('newbie','awaiting') ORDER BY graduated_ts DESC").fetchall()
    gone = conn.execute("SELECT id, stage, summary, ended_ts, note FROM pipeline_strategies WHERE stage='dropped' "
                        "ORDER BY ended_ts DESC LIMIT 20").fetchall()
    return {"now": now, "lifespan_h": NEWBIE_H, "newbies": [_card(conn, r, now) for r in rows],
            "dropped": [dict(r) for r in gone], "paper_only": PAPER_ONLY}


def view_candidates(conn, now=None):
    now = now or time.time()
    ensure(conn)
    rows = conn.execute("SELECT * FROM pipeline_strategies WHERE stage='candidate' ORDER BY promoted_ts DESC").fetchall()
    old = conn.execute("SELECT * FROM pipeline_strategies WHERE stage='retired' ORDER BY ended_ts DESC LIMIT 20").fetchall()
    return {"now": now, "candidates": [_card(conn, r, now) for r in rows],
            "retired": [_card(conn, r, now) for r in old], "paper_only": PAPER_ONLY}


def view_ladder(conn, now=None):
    """Every strategy on one ladder, for the dashboard's Strategies tab:
    newbie -> awaiting -> candidate -> lab -> (live, on the Migrating tab); plus lab desks from before the ladder and
    the core desks. Stats come from the desk the strategy trades on now (honest = P/L minus measured real-fill cost)."""
    now = now or time.time()
    ensure(conn)
    from . import honest
    try:
        rate = honest.measured_cost()["rate"]
    except Exception:
        rate = 0.0
    live_modes = {}
    try:
        e = db.connect_exec(readonly=True)
        try:
            live_modes = {r[0]: r[1] for r in e.execute("SELECT strategy, mode FROM exec_modes")}
        finally:
            e.close()
    except Exception:
        pass

    def tstats(desk):
        r = conn.execute("SELECT COUNT(*), COALESCE(SUM(pnl_sol), 0), COALESCE(SUM(size_sol), 0), SUM(pnl_sol > 0) "
                         "FROM trades WHERE strategy=? AND status='closed'", (desk,)).fetchone()
        o = conn.execute("SELECT COUNT(*) FROM trades WHERE strategy=? AND status='open'", (desk,)).fetchone()[0]
        return {"trades": r[0], "pnl": r[1], "honest": r[1] - rate * r[2], "wins": r[3] or 0, "open": o}

    def pstats(desk):
        r = conn.execute("SELECT COUNT(*), COALESCE(SUM(pnl_sol), 0), COALESCE(SUM(size_sol), 0), SUM(pnl_sol > 0) "
                         "FROM pipeline_trades WHERE desk=? AND status='closed'", (desk,)).fetchone()
        o = conn.execute("SELECT COUNT(*) FROM pipeline_trades WHERE desk=? AND status='open'", (desk,)).fetchone()[0]
        return {"trades": r[0], "pnl": r[1], "honest": r[1] - rate * r[2], "wins": r[3] or 0, "open": o}

    out, seen = [], set()
    order = {"lab": 0, "candidate": 1, "awaiting": 2, "newbie": 3}
    for r in conn.execute("SELECT * FROM pipeline_strategies WHERE stage IN ('newbie','awaiting','candidate','lab')").fetchall():
        r = dict(r)
        if r["stage"] == "lab" and r.get("lab_id"):
            desk = f"lab-{r['lab_id']}"
            st, seen = tstats(desk), seen | {desk}
            hs = conn.execute("SELECT status FROM hypotheses WHERE id=?", (r["lab_id"],)).fetchone()
            sub = "graduated to full desk" if hs and hs[0] == "graduated" else ("retired" if hs and hs[0] == "retired" else "")
        else:
            desk = desk_name(r["id"], r["stage"])
            st, sub = pstats(desk), ""
        if r["stage"] == "newbie":
            sub = f"{max(0, (r['expires_ts'] or now) - now) / 3600:.1f} h left"
        elif r["stage"] == "awaiting":
            sub = "waiting for your Promote / Drop"
        elif r["stage"] == "candidate":
            ok, why = lab_ready(conn, r)
            sub = ("ready for a lab slot: " if ok else "to reach lab: ") + why
        mode = live_modes.get(desk)
        out.append(dict(st, id=r["id"], name=f"#{r['id']}", desk=desk, stage=r["stage"], detail=sub, summary=r["summary"],
                        mode=mode or "paper", since=r.get("promoted_ts") or r.get("graduated_ts"), rank=order[r["stage"]]))
    for h in conn.execute("SELECT id, base, rules, params, status, live_ts, pipeline_sid FROM hypotheses "
                          "WHERE status IN ('live','graduated') AND pipeline_sid IS NULL").fetchall():
        desk = f"lab-{h['id']}"
        try:
            summ = describe({"base": h["base"], "rules": _j(h["rules"], []), "params": _j(h["params"], {})})
        except Exception:
            summ = ""
        out.append(dict(tstats(desk), id=None, name=desk, desk=desk, stage="lab", mode=live_modes.get(desk) or "paper",
                        detail="older lab desk, joined before the ladder" + (" · graduated to full desk" if h["status"] == "graduated" else ""),
                        summary=summ, since=h["live_ts"], rank=0))
    for (d,) in conn.execute("SELECT DISTINCT strategy FROM trades WHERE strategy NOT LIKE 'lab-%'").fetchall():
        out.append(dict(tstats(d), id=None, name=d, desk=d, stage="core", mode=live_modes.get(d) or "paper",
                        detail="built-in desk", summary="", since=None, rank=-1))
    out.sort(key=lambda x: (x["rank"], -(x["honest"] or 0)))
    return {"now": now, "strategies": out, "lab_slots": config.LAB_SLOTS,
            "lab_live": conn.execute("SELECT COUNT(*) FROM hypotheses WHERE status='live'").fetchone()[0],
            "bar": {"trades": config.LADDER_LAB_MIN_TRADES, "adj": config.LADDER_LAB_MIN_ADJ, "rugs": config.LADDER_LAB_MAX_RUG},
            "honest_rate": rate, "ladder": bool(config.LADDER)}


def view_research(conn, limit=40):
    ensure(conn)
    rows = []
    for r in conn.execute("SELECT * FROM pipeline_research ORDER BY ts DESC, id DESC LIMIT ?", (limit,)).fetchall():
        r = dict(r)
        r["checks"], r["metrics"] = _j(r["checks"], []), _j(r["metrics"], {})
        rows.append(r)
    hc = _j((conn.execute("SELECT value FROM kv WHERE key='pipeline_haircut'").fetchone() or [None])[0], None)
    runs = [dict(x) for x in conn.execute("SELECT ts, tested, passed, took FROM research_runs ORDER BY ts DESC LIMIT 1")]
    tally = {r[0]: r[1] for r in conn.execute(
        "SELECT CASE WHEN graduated=1 THEN 'graduated' WHEN passed=1 THEN 'passed' ELSE 'failed' END, COUNT(*) "
        "FROM pipeline_research WHERE ts > ? GROUP BY 1", (time.time() - 86400,))}
    return {"recent": rows, "haircut": hc, "thresholds": TH, "last_run": runs[0] if runs else None, "tally_24h": tally,
            "blacklist": conn.execute("SELECT COUNT(*) FROM pipeline_blacklist").fetchone()[0],
            "newbie_h": NEWBIE_H, "max_newbies": MAX_NEWBIES}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if config.CRYPTO:
        log.info("graduation pipeline is memecoin-only: nothing to do in crypto mode")
        return
    conn = db.connect()
    ensure(conn)
    conn.commit()
    if a.status:
        for r in conn.execute("SELECT id, stage, summary FROM pipeline_strategies ORDER BY id"):
            print(r["id"], r["stage"], r["summary"])
        print("haircut:", json.dumps(calibrate(conn)))
        return
    d = Desks(conn)

    def stop(*_):
        d.stopped = True
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    log.info("Graduation pipeline paper desks running on %s (paper only). Ctrl+C to stop.", db.DB_PATH)
    d.run()


if __name__ == "__main__":
    main()
