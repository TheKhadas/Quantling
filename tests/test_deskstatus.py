import unittest
from unittest import mock

from tests.helpers import fresh
from bot import config, control, deskstatus


class DeskStatus(unittest.TestCase):
    def setUp(self):
        self.c = fresh()

    def test_trading_desk_is_free(self):
        self.assertIsNone(deskstatus.status(self.c, "lab-77", {"desks": {}}, {}))

    def test_sidelined_blocks(self):
        pf = {"desks": {"lab-4": {"tier": "sidelined", "why": "losing"}}}
        with mock.patch.object(config, "PORTFOLIO", 1):
            self.assertEqual(deskstatus.status(self.c, "lab-4", pf, {})[0], "sidelined")

    def test_bench_retired_by_default(self):
        with mock.patch.object(deskstatus, "BENCH", 0):
            self.assertIsNone(deskstatus.status(self.c, "momentum_breakout", {"desks": {}}, {"momentum_breakout": {}}))
        with mock.patch.object(deskstatus, "BENCH", 1):
            self.assertEqual(deskstatus.status(self.c, "momentum_breakout", {"desks": {}}, {"momentum_breakout": {}})[0], "desk benched")

    def test_manual_pauses_win(self):
        with mock.patch.object(config, "PAUSED_DESKS", {"early_launch"}):
            self.assertEqual(deskstatus.status(self.c, "early_launch", {}, {})[0], "desk paused")
        with mock.patch.object(control, "paused", lambda c, d: True):
            self.assertEqual(deskstatus.status(self.c, "lab-77", {}, {})[0], "paused in control centre")


if __name__ == "__main__":
    unittest.main()
