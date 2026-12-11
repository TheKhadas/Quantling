"""Backtester: replays recorded snapshots through a strategy and reports how it would have done.

Run:  python -m bot.backtest                 (all strategies, all recorded data, current settings)
      python -m bot.backtest --hours 6       (only the last 6 hours)
"""
import argparse
import json
import time

from . import config, db, strategies
from .strategies import (DEFAULTS, best, close_fill, entry_signal, exit_signal, fill_price, lookback, open_fill,
                         partial_frac, partial_signal, sane_price, trade_pnl)

SNAP_COLS = ("ts, price_usd, liquidity_usd, vol_m5, vol_h1, buys_m5, sells_m5, change_m5, change_h1")


def load_history(conn, since, until=None):
    """{mint: [snapshot, ...]} for tokens that passed safety at some point, oldest first."""
    until = until or time.time()
    rows = conn.execute(
        f"SELECT s.mint, {', '.join('s.' + c.strip() for c in SNAP_COLS.split(','))}, t.pair_created_at "
        "FROM snapshots s JOIN tokens t ON t.mint = s.mint "
        "WHERE s.ts >= ? AND s.ts < ? AND t.status IN ('passed', 'traded') ORDER BY s.mint, s.ts",
        (since, until),
    ).fetchall()
    out = {}
    for r in rows:
        out.setdefault(r["mint"], []).append(dict(r))
    return out


def simulate(name, params, history, size_sol=None, cooldown_min=None, allow_entry=None):
    """Replay history through one strategy. Returns metrics and the list of trades.
    allow_entry(ts) -> bool can restrict entries (e.g. only during one market regime)."""
    size = size_sol or config.POSITION_SOL
    cooldown = (cooldown_min if cooldown_min is not None else config.REENTRY_COOLDOWN_MIN) * 60
    trades = []
    for mint, snaps in history.items():
        pos, last_exit, good = None, -1e18, None
        for i, s in enumerate(snaps):
            raw = s
            if good is not None and not config.CRYPTO:  # ignore price spikes the pool's liquidity doesn't back up
                s = dict(s, price_usd=sane_price(good, s))
            if (raw.get("liquidity_usd") or 0) > 0 and s["price_usd"] == raw.get("price_usd"):
                good = raw
            if pos:
                pos["peak_price"] = best(params, pos["peak_price"], s.get("price_usd"))
                reason = exit_signal(params, pos, s)
                if reason or i == len(snaps) - 1:
                    left = size * (1 - pos["sold"])
                    px = close_fill(params, s["price_usd"], left, s.get("liquidity_usd"))
                    pnl = pos["realized"] + trade_pnl(params, left, pos["fill"], px, (s["ts"] - pos["entry_ts"]) / 3600)
                    trades.append({"mint": mint, "entry_ts": pos["entry_ts"], "exit_ts": s["ts"], "ret": pnl / size,
                                   "pnl": pnl, "reason": reason or "end of data", "partial": pos["partial"]})
                    pos, last_exit = None, s["ts"]
                elif partial_signal(params, pos, s.get("price_usd")):  # bank part of the profit, let the rest run
                    part = size * partial_frac(params)
                    px = close_fill(params, s["price_usd"], part, s.get("liquidity_usd"))
                    pos["realized"] += trade_pnl(params, part, pos["fill"], px, (s["ts"] - pos["entry_ts"]) / 3600)
                    pos["sold"], pos["partial"] = partial_frac(params), True
                continue
            if s.get("_mid") or s["ts"] - last_exit < cooldown or (allow_entry and not allow_entry(s["ts"])):
                continue
            if not config.CRYPTO and (s.get("liquidity_usd") or 0) < config.MIN_LIQUIDITY_USD:
                continue  # pool too thin (or no reading) right now
            if entry_signal(name, params, snaps[max(0, i - lookback(name, params)): i + 1]):  # capped lookback
                px = s["price_usd"]
                if not config.CRYPTO and i + 1 < len(snaps) and snaps[i + 1]["ts"] - s["ts"] <= 60 \
                        and (snaps[i + 1].get("price_usd") or 0) > 0:
                    px = sane_price(good, snaps[i + 1])  # live buys happen a few seconds after the signal, at the price then
                fill = open_fill(params, px, size, s.get("liquidity_usd"))
                pos = {"entry_ts": s["ts"], "entry_price": px, "fill": fill, "peak_price": px,
                       "sold": 0.0, "realized": 0.0, "partial": False}
    return metrics(trades), trades


def metrics(trades):
    trades = sorted(trades, key=lambda t: t["exit_ts"])
    pnl = sum(t["pnl"] for t in trades)
    wins = sum(t["pnl"] > 0 for t in trades)
    eq, peak, dd = 0.0, 0.0, 0.0
    for t in trades:
        eq += t["pnl"]
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    n = len(trades)
    # Score used by the optimizer (risk-adjusted, trade-count aware):
    #   average return per trade / spread of returns x sqrt(trades)   (a "system quality" number)
    #   shrunk when there are fewer than 5 trades, minus a drawdown penalty.
    # The spread has a floor so one or two lucky trades cannot produce a high score.
    rets = [t["ret"] for t in trades]
    if n:
        mean = sum(rets) / n
        sd = (sum((r - mean) ** 2 for r in rets) / (n - 1)) ** 0.5 if n > 1 else 0.0
        sqn = mean / max(sd, config.SCORE_SD_FLOOR) * min(n, 25) ** 0.5
        dd_pen = 0.5 * dd / (config.POSITION_SOL * config.SCORE_SD_FLOOR * 5)
        score = sqn * min(1.0, n / 5) - dd_pen
    else:
        score = 0.0
    return {"trades": n, "pnl_sol": round(pnl, 4), "win_rate": round(wins / n, 3) if n else None,
            "max_drawdown_sol": round(dd, 4), "score": round(score, 4)}


def current_versions(conn, regime=None):
    """{strategy: (params_id, params)} in force now. With a regime, that regime's settings win;
    otherwise (or if it has none yet) the general settings; otherwise the defaults (id 0)."""
    out = {}
    for name, d in DEFAULTS.items():
        row = None
        if regime:
            row = conn.execute("SELECT id, params FROM params_history WHERE strategy=? AND promoted=1 AND regime=? "
                               "ORDER BY ts DESC LIMIT 1", (name, regime)).fetchone()
        if not row:
            row = conn.execute("SELECT id, params FROM params_history WHERE strategy=? AND promoted=1 AND regime IS NULL "
                               "ORDER BY ts DESC LIMIT 1", (name,)).fetchone()
        p = dict(d)
        if row:
            p.update(json.loads(row["params"]))
        out[name] = (row["id"] if row else 0, strategies.coherent(p))
    return out


def current_params(conn, regime=None):
    return {k: v[1] for k, v in current_versions(conn, regime).items()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=0, help="only use the last N hours (0 = everything)")
    args = ap.parse_args()
    conn = db.connect()
    since = time.time() - args.hours * 3600 if args.hours else 0
    hist = load_history(conn, since)
    print(f"{len(hist)} tokens, {sum(len(v) for v in hist.values())} snapshots")
    for name, p in current_params(conn).items():
        m, _ = simulate(name, p, hist)
        print(f"{name:20s} {m}")


if __name__ == "__main__":
    main()
