"""Lab desks with no paper trades after RETIRE_ZERO_TRADE_H hours are retired (archived, restorable)."""
import time
import unittest
from unittest import mock

from tests.helpers import fresh

from bot import config, research


class ZeroTradeRetire(unittest.TestCase):
    def setUp(self):
        self.c = fresh()
        self.c.execute("DELETE FROM hypotheses")
        self.now = time.time()
        H = 3600
        for hid, age in ((1, 13 * H), (2, 13 * H), (3, 5 * H), (4, 13 * H)):
            self.c.execute("INSERT INTO hypotheses(id, base, rules, params, status, live_ts) VALUES (?, 'x', '[]', '{}', 'live', ?)",
                           (hid, self.now - age))
        for i in range(26):  # lab-2: 26 trades, above the 25 maximum
            self.c.execute("INSERT INTO trades(strategy, mint, symbol, status, entry_ts, size_sol) VALUES ('lab-2','M','M','closed',?,0.1)",
                           (self.now - H,))
        for hid, age in ((5, 13 * H), (6, 13 * H)):  # lab-5: 2 losing trades = too few; lab-6: few but in profit
            self.c.execute("INSERT INTO hypotheses(id, base, rules, params, status, live_ts) VALUES (?, 'x', '[]', '{}', 'live', ?)",
                           (hid, self.now - age))
        for i in range(2):
            self.c.execute("INSERT INTO trades(strategy, mint, symbol, status, entry_ts, size_sol, pnl_sol) VALUES ('lab-5','M','M','closed',?,0.1,-0.01)",
                           (self.now - H,))
        self.c.execute("INSERT INTO trades(strategy, mint, symbol, status, entry_ts, size_sol, pnl_sol) VALUES ('lab-6','M','M','closed',?,0.1,0.02)",
                       (self.now - H,))
        self.c.commit()
        self.p = mock.patch.object(research, "_exec_protected", return_value={"lab-4"})  # lab-4 is in dryrun
        self.p.start()
        self.addCleanup(self.p.stop)

    def test_only_old_idle_unprotected_desks_retire_and_restore_works(self):
        with mock.patch.object(config, "RETIRE_ZERO_TRADE_H", 12.0), mock.patch.object(config, "RETIRE_MAX_TRADES", 25):
            done = research.retire_zero_trade(self.c, self.now, push=False)
        self.assertEqual(sorted(d["name"] for d in done), ["lab-1", "lab-5"])  # lab-2 trades enough, 3 young, 4 protected, 6 in profit
        st = dict(self.c.execute("SELECT id, status FROM hypotheses").fetchall())
        self.assertEqual(st, {1: "retired", 2: "live", 3: "live", 4: "live", 5: "retired", 6: "live"})
        self.assertIn("too few trades", self.c.execute("SELECT note FROM hypotheses WHERE id=5").fetchone()[0])
        self.assertIn("no trades", self.c.execute("SELECT note FROM hypotheses WHERE id=1").fetchone()[0])
        research.restore(self.c, 1)
        self.assertEqual(self.c.execute("SELECT status FROM hypotheses WHERE id=1").fetchone()[0], "live")
        with mock.patch.object(config, "RETIRE_ZERO_TRADE_H", 12.0):  # restored: a fresh window, not retired again at once
            self.assertEqual(research.zero_trade_candidates(self.c, time.time()), [])

    def test_unknown_exec_modes_retire_nothing(self):
        with mock.patch.object(research, "_exec_protected", return_value=None):
            self.assertEqual(research.zero_trade_candidates(self.c, self.now), [])


if __name__ == "__main__":
    unittest.main()
