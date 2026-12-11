import time
import unittest
from unittest import mock

from tests.helpers import fresh
from bot import config, rugguard, trader


def make():
    t = trader.PaperTrader.__new__(trader.PaperTrader)
    t.conn, t.http, t.news_logged = fresh(), None, {}
    t.dex_of = lambda mint: "pumpswap"
    t.venues, t.oldpool, t.rugguard = {}, {}, {}
    return t


class RugGate(unittest.TestCase):
    def test_venue_guard(self):
        t = make(); t.venues = {"pumpswap": {"on": True}}
        self.assertEqual(t.rug_gate("x", "M", "S", {}, time.time())["block"], "risky venue")

    def test_old_pool(self):
        t = make(); t.oldpool = {"on": True}
        snap = {"pair_created_at": time.time() - (config.OLD_POOL_MIN + 5) * 60}
        self.assertEqual(t.rug_gate("x", "M", "S", snap, time.time())["block"], "old pool")

    def test_rugcheck_block_and_shrink(self):
        t = make()
        with mock.patch.object(config, "RUG_GUARD", 1), mock.patch.object(config, "CRYPTO", 0):
            with mock.patch.object(rugguard, "check", return_value=("block", 1.0, "few holders", "why", None)):
                self.assertEqual(t.rug_gate("x", "M", "S", {}, time.time())["block"], rugguard.PREFIX + "few holders")
            with mock.patch.object(rugguard, "check", return_value=("shrink", 0.5, "r", "why", None)):
                g = t.rug_gate("x", "M", "S", {}, time.time())
                self.assertIsNone(g["block"]); self.assertEqual(g["mult"], 0.5); self.assertEqual(g["act"], "shrink")
            with mock.patch.object(rugguard, "check", return_value=(None, 1.0, None, "", None)):
                self.assertEqual(t.rug_gate("x", "M", "S", {}, time.time()), {"block": None, "act": None, "mult": 1.0})


if __name__ == "__main__":
    unittest.main()
