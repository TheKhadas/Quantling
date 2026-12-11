import time
import unittest

from tests.helpers import fresh
from bot import concentration, pipeline


def buy(c, desk, mint, sym, size=1.0, ts=None, table="pipeline_trades"):
    if table == "trades":
        c.execute("INSERT INTO trades(strategy, mint, symbol, status, entry_ts, entry_price, size_sol, last_price) "
                  "VALUES (?,?,?,'open',?,1,?,1)", (desk, mint, sym, ts or time.time(), size))
    else:
        c.execute("INSERT INTO pipeline_trades(sid, desk, stage, mint, symbol, status, entry_ts, entry_price, size_sol, last_price) "
                  "VALUES (1,?,'newbie',?,?,'open',?,1,?,1)", (desk, mint, sym, ts or time.time(), size))


class Caps(unittest.TestCase):
    def setUp(self):
        self.c = fresh()
        pipeline.ensure(self.c)
        for t in ("trades", "pipeline_trades"):
            self.c.execute(f"DELETE FROM {t}")
        self.on = concentration.ON
        concentration.ON = 1
        self.addCleanup(setattr, concentration, "ON", self.on)

    def test_same_mint_capped_across_tables(self):
        now = time.time()
        self.assertIsNone(concentration.check(self.c, "M1", "Punch", 0.5, now))
        buy(self.c, "nb-2", "M1", "Punch", 0.5)
        buy(self.c, "lab-4", "M1", "Punch", 0.25, table="trades")
        self.assertIn("token cap", concentration.check(self.c, "M1", "Punch", 0.5, now))

    def test_mint_sol_cap(self):
        buy(self.c, "nb-2", "M1", "X", 1.0)
        self.assertIn("token cap", concentration.check(self.c, "M1", "X", 1.0, time.time()))

    def test_copycat_names(self):
        now = time.time()
        buy(self.c, "nb-2", "A", "Punch", 0.5)
        buy(self.c, "nb-3", "B", "PUNCH", 0.5)
        why = concentration.check(self.c, "C", "punch", 0.5, now)
        self.assertIn("copycat cap", why)
        self.assertIsNone(concentration.check(self.c, "D", "Other", 0.5, now))

    def test_copycat_window_expires(self):
        old = time.time() - 7200
        c = self.c
        c.execute("INSERT INTO pipeline_trades(sid, desk, stage, mint, symbol, status, entry_ts, entry_price, size_sol, last_price) "
                  "VALUES (1,'nb-2','newbie','A','Punch','closed',?,1,1,1)", (old,))
        c.execute("INSERT INTO pipeline_trades(sid, desk, stage, mint, symbol, status, entry_ts, entry_price, size_sol, last_price) "
                  "VALUES (1,'nb-3','newbie','B','Punch','closed',?,1,1,1)", (old,))
        self.assertIsNone(concentration.check(c, "C", "Punch", 0.5, time.time()))


if __name__ == "__main__":
    unittest.main()
