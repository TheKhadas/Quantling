import json
import time
import unittest

from tests.helpers import fresh

from bot import exits

BASE = {"take_profit": 0.35, "stop_loss": 0.15, "trailing_stop": 0.12, "max_hold_min": 30}


def make_trades(conn, n, path, desk="desk", start=None):
    """n closed trades whose coin follows path(minutes) -> price, with snapshots every 30 s for 4 h."""
    start = start or time.time() - 3 * 86400
    for i in range(n):
        mint = f"T{i}"
        t0 = start + i * 1800
        conn.executemany("INSERT INTO snapshots(mint, ts, price_usd, liquidity_usd) VALUES (?,?,?,?)",
                         [(mint, t0 + k * 30, path(k / 2), 1e6) for k in range(1, 481)])
        conn.execute("INSERT INTO trades(strategy, mint, symbol, status, entry_ts, entry_price, size_sol, exit_ts, pnl_sol) "
                     "VALUES (?,?,?,?,?,?,?,?,?)", (desk, mint, mint, "closed", t0, 1.0, 0.5, t0 + 600, 0.0))


class Simulate(unittest.TestCase):
    def test_take_profit_and_time_exit(self):
        s = {"ts": 0, "entry": 1.0, "size": 0.5, "path": [(m * 60, 1 + m / 100, 1e6) for m in range(1, 241)]}
        r = exits.simulate(dict(BASE, take_profit=0.2, be_arm=0), s)
        self.assertAlmostEqual(r, 0.20, delta=0.02)  # +1%/min: target first
        r2 = exits.simulate(dict(BASE, take_profit=2.0, be_arm=0), s)
        self.assertAlmostEqual(r2, 0.30, delta=0.02)  # then the 30 min time limit

    def test_stop_loss(self):
        s = {"ts": 0, "entry": 1.0, "size": 0.5, "path": [(m * 60, 1 - m / 100, 1e6) for m in range(1, 241)]}
        self.assertAlmostEqual(exits.simulate(BASE, s), -0.15, delta=0.02)


class Learn(unittest.TestCase):
    def setUp(self):
        self.c = fresh()

    def test_falls_back_with_few_trades(self):
        make_trades(self.c, 5, lambda m: 1 + m / 100)
        r = exits.learn(self.c, "desk", BASE)
        self.assertEqual(r["status"], "fallback")
        self.assertIn("keeps its current exits", r["why"])

    def test_learns_wider_target_when_coins_keep_running(self):
        make_trades(self.c, exits.MIN_TRADES + 10, lambda m: 1 + m / 100)  # steady +1%/min for hours
        r = exits.learn(self.c, "desk", BASE)
        self.assertEqual(r["status"], "learned", r["why"])
        self.assertGreater(r["params"]["take_profit"], BASE["take_profit"])
        # moves only part of the way toward the best found (no jumps)
        best = r["best"]["take_profit"]
        self.assertLess(r["params"]["take_profit"], best + 1e-9)
        self.assertGreater(r["test"], r["base_test"])

    def test_keeps_own_exits_when_nothing_beats_them_out_of_sample(self):
        # older trades run up for hours, newer ones spike and crash: what the search learns doesn't hold on unseen trades
        n = exits.MIN_TRADES + 10
        make_trades(self.c, int(n * 0.7), lambda m: 1 + m / 100, start=time.time() - 4 * 86400)
        for i in range(int(n * 0.7), n):
            mint, t0 = f"T{i}", time.time() - 2 * 86400 + i * 1800
            # a quick spike to +36% that the desk's own target catches, then a crash a wider target rides down
            self.c.executemany("INSERT INTO snapshots(mint, ts, price_usd, liquidity_usd) VALUES (?,?,?,?)",
                               [(mint, t0 + k * 30, 1.36 if k < 4 else 0.5, 1e6) for k in range(1, 481)])
            self.c.execute("INSERT INTO trades(strategy, mint, symbol, status, entry_ts, entry_price, size_sol, exit_ts, pnl_sol) "
                           "VALUES (?,?,?,?,?,?,?,?,?)", ("desk", mint, mint, "closed", t0, 1.0, 0.5, t0 + 600, 0.0))
        r = exits.learn(self.c, "desk", BASE)
        self.assertEqual(r["status"], "fallback", r["why"])

    def test_save_load_apply_and_step(self):
        make_trades(self.c, exits.MIN_TRADES + 10, lambda m: 1 + m / 100)
        state = exits.step(self.c, {"desk": dict(BASE, lookback=8)}, {})
        self.assertEqual(state["desk"]["status"], "learned")
        loaded = exits.load(self.c)["desk"]
        self.assertEqual(loaded["params"], state["desk"]["params"])
        p = exits.apply(dict(BASE, lookback=8), loaded)
        self.assertEqual(p["lookback"], 8)  # entry settings untouched
        self.assertEqual(p["take_profit"], loaded["params"]["take_profit"])
        self.assertTrue(self.c.execute("SELECT 1 FROM events WHERE kind='exits'").fetchone())
        # not due again right away
        self.assertIsNone(exits.due(state, ["desk"]))
        self.assertEqual(exits.apply(BASE, {"status": "fallback", "params": None}), BASE)

    def test_trader_uses_learned_exits_for_new_trades(self):
        from bot import trader
        make_trades(self.c, exits.MIN_TRADES + 10, lambda m: 1 + m / 100, desk="volume_spike")
        t = trader.PaperTrader(self.c)
        t.exits = exits.step(self.c, {"volume_spike": dict(BASE)}, {})
        t.versions = {"volume_spike": (None, dict(BASE, lookback=8))}
        t.weights, t.regime, t.http = {}, None, None
        self.c.execute("INSERT OR IGNORE INTO tokens(mint, symbol, status) VALUES ('NEWCOIN', 'NEW', 'passed')")
        import bot.config as config
        old = config.JUPITER_FILLS
        config.JUPITER_FILLS = 0
        try:
            t.live_price = lambda mint, snap: snap["price_usd"]
            tid = t.open("volume_spike", "NEWCOIN", "NEW", {"price_usd": 1.0, "liquidity_usd": 1e6},
                         1.0, {"ev": 0.05, "p": 0.5, "win": 0.2, "loss": 0.1, "cost": 0.01, "news": 0.0, "n": 12.0, "desk_n": 30.0})
        finally:
            config.JUPITER_FILLS = old
        row = self.c.execute("SELECT params, ev, ev_detail FROM trades WHERE id=?", (tid,)).fetchone()
        prm = json.loads(row["params"])
        self.assertEqual(prm["take_profit"], t.exits["volume_spike"]["params"]["take_profit"])
        self.assertAlmostEqual(row["ev"], 0.05)
        self.assertEqual(json.loads(row["ev_detail"])["n"], 12.0)


if __name__ == "__main__":
    unittest.main()
