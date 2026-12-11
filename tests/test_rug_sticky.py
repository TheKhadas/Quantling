"""Sticky rug-check block: a coin that fails the rug check stays blocked for every desk for RUG_BLOCK_STICKY_MIN."""
import time
import unittest

from tests.helpers import fresh

from bot import config, rugguard


class Sticky(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        rugguard.ensure(self.conn)
        self.conn.execute("DELETE FROM rug_blocks")
        self.conn.commit()
        rugguard._cache.clear()
        self._report = rugguard.report

    def tearDown(self):
        rugguard.report = self._report

    def facts(self, holders):
        return {"lp_locked_pct": 100.0, "holders": holders, "top1": 2.0, "top10": 6.0, "rugged": False, "mint_auth": False,
                "freeze_auth": False, "fee": 0, "creator_pct": 0.0, "creator_launches": 0, "insiders": 0, "lp_providers": 3,
                "score": 10, "risks": []}

    def test_fail_then_pass_stays_blocked_for_every_desk(self):
        c = self.conn
        rugguard.report = lambda http, mint, ttl=90: self.facts(37)
        act, _, rule, why, _ = rugguard.check(c, None, "lab-4", "RUM", {})
        self.assertEqual((act, rule), ("block", "few holders"))
        rugguard.report = lambda http, mint, ttl=90: self.facts(104)  # now it would pass
        act, _, rule, why, _ = rugguard.check(c, None, "lab-4", "RUM", {})
        self.assertEqual((act, rule), ("block", rugguard.STICKY))
        act, _, rule, _, _ = rugguard.check(c, None, "momentum_breakout", "RUM", {})
        self.assertEqual((act, rule), ("block", rugguard.STICKY))
        self.assertEqual(c.execute("SELECT attempts FROM rug_blocks WHERE mint='RUM'").fetchone()[0], 2)
        # logged once, not once per attempt
        self.assertEqual(c.execute("SELECT COUNT(*) FROM events WHERE mint='RUM' AND message LIKE 'rug check blocked%'").fetchone()[0], 1)
        self.assertEqual(rugguard.check(c, None, "lab-4", "OTHER", {})[0], "ok")  # other coins unaffected

    def test_block_expires(self):
        c = self.conn
        rugguard.report = lambda http, mint, ttl=90: self.facts(37)
        rugguard.check(c, None, "lab-4", "EXP", {})
        c.execute("UPDATE rug_blocks SET until=? WHERE mint='EXP'", (time.time() - 1,))
        rugguard.report = lambda http, mint, ttl=90: self.facts(150)
        self.assertEqual(rugguard.check(c, None, "lab-4", "EXP", {})[0], "ok")
        self.assertIsNone(rugguard.sticky(c, "EXP"))

    def test_duration_from_config(self):
        c = self.conn
        rugguard.report = lambda http, mint, ttl=90: self.facts(37)
        t0 = time.time()
        rugguard.check(c, None, "lab-4", "DUR", {})
        b = rugguard.sticky(c, "DUR")
        self.assertAlmostEqual(b["until"] - b["ts"], config.RUG_BLOCK_STICKY_MIN * 60, delta=1)
        self.assertGreaterEqual(b["ts"], t0 - 1)


if __name__ == "__main__":
    unittest.main()
