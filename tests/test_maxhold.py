"""The hard max-hold cap: paper exits and the live/dryrun watcher sell once a position is MAX_HOLD_MIN_HARD old."""
import time
import unittest
from unittest import mock

from tests.helpers import fresh  # noqa: F401

from bot import config, strategies, watch


class MaxHold(unittest.TestCase):
    def test_cap_limits_strategy_hold_and_paper_exit(self):
        with mock.patch.object(config, "MAX_HOLD_MIN_HARD", 8.0):
            self.assertEqual(strategies.max_hold({"max_hold_min": 45}), 8.0)
            self.assertEqual(strategies.max_hold({"max_hold_min": 5}), 5)
            p = {"take_profit": 5, "stop_loss": 0.9, "trailing_stop": 0.9, "max_hold_min": 45}
            pos = {"entry_ts": 0, "entry_price": 1.0, "peak_price": 1.0}
            self.assertIsNone(strategies.exit_signal(p, pos, {"ts": 7 * 60, "price_usd": 1.0, "liquidity_usd": 50000}))
            self.assertEqual(strategies.exit_signal(p, pos, {"ts": 8 * 60, "price_usd": 1.0, "liquidity_usd": 50000}),
                             "max hold 8 min")
        with mock.patch.object(config, "MAX_HOLD_MIN_HARD", 0.0):
            self.assertEqual(strategies.max_hold({"max_hold_min": 45}), 45)

    def test_watcher_sells_at_cap_without_quoting(self):
        quote = mock.Mock()
        with mock.patch.object(config, "MAX_HOLD_MIN_HARD", 8.0):
            trig, _ = watch.exit_trigger(None, {"mint": "M"}, 0.05, "1", quote, time.time() - 8 * 60 - 1)
        self.assertEqual(trig, "max hold 8 min")
        quote.assert_not_called()


if __name__ == "__main__":
    unittest.main()
