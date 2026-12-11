"""Portfolio manager: size every desk by its own track record, and protect the account as a whole.

Tiers (from the desk's last 20 results: real trades plus shadow trades it made while sidelined):
  (judged on money made per unit bet over those results, not the average %: a tiny bet's +80% can't hide a big loss)
  new        fewer than PF_MIN_TRADES results        x0.25  (prove it cheaply; sidelined after 5 if down 5%+ of its bets)
  proven     average return > 0 and consistency 60+  x1.5   (money goes where it is earned)
  steady     everything in between                   x0.75
  sidelined  average return <= PF_LOSING             x0     (shadow trades only, comes back when those recover)
             also: losing money with consistency under 20 (crypto 35: its moves are smaller)
Account brakes, on top of the tier:
  drawdown   account more than PF_DD_UNITS position sizes below its high      -> half size
  profit lock  today was up PF_LOCK_UNITS sizes and has given back half      -> half size

Walk-forward test on past trades (only information known at each entry): memecoins -0.84 SOL actual vs +1.33 SOL,
(+1.65 SOL with the stricter losing-desk filter added later), deepest drawdown 2.16 -> 0.56 SOL, profitable in both halves of the period. Crypto losses fell from -23.3 to -3.3 USDT.
"""
import json
import time

from . import config, db, risk
from .consistency import measure

N = 20
MIN_TRADES = int(config._f("PF_MIN_TRADES", 10))
LOSING = config._f("PF_LOSING", -0.02)
WEAK = config._f("PF_WEAK", 35 if config.CRYPTO else 20)  # also sideline: losing money and consistency under this
FAST_N = int(config._f("PF_FAST_N", 5))      # a new desk with this many results...
FAST_LOSS = config._f("PF_FAST_LOSS", -0.05)  # ...that has lost this share of what it bet is sidelined early
MULT = {"new": config._f("PF_NEW", 0.25), "proven": config._f("PF_PROVEN", 1.5),
        "steady": config._f("PF_STEADY", 0.75), "sidelined": 0.0}
DD_UNITS = config._f("PF_DD_UNITS", 4)
LOCK_UNITS = config._f("PF_LOCK_UNITS", 2)
SIDELINED = "sidelined"  # shadow_trades.blocked_by for a sidelined desk's skipped buys


def record(conn, name):
    """The desk's last N results, oldest first: [(exit_ts, pnl, size, ret, shadow)]."""
    real = conn.execute("SELECT exit_ts, pnl_sol, size_sol FROM trades WHERE strategy=? AND status='closed' AND size_sol>0 "
                        "ORDER BY exit_ts DESC LIMIT ?", (name, N)).fetchall()
    sh = conn.execute("SELECT exit_ts, ret, size FROM shadow_trades WHERE strategy=? AND blocked_by=? AND status='closed' "
                      "AND ret IS NOT NULL ORDER BY exit_ts DESC LIMIT ?", (name, SIDELINED, N)).fetchall()
    out = [(r[0], r[1], r[2], r[1] / r[2], 0) for r in real] + \
          [(r[0], r[1] * (r[2] or config.POSITION_SOL), r[2] or config.POSITION_SOL, r[1], 1) for r in sh]
    return sorted(out)[-N:]


def tier(conn, name):
    rec = record(conn, name)
    n = len(rec)
    bet = sum(r[2] for r in rec)
    avg = sum(r[1] for r in rec) / bet if bet else 0.0  # money made per unit bet (a tiny bet's +80% can't hide a big loss)
    if FAST_N <= n < MIN_TRADES and avg <= FAST_LOSS:
        return {"tier": "sidelined", "mult": 0.0, "n": n, "avg": round(avg, 4), "score": None,
                "why": f"lost {100 * -avg:.1f}% of what it bet in its first {n} trades"}
    if n < MIN_TRADES:
        return {"tier": "new", "mult": MULT["new"], "n": n, "avg": None, "score": None,
                "why": f"{n} of {MIN_TRADES} results so far"}
    m = measure([(r[0], r[1], r[2]) for r in rec])
    sc = m["score"] or 0
    if avg <= LOSING or (WEAK and avg < 0 and sc < WEAK):
        t, why = "sidelined", f"made {100 * avg:+.1f}% of what it bet over its last {n} trades, consistency {sc:.0f}"
    elif avg > 0 and sc >= 60:
        t, why = "proven", f"made {100 * avg:+.1f}% of what it bet, consistency {sc:.0f}"
    else:
        t, why = "steady", f"made {100 * avg:+.1f}% of what it bet, consistency {sc:.0f}"
    return {"tier": t, "mult": MULT[t], "n": n, "avg": round(avg, 4), "score": round(sc), "why": why}


def brakes(conn, now=None):
    """Account-level size multiplier: drawdown from the high-water mark, and the daily profit lock."""
    now = now or time.time()
    unit = config.POSITION_SOL
    run = hwm = 0.0
    for (p,) in conn.execute("SELECT pnl_sol FROM trades WHERE status='closed' AND size_sol>0 ORDER BY exit_ts"):
        run += p or 0
        hwm = max(hwm, run)
    dd = hwm - run
    t0 = risk.day_start(now)
    day = peak = 0.0
    for (p,) in conn.execute("SELECT pnl_sol FROM trades WHERE status='closed' AND exit_ts>=? ORDER BY exit_ts", (t0,)):
        day += p or 0
        peak = max(peak, day)
    mult, why = 1.0, []
    if DD_UNITS and dd > DD_UNITS * unit:
        mult *= 0.5
        why.append(f"account {dd:.{2 if config.CRYPTO else 3}f} {config.UNIT} below its high: half size")
    if LOCK_UNITS and peak > LOCK_UNITS * unit and day < peak / 2:
        mult *= 0.5
        why.append(f"gave back half of today's +{peak:.{2 if config.CRYPTO else 3}f} {config.UNIT}: half size to lock the rest")
    return {"mult": mult, "equity": round(run, 4), "high": round(hwm, 4), "drawdown": round(dd, 4),
            "day": round(day, 4), "day_peak": round(peak, 4), "why": "; ".join(why) or None}


def refresh(conn, names, prev=None):
    """Recompute every desk's tier and the brakes, log changes, store in kv 'portfolio'. Only the trader calls this."""
    prev = prev or {}
    desks = {n: tier(conn, n) for n in names}
    b = brakes(conn)
    for n, d in desks.items():
        old = (prev.get("desks") or {}).get(n, {}).get("tier")
        if old and old != d["tier"]:
            db.log_event(conn, "strategy", "tier", f"{n}: {old} -> {d['tier']} (size ×{d['mult']:g}): {d['why']}")
    if (prev.get("brakes") or {}).get("why") != b["why"] and prev:
        db.log_event(conn, "strategy", "tier", f"portfolio brake: {b['why']}" if b["why"] else "portfolio brakes off: full size")
    state = {"ts": time.time(), "desks": desks, "brakes": b}
    fresh = not conn.in_transaction
    conn.execute("INSERT INTO kv(key, value) VALUES ('portfolio', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (json.dumps(state),))
    if fresh:
        conn.commit()  # don't hold the write lock through the rest of the trader step
    return state


def load(conn):
    row = conn.execute("SELECT value FROM kv WHERE key='portfolio'").fetchone()
    return json.loads(row[0]) if row else {}
