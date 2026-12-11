"""A take-profit fired by a price spike on a drained pool is booked as a rug, not a profit."""
import json
import time
import unittest

from tests.helpers import fresh

from bot import trader


class RugSpike(unittest.TestCase):
    def setUp(self):
        self.c = fresh()
        self.t = trader.PaperTrader.__new__(trader.PaperTrader)
        self.t.conn = self.c

    def trade(self, out_sol):
        self.c.execute("INSERT INTO trades(strategy, mint, symbol, status, entry_ts, entry_price, size_sol, qty_raw, params, side) "
                       "VALUES ('lab-4','RUGM','RUG','open',?,1.0,0.5,'1000',?,'long')", (time.time() - 60, json.dumps({})))
        self.t.jup = lambda mint, side, qty, model, liq: {"out": out_sol * 1e9, "cost": 0.95}
        return self.c.execute("SELECT * FROM trades ORDER BY id DESC LIMIT 1").fetchone()

    def test_spike_take_profit_on_drained_pool_is_a_rug(self):
        t = self.trade(0.0002)  # the real sell of the coins fetches almost nothing
        self.t.close(t, 250000.0, "take profit", 3.0)
        r = self.c.execute("SELECT exit_reason, last_price, pnl_sol FROM trades WHERE id=?", (t["id"],)).fetchone()
        self.assertEqual(r[0], trader.RUG_SPIKE)
        self.assertLess(r[1], 1.0)  # the junk spike price is not kept
        self.assertLess(r[2], -0.49)

    def test_real_take_profit_stays(self):
        t = self.trade(0.8)
        self.t.close(t, 1.6, "take profit", 50000.0)
        self.assertEqual(self.c.execute("SELECT exit_reason FROM trades WHERE id=?", (t["id"],)).fetchone()[0], "take profit")

    def test_relabel_past(self):
        self.c.execute("INSERT INTO trades(strategy, mint, symbol, status, entry_ts, entry_price, size_sol, exit_price, pnl_sol, "
                       "exit_reason, side) VALUES ('lab-4','OLD','OLD','closed',1,1.0,0.5,0.001,-0.5,'take profit','long')")
        self.assertEqual(trader.relabel_spike_rugs(self.c), 1)


if __name__ == "__main__":
    unittest.main()
