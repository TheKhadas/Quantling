import json
import time
import unittest

from tests.helpers import add_shadow, add_trade, fresh

from bot import deskview


class DeskView(unittest.TestCase):
    def tearDown(self):  # hypotheses isn't wiped by fresh(): don't leak lab-4 into other tests
        conn = fresh()
        conn.execute("DELETE FROM hypotheses")
        conn.commit()

    def test_lab_desk_in_full(self):
        conn = fresh()
        now = time.time()
        conn.execute("DELETE FROM hypotheses")
        conn.execute("INSERT INTO hypotheses(id, ts, source, base, rules, params, status, robust, unseen, trades_in, trades_out, "
                     "found_ts, live_ts, note) VALUES (4,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (now - 9000, "random", None, json.dumps([["liquidity", "<", 25100.0]]),
                      json.dumps({"take_profit": 0.4, "stop_loss": 0.17, "trailing_stop": 0.16, "max_hold_min": 30,
                                  "rules": [["liquidity", "<", 25100.0]]}), "graduated", 1.1, 0.5, 13, 4, now - 9000, now - 8000, "x"))
        for i in range(6):
            add_trade(conn, "lab-4", 0.4 if i % 3 else -0.1, now - 7000 + i * 700, mint=f"L{i}", liq=15000)
        add_shadow(conn, "lab-4", 0.3, now - 3000, mint="SH1", blocked_by="exposure cap")
        add_shadow(conn, "lab-4", -0.9, now - 2000, mint="SH2", blocked_by="exposure cap")
        conn.commit()
        d = deskview.detail(conn, "lab-4", now)
        self.assertIn("liquidity below", d["rule_text"].lower())
        self.assertEqual(d["origin"]["status"], "graduated")
        self.assertEqual(d["stats"]["n"], 6)
        self.assertEqual(len(d["trades"]), 6)
        self.assertEqual(d["trades"][0]["liq"], 15000)
        self.assertAlmostEqual(d["trades"][0]["pool_age_min"], 10.0, places=0)
        self.assertEqual(sum(b["n"] for b in d["distribution"]), 6)
        self.assertEqual(d["equity"][-1][1], d["stats"]["pnl"])
        self.assertLess(d["equity"][-1][2], d["equity"][-1][1])  # real-world fills cost something
        bl = {b["blocked_by"]: b for b in d["blocked"]}
        self.assertEqual((bl["exposure cap"]["n"], bl["exposure cap"]["rugs"]), (2, 1))
        self.assertEqual(d["exits"]["own"]["take_profit"], 0.4)
        self.assertIn("lab-4", deskview.desks(conn))

    def test_built_in_desk(self):
        conn = fresh()
        d = deskview.detail(conn, "momentum_breakout")
        self.assertEqual(d["origin"]["source"], "built-in")
        self.assertIn("take_profit", d["params"])
        self.assertEqual(d["trades"], [])


if __name__ == "__main__":
    unittest.main()
