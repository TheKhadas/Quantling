import time
import unittest

from tests.helpers import add_trade, fresh

from bot import leaderboard


def trades(n, ret, size=0.5, start=None, liq=60000.0, reason="take profit", spacing=1800):
    start = start or time.time() - n * spacing - 60
    return [{"id": i, "mint": f"M{i}", "entry_ts": start + i * spacing, "exit_ts": start + i * spacing + 600, "entry_price": 1.0,
             "size_sol": size, "pnl_sol": (ret(i) if callable(ret) else ret) * size, "exit_reason": reason, "ev": None,
             "params": None, "side": "long"} for i in range(n)], [liq] * n


class Readiness(unittest.TestCase):
    cons = {"score": 80}

    def test_small_sample_cannot_pass_watch(self):
        tr, liq = trades(40, lambda i: 0.3 if i % 4 else -0.1)
        r = leaderboard.readiness(tr, liq, self.cons)
        self.assertLessEqual(r["score"], 69)
        self.assertEqual(r["label"], "Watch")
        self.assertIn("too little record", r["holding_back"])

    def test_big_steady_record_is_a_candidate(self):
        tr, liq = trades(240, lambda i: 0.25 if i % 4 else -0.1, spacing=6000)
        r = leaderboard.readiness(tr, liq, self.cons)
        self.assertEqual(r["label"], "Candidate", r)
        self.assertFalse(r["caps"])

    def test_paper_edge_eaten_by_real_costs_is_not_ready(self):
        # tiny edge in thin pools: paper is positive, real fills (impact twice, MEV, fees) are not
        tr, liq = trades(240, lambda i: 0.02 if i % 2 else -0.0, liq=4000, spacing=6000)
        r = leaderboard.readiness(tr, liq, self.cons)
        self.assertGreater(r["paper_pnl"], 0)
        self.assertLessEqual(r["real_pnl"], 0)
        self.assertEqual(r["label"], "Not ready")
        self.assertEqual(r["parts"]["real costs"]["pts"], 0)

    def test_one_lucky_trade_loses_points(self):
        tr, liq = trades(240, lambda i: 30.0 if i == 5 else -0.05, spacing=6000)
        r = leaderboard.readiness(tr, liq, {"score": 20})
        self.assertEqual(r["parts"]["no lucky hit"]["pts"], 0)
        self.assertNotEqual(r["label"], "Candidate")

    def test_pulled_trades_count_as_total_loss(self):
        t = {"size_sol": 0.5, "pnl_sol": -0.3, "exit_reason": "liquidity pulled (pool emptied)"}
        self.assertLess(leaderboard.real_pnl(t, 50000), -0.5)
        self.assertTrue(leaderboard.is_rug(t))

    def test_retired_or_sidelined_capped(self):
        tr, liq = trades(240, lambda i: 0.25 if i % 4 else -0.1, spacing=6000)
        self.assertEqual(leaderboard.readiness(tr, liq, self.cons, status="retired")["label"], "Not ready")
        self.assertEqual(leaderboard.readiness(tr, liq, self.cons, tier="sidelined")["label"], "Not ready")


class Board(unittest.TestCase):
    def test_build_ranks_and_filters_by_period(self):
        conn = fresh()
        now = time.time()
        for i in range(10):
            add_trade(conn, "good", 0.2, now - 3 * 86400 - i * 600, mint=f"G{i}")
        add_trade(conn, "bad", -0.5, now - 3600, mint="B1")
        conn.commit()
        rows = leaderboard.build(conn, "all")
        self.assertEqual([r["name"] for r in rows][:2], ["good", "bad"])
        day = {r["name"]: r for r in leaderboard.build(conn, "24h")}
        self.assertEqual(day["good"]["n"], 0)
        self.assertEqual(day["bad"]["n"], 1)
        self.assertEqual(day["good"]["ready"]["label"], "Watch")  # readiness always uses the whole record
        self.assertIn("parts", day["good"]["ready"])

    def test_drawdown(self):
        self.assertAlmostEqual(leaderboard.drawdown([1, -2, 0.5, -1, 3]), 2.5)


if __name__ == "__main__":
    unittest.main()


class Promising(unittest.TestCase):
    def test_only_profitable_desks_with_a_record(self):
        conn = fresh()
        now = time.time()
        for i in range(12):
            add_trade(conn, "star", 0.3 if i % 4 else -0.05, now - 86400 - i * 900, mint=f"S{i}", liq=20000)
            add_trade(conn, "flat", 0.004 if i % 2 else -0.002, now - 86400 - i * 900, mint=f"F{i}", liq=20000)
        for i in range(3):
            add_trade(conn, "young", 0.5, now - 3600 - i * 600, mint=f"Y{i}")
        conn.commit()
        got = leaderboard.save_promising(conn, now)
        self.assertEqual(set(got), {"star"})  # flat: eaten by real costs; young: too few trades
        self.assertEqual(set(leaderboard.load_promising(conn)), {"star"})


class Focus(unittest.TestCase):
    def test_variants_of_a_promising_idea_stay_close(self):
        import json
        import random
        from bot import research
        dist = {"liq": sorted(range(1000, 100000, 500)), "age_min": sorted(range(0, 600, 5))}
        par = {"base": None, "rules": json.dumps([["liq", "<", 25000.0], ["age_min", "<", 60.0]]),
               "params": json.dumps({"take_profit": 0.8, "stop_loss": 0.15, "trailing_stop": 0.2, "max_hold_min": 100})}
        rng = random.Random(1)
        for _ in range(30):
            idea = research.mutate(rng, dist, par, "focus")
            self.assertEqual(idea[0], "focus")
            self.assertTrue(1 <= len(idea[2]) <= 3)
            self.assertTrue(any(r[0] in ("liq", "age_min") for r in idea[2]))
