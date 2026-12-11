"""Strategy audit 2026-12-10: glitch spikes, pulled pools, contradictory exits, lab sizing, paused desks."""
import json
import time
import unittest

from tests.helpers import fresh

from bot import config, exits, strategies
from bot.trader import GLITCH_RET, PaperTrader


def snaps(liqs, t0=1000.0, step=15, price=1.0):
    return [{"ts": t0 + i * step, "price_usd": price, "liquidity_usd": l} for i, l in enumerate(liqs)]


class PoolDead(unittest.TestCase):
    def test_empty_pool_after_real_liquidity(self):
        self.assertTrue(strategies.pool_dead(snaps([30000, 30000, 0, 0, 0, 0])))

    def test_single_zero_is_a_glitch(self):
        self.assertFalse(strategies.pool_dead(snaps([30000, 0])))
        self.assertFalse(strategies.pool_dead(snaps([30000, 0, 25000])))

    def test_missing_readings_never_count(self):
        self.assertFalse(strategies.pool_dead(snaps([30000, None, None, None, None])))

    def test_no_real_liquidity_before(self):
        self.assertFalse(strategies.pool_dead(snaps([0, 0, 0, 0, 0])))


class GlitchFilter(unittest.TestCase):
    def test_pool_switch_spike_is_ignored(self):
        prev = {"price_usd": 1.0, "liquidity_usd": 20000}
        self.assertEqual(strategies.sane_price(prev, {"price_usd": 30000.0, "liquidity_usd": 900000}), 1.0)

    def test_real_pump_passes(self):
        prev = {"price_usd": 1.0, "liquidity_usd": 20000}
        self.assertEqual(strategies.sane_price(prev, {"price_usd": 2.0, "liquidity_usd": 28000}), 2.0)


class Coherent(unittest.TestCase):
    def test_trailing_that_could_never_fire(self):
        p = strategies.coherent({"take_profit": 0.014, "trail_activate": 0.031})
        self.assertEqual(p["trail_activate"], 0.007)

    def test_fine_settings_untouched(self):
        p = {"take_profit": 0.05, "trail_activate": 0.01}
        self.assertEqual(strategies.coherent(p), p)


class ExitReplay(unittest.TestCase):
    def test_spike_does_not_reach_take_profit(self):
        p = {"take_profit": 1.0, "stop_loss": 0.5, "trailing_stop": 0.5, "max_hold_min": 60}
        path = [(1000 + 30 * i, 1.0, 20000) for i in range(1, 5)] + [(1150, 40.0, 900000), (1180, 1.0, 20000)]
        self.assertLess(exits.simulate(p, {"ts": 1000, "entry": 1.0, "size": 0.5, "path": path}), 0.05)

    def test_pulled_pool_is_a_total_loss(self):
        p = {"take_profit": 1.0, "stop_loss": 0.5, "trailing_stop": 0.5, "max_hold_min": 60}
        path = [(1030, 1.0, 20000), (1060, 1.2, 0.0), (1090, 1.2, 0.0), (1120, 1.2, 0.0), (1150, 1.2, 0.0)]
        self.assertEqual(exits.simulate(p, {"ts": 1000, "entry": 1.0, "size": 0.5, "path": path}), -1.0)

    def test_trimmed_mean_drops_the_moonshot(self):
        p = {"take_profit": 5.0, "stop_loss": 0.9, "trailing_stop": 0.9, "max_hold_min": 1}
        flat = [{"ts": 0, "entry": 1.0, "size": 0.01, "path": [(30, 1.0, 1e9), (90, 1.0, 1e9)]} for _ in range(19)]
        moon = {"ts": 0, "entry": 1.0, "size": 0.01, "path": [(30, 1.0, 1e9), (90, 4.0, 1e9)]}
        self.assertLess(exits.mean(p, flat + [moon]), 0.01)


class Trader(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        self.t = PaperTrader(self.conn)
        self.t.weights, self.t.grads = {}, set()

    def test_lab_desk_capped_at_lab_size(self):
        self.t.pf = {"desks": {"lab-9": {"mult": 1.5}}, "brakes": {"mult": 1.0}}
        self.assertEqual(self.t.weight("lab-9"), config.LAB_SIZE)
        self.t.grads = {"lab-9"}
        self.assertEqual(self.t.weight("lab-9"), 1.5)

    def test_shadow_glitch_is_ignored(self):
        now = time.time()
        self.conn.execute("INSERT INTO shadow_trades(strategy, mint, symbol, status, blocked_by, entry_ts, entry_price, "
                          "size, peak_price, last_price, params, features, side) VALUES ('d','M','M','open','x',?,1.0,0.5,"
                          "1.0,1.0,?,'{}','long')", (now - 60, json.dumps({"take_profit": 1.0})))
        row = self.conn.execute("SELECT * FROM shadow_trades").fetchone()
        self.t.shadow_close(row, 1.0 + 2 * GLITCH_RET, 1e9, "take profit")
        r = self.conn.execute("SELECT ret, exit_reason FROM shadow_trades").fetchone()
        self.assertIsNone(r[0])
        self.assertEqual(r[1], "price glitch (ignored)")

    def test_shadow_on_empty_pool_is_a_rug(self):
        now = time.time()
        self.conn.execute("INSERT INTO shadow_trades(strategy, mint, symbol, status, blocked_by, entry_ts, entry_price, "
                          "size, peak_price, last_price, params, features, side) VALUES ('d','M','M','open','x',?,1.0,0.5,"
                          "1.0,1.0,'{}','{}','long')", (now - 60,))
        row = self.conn.execute("SELECT * FROM shadow_trades").fetchone()
        self.t.shadow_close(row, 1.9, 0.0, "liquidity pulled (pool reads empty)")
        self.assertEqual(self.conn.execute("SELECT ret FROM shadow_trades").fetchone()[0], -1.0)

    def test_paused_desks(self):
        self.assertIn("volume_spike", config.PAUSED_DESKS)
        self.assertIn("early_launch", config.PAUSED_DESKS)
        self.assertNotIn("momentum_breakout", config.PAUSED_DESKS)


if __name__ == "__main__":
    unittest.main()
