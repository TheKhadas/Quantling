"""Demo mode: fills the database with simulated bot activity so the dashboard
can be seen working before the real collector, strategies and optimizer exist.

Run:  python -m bot.demo          (Ctrl+C to stop)
      python -m bot.demo --reset  (wipe demo data first)

Nothing here touches the network or any wallet. Every number is made up.
"""
import argparse
import json
import random
import string
import time

from . import db

STRATEGIES = {
    "volume_spike": {"min_volume_mult": 4.0, "take_profit": 0.35, "stop_loss": 0.15, "max_hold_min": 20},
    "momentum_breakout": {"lookback_min": 10, "breakout_pct": 0.12, "take_profit": 0.5, "stop_loss": 0.2},
    "early_launch": {"max_age_min": 15, "min_liquidity": 8000, "take_profit": 0.8, "stop_loss": 0.3},
}
START_EQUITY = 10.0  # paper SOL per strategy
POSITION_SOL = 0.5
SOURCES = ["DexScreener", "GeckoTerminal", "pump.fun"]
REJECT_REASONS = [
    "mint authority still enabled",
    "freeze authority enabled",
    "liquidity below minimum",
    "top 10 holders own > 60%",
    "LP not burned",
    "honeypot check failed",
]
WORDS = ["PEPE", "DOGE", "CAT", "MOON", "WIF", "BONK", "FROG", "APE", "SHIB", "GIGA", "CHAD", "MEW", "POPCAT", "TURBO"]


def rand_mint():
    return "".join(random.choices(string.ascii_letters + string.digits, k=44))


def rand_symbol():
    return random.choice(WORDS) + random.choice(["", "2", "AI", "INU", "X", "SOL", "COIN"])


