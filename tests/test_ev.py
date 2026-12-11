import time
import unittest

from tests.helpers import add_shadow, add_trade, fresh

from bot import config, ev


def row(desk, gross, ago_h=1.0, shadow=0, **attrs):
    t = time.time() - ago_h * 3600
    return {"desk": desk, "gross": gross, "net": gross, "ts": t - 600, "exit_ts": t, "shadow": shadow,
            "venue": attrs.get("venue"), "liq": attrs.get("liq"), "age": attrs.get("age"), "mood": attrs.get("mood"),
            "rug": attrs.get("rug")}


class Estimate(unittest.TestCase):
    def test_needs_data(self):
        e = ev.estimate([row("a", 0.1)], "a", {}, 0.01)
        self.assertIsNone(e["ev"])

    def test_formula(self):
        rows = [row("a", 0.2) for _ in range(30)] + [row("a", -0.1) for _ in range(30)]
        e = ev.estimate(rows, "a", {}, 0.02)
        self.assertAlmostEqual(e["p"], 0.5, places=6)
        self.assertAlmostEqual(e["win"], 0.2, places=6)
        self.assertAlmostEqual(e["loss"], 0.1, places=6)
        self.assertAlmostEqual(e["ev"], 0.5 * 0.2 - 0.5 * 0.1 - 0.02, places=6)

    def test_costs_lower_ev_one_for_one(self):
        rows = [row("a", 0.2) for _ in range(20)] + [row("a", -0.1) for _ in range(20)]
        lo = ev.estimate(rows, "a", {}, 0.01)["ev"]
        hi = ev.estimate(rows, "a", {}, 0.05)["ev"]
        self.assertAlmostEqual(lo - hi, 0.04, places=9)

    def test_shrinks_young_desk_toward_everyone(self):
        rows = [row("other", -0.1) for _ in range(40)] + [row("new", 0.3) for _ in range(2)]
        e = ev.estimate(rows, "new", {}, 0.0)
        raw = 0.3  # what the two lucky trades alone would say
        self.assertLess(e["ev"], raw / 2)
        many = rows + [row("new", 0.3) for _ in range(60)]
        e2 = ev.estimate(many, "new", {}, 0.0)
        self.assertGreater(e2["ev"], e["ev"])  # more evidence, less shrinkage

    def test_similar_setups_count_more(self):
        rows = [row("a", 0.2, venue="good") for _ in range(30)] + [row("a", -0.15, venue="bad") for _ in range(30)]
        good = ev.estimate(rows, "a", {"venue": "good"}, 0.0)["ev"]
        bad = ev.estimate(rows, "a", {"venue": "bad"}, 0.0)["ev"]
        self.assertGreater(good, 0)
        self.assertLess(bad, 0)

    def test_old_outcomes_fade(self):
        rows = [row("a", -0.2, ago_h=200) for _ in range(30)] + [row("a", 0.2, ago_h=1) for _ in range(30)]
        self.assertGreater(ev.estimate(rows, "a", {}, 0.0)["ev"], 0)

    def test_before_excludes_the_future(self):
        rows = [row("a", 0.2, ago_h=1) for _ in range(30)] + [row("a", -0.2, ago_h=10) for _ in range(30)]
        e = ev.estimate(rows, "a", {}, 0.0, before=time.time() - 5 * 3600)
        self.assertLess(e["ev"], 0)

    def test_news_is_capped(self):
        rows = [row("a", 0.1) for _ in range(20)] + [row("a", -0.1) for _ in range(20)]
        e = ev.estimate(rows, "a", {}, 0.0, news=5.0)
        self.assertAlmostEqual(e["news"], ev.REF)

    def test_mult(self):
        self.assertEqual(ev.mult(ev.REF), 1.0)
        self.assertEqual(ev.mult(100), ev.MAX_MULT)
        self.assertEqual(ev.mult(ev.REF / 10), ev.MIN_MULT)
        self.assertEqual(ev.mult(-1), ev.MIN_MULT)