class Demo:
    def __init__(self, conn):
        self.conn = conn
        self.equity = {s: START_EQUITY for s in STRATEGIES}
        self.params = {s: dict(p) for s, p in STRATEGIES.items()}
        self.last_opt = time.time()
        db.beat(conn, "optimizer", "ok", "idle, first run in 60s")
        for s, p in self.params.items():
            row = conn.execute(
                "SELECT params FROM params_history WHERE strategy=? AND promoted=1 ORDER BY ts DESC LIMIT 1", (s,)
            ).fetchone()
            if row:
                self.params[s] = json.loads(row["params"])
            else:
                db.save_params(conn, s, p, 0.0, 0.0, True)  # starting settings
        self.restore()

    def restore(self):
        for s in STRATEGIES:
            row = self.conn.execute(
                "SELECT equity_sol FROM equity WHERE strategy=? ORDER BY ts DESC LIMIT 1", (s,)
            ).fetchone()
            if row:
                self.equity[s] = row["equity_sol"]

    # --- pipeline stages -------------------------------------------------
    def discover(self):
        src = random.choice(SOURCES)
        mint, sym = rand_mint(), rand_symbol()
        now = time.time()
        price = 10 ** random.uniform(-7, -3)
        liq = random.uniform(2000, 120000)
        vol = liq * random.uniform(0.05, 3)
        db.beat(self.conn, "sources", "ok", f"polling {', '.join(SOURCES)}")
        db.log_event(self.conn, "sources", "fetch", f"{src} returned new pair {sym}", mint)
        self.conn.execute(
            "INSERT INTO tokens(mint, symbol, name, source, first_seen, last_update, price, liquidity_usd, "
            "volume_5m_usd, market_cap_usd, status) VALUES (?,?,?,?,?,?,?,?,?,?, 'new')",
            (mint, sym, sym, src, now, now, price, liq, vol, price * 1e9),
        )
        db.beat(self.conn, "collector", "ok", f"tracking {self.count_tokens()} tokens")
        db.log_event(self.conn, "collector", "store", f"Stored {sym} (liq ${liq:,.0f}, vol5m ${vol:,.0f})", mint)
        return mint, sym, liq

    def filter(self, mint, sym, liq):
        flags = []
        if liq < 10000:
            flags.append("liquidity below minimum")
        elif random.random() < 0.45:
            flags.append(random.choice([r for r in REJECT_REASONS if "liquidity" not in r]))
        status = "rejected" if flags else "passed"
        self.conn.execute(
            "UPDATE tokens SET status=?, rug_flags=? WHERE mint=?", (status, json.dumps(flags), mint)
        )
        db.beat(self.conn, "filter", "ok", "6 safety checks active")
        if flags:
            db.log_event(self.conn, "filter", "reject", f"Rejected {sym}: {flags[0]}", mint)
        else:
            db.log_event(self.conn, "filter", "pass", f"{sym} passed all safety checks", mint)
        return not flags

    def maybe_enter(self, mint, sym):
        strat = random.choice(list(STRATEGIES))
        db.beat(self.conn, "strategy", "ok", f"{len(STRATEGIES)} strategies evaluating")
        if random.random() < 0.45:
            db.log_event(self.conn, "strategy", "signal", f"{strat} -> BUY signal on {sym}", mint)
            price = self.conn.execute("SELECT price FROM tokens WHERE mint=?", (mint,)).fetchone()["price"]
            self.conn.execute(
                "INSERT INTO trades(strategy, mint, symbol, status, entry_ts, entry_price, size_sol, last_price) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (strat, mint, sym, "open", time.time(), price, POSITION_SOL, price),
            )
            self.conn.execute("UPDATE tokens SET status='traded' WHERE mint=?", (mint,))
            db.beat(self.conn, "wallet", "ok", "paper wallet")
            db.log_event(self.conn, "wallet", "open", f"Paper BUY {POSITION_SOL} SOL of {sym} ({strat})", mint)
        else:
            db.log_event(self.conn, "strategy", "skip", f"{strat} saw {sym}, no setup yet", mint)

    def update_positions(self):
        rows = self.conn.execute("SELECT * FROM trades WHERE status='open'").fetchall()
        for t in rows:
            p = self.params[t["strategy"]]
            last = t["last_price"] * (1 + random.gauss(0.004, 0.06))
            ret = last / t["entry_price"] - 1
            age_min = (time.time() - t["entry_ts"]) / 60
            reason = None
            if ret >= p["take_profit"]:
                reason = "take profit"
            elif ret <= -p["stop_loss"]:
                reason = "stop loss"
            elif age_min > p.get("max_hold_min", 15) / 5:  # sped up for the demo
                reason = "time exit"
            if reason:
                fee = 0.01  # ~1% round-trip fees + slippage
                pnl = t["size_sol"] * (ret - fee)
                self.conn.execute(
                    "UPDATE trades SET status='closed', exit_ts=?, exit_price=?, pnl_sol=?, exit_reason=?, last_price=? "
                    "WHERE id=?",
                    (time.time(), last, pnl, reason, last, t["id"]),
                )
                self.equity[t["strategy"]] += pnl
                db.log_event(
                    self.conn, "wallet", "close",
                    f"Paper SELL {t['symbol']} ({reason}) {'+' if pnl >= 0 else ''}{pnl:.3f} SOL", t["mint"],
                )
            else:
                self.conn.execute("UPDATE trades SET last_price=? WHERE id=?", (last, t["id"]))
        now = time.time()
        for s, e in self.equity.items():
            self.conn.execute("INSERT INTO equity(ts, strategy, equity_sol) VALUES (?,?,?)", (now, s, e))

    def optimize(self):
        db.beat(self.conn, "optimizer", "running", "retuning strategies")
        db.log_event(self.conn, "optimizer", "start", "Retuning all strategies on the last hour of data")
        for s, p in self.params.items():
            cand = {k: round(v * random.uniform(0.85, 1.15), 3) if isinstance(v, float) else v for k, v in p.items()}
            train, test = random.uniform(-0.2, 1.2), random.uniform(-0.4, 0.9)
            promoted = test > 0.3
            db.save_params(self.conn, s, cand, round(train, 3), round(test, 3), promoted)
            if promoted:
                self.params[s] = cand
                db.log_event(self.conn, "optimizer", "promote", f"{s}: new settings promoted (test score {test:.2f})")
            else:
                db.log_event(self.conn, "optimizer", "keep", f"{s}: kept old settings (test score {test:.2f} too low)")
        db.beat(self.conn, "optimizer", "ok", "idle, next run in 60s")

    def count_tokens(self):
        return self.conn.execute("SELECT COUNT(*) c FROM tokens").fetchone()["c"]

    def step(self):
        if random.random() < 0.7:
            mint, sym, liq = self.discover()
            if self.filter(mint, sym, liq):
                self.maybe_enter(mint, sym)
        self.update_positions()
        if time.time() - self.last_opt > 60:
            self.optimize()
            self.last_opt = time.time()
        self.conn.commit()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", action="store_true", help="delete the database before starting")
    ap.add_argument("--interval", type=float, default=1.5, help="seconds between simulated ticks")
    args = ap.parse_args()
    if args.reset and db.DB_PATH.exists():
        db.DB_PATH.unlink()
    conn = db.connect()
    demo = Demo(conn)
    print(f"Demo running, writing to {db.DB_PATH}. Ctrl+C to stop.")
    try:
        while True:
            demo.step()
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