class Live(unittest.TestCase):
    def setUp(self):
        self.c = fresh()

    def test_decide_skips_negative_ev_and_gate_can_be_off(self):
        now = time.time()
        for i in range(30):
            add_trade(self.c, "loser", -0.1, now - 7200 - i * 60, mint=f"L{i}")
        act, m, e = ev.decide(self.c, "loser", "L0", {"liquidity_usd": 60000}, 0.5)
        self.assertEqual(act, "skip")
        self.assertIsNone(m)
        self.assertLess(e["ev"], 0)
        act, m, _ = ev.decide(self.c, "loser", "L0", {"liquidity_usd": 60000}, 0.5, state={"gate": {"on": False}})
        self.assertEqual(act, "buy")
        self.assertEqual(m, ev.MIN_MULT)

    def test_decide_sizes_positive_ev(self):
        now = time.time()
        for i in range(30):
            add_trade(self.c, "winner", 0.3 if i % 3 else -0.1, now - 7200 - i * 60, mint=f"W{i}")
        act, m, e = ev.decide(self.c, "winner", "W0", {"liquidity_usd": 60000}, 0.5)
        self.assertEqual(act, "buy")
        self.assertGreater(e["ev"], 0)
        self.assertGreaterEqual(m, ev.MIN_MULT)
        self.assertLessEqual(m, ev.MAX_MULT)
        self.assertTrue(e["cost"] > 2 * config.FEE)  # price impact counted on both sides

    def test_unknown_with_little_data(self):
        add_trade(self.c, "x", 0.1, time.time() - 3600)
        act, m, _ = ev.decide(self.c, "x", "M", {"liquidity_usd": 60000}, 0.5)
        self.assertEqual((act, m), ("unknown", 1.0))

    def test_self_check_switches_skip_off_when_skipped_buys_win(self):
        now = time.time()
        for i in range(12):
            add_trade(self.c, "a", -0.05, now - 3600 - i * 60, mint=f"R{i}")
        for i in range(ev.GUARD_MIN):
            add_shadow(self.c, "a", 0.2, now - 3600 - i * 60, mint=f"S{i}", blocked_by=ev.BLOCK)
        st = ev.self_check(self.c, prev={"gate": {"on": True}})
        self.assertFalse(st["gate"]["on"])
        self.assertTrue(self.c.execute("SELECT 1 FROM events WHERE message LIKE 'EV gate off%'").fetchone())

    def test_self_check_keeps_skip_when_skipped_buys_lose(self):
        now = time.time()
        for i in range(12):
            add_trade(self.c, "a", 0.05, now - 3600 - i * 60, mint=f"R{i}")
        for i in range(ev.GUARD_MIN):
            add_shadow(self.c, "a", -0.2, now - 3600 - i * 60, mint=f"S{i}", blocked_by=ev.BLOCK)
        self.assertTrue(ev.self_check(self.c)["gate"]["on"])

    def test_sizing_switches_off_when_predictions_point_the_wrong_way(self):
        now = time.time()
        for i in range(ev.CAL_MIN + 5):
            x = 0.01 * i
            add_trade(self.c, "a", -x, now - 3600 - i * 60, mint=f"C{i}", ev_val=x)
        st = ev.self_check(self.c)
        self.assertFalse(st["sizing"]["on"])
        self.assertLess(st["sizing"]["corr"], 0)

    def test_calibration_buckets(self):
        now = time.time()
        add_trade(self.c, "a", 0.05, now - 3600, mint="A", ev_val=ev.REF * 1.5)
        add_trade(self.c, "a", -0.05, now - 3500, mint="B", ev_val=-ev.REF * 2)
        add_shadow(self.c, "a", 0.01, now - 3400, mint="C", ev_val=ev.REF * 1.2, blocked_by="exposure cap")
        cal = ev.calibration(self.c)
        self.assertEqual(cal["n"], 3)
        self.assertEqual(sum(b["n"] for b in cal["buckets"]), 3)
        top = [b for b in cal["buckets"] if b["n"] == 2][0]
        self.assertAlmostEqual(top["actual"], 0.03)

    def test_replay_only_uses_the_past(self):
        now = time.time()
        for i in range(30):  # an old losing record...
            add_trade(self.c, "a", -0.1, now - 20 * 3600 - i * 60, mint=f"O{i}")
        add_trade(self.c, "a", 0.5, now - 3600, mint="NEW")  # ...then a winner it would have skipped
        r = ev.replay(self.c, hours=2)
        self.assertEqual(r["buys"], 1)
        self.assertEqual(r["skipped"], 1)
        self.assertAlmostEqual(r["skipped_pnl"], 0.25)


if __name__ == "__main__":
    unittest.main()
