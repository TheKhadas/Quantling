"""Improvement round 1 (2026-12-10): memecoin idea families, the pipeline reusing research's recent snapshots, the
trader skipping venues with no real price, and the dashboard's per-thread connections."""
import random
import threading
import time
import unittest

from tests.helpers import fresh

from bot import config, pipeline, research, strategies

H = 3600.0


class MemeFamilies(unittest.TestCase):
    def test_ideas_are_well_formed(self):
        rng = random.Random(1)
        dist = {f: [1.0] for f in strategies.FEATURES}
        names = set()
        for _ in range(200):
            src, base, rules, ex = research.meme_family_idea(rng, dist)
            names.add(src.split(" (")[0])
            self.assertTrue(src.startswith("family:"))
            self.assertIsNone(base)
            self.assertTrue(rules)
            for feat, op, x in rules:
                self.assertIn(feat, strategies.FEATURES)
                self.assertIn(op, (">", "<"))
            ages = {op: x for feat, op, x in rules if feat == "age_min"}
            if len(ages) == 2:
                self.assertLess(ages[">"], ages["<"])  # a real age window
            for k in ("take_profit", "stop_loss", "trailing_stop", "max_hold_min"):
                self.assertIn(k, ex)
            self.assertLessEqual(ex["max_hold_min"], strategies.max_hold(ex) or ex["max_hold_min"])
        self.assertEqual(len(names), len(research.MEME_FAMILIES))

    def test_family_rules_fire_through_the_rule_engine(self):
        p = {"rules": [["age_min", ">", 10.0], ["age_min", "<", 60.0]], "take_profit": 0.8, "stop_loss": 0.25,
             "trailing_stop": 0.2, "max_hold_min": 60}
        now = time.time()
        hist = [{"ts": now - 60 * (30 - i), "price_usd": 1.0 + i * 0.01, "liquidity_usd": 30000, "vol_m5": 100,
                 "buys_m5": 10, "sells_m5": 5, "change_m5": 1.0, "change_h1": 2.0, "pair_created_at": now - 30 * 60}
                for i in range(30)]
        self.assertIsNotNone(strategies.entry_signal("lab", p, hist))
        old = [dict({k: v for k, v in s.items() if k != "_f"}, pair_created_at=now - 5 * H) for s in hist]  # _f: cached features
        self.assertIsNone(strategies.entry_signal("lab", p, old))


class ReuseRecent(unittest.TestCase):
    def test_same_slices_with_and_without_reuse(self):
        conn = fresh()
        for t in ("snapshots", "tokens"):
            conn.execute(f"DELETE FROM {t}")
        now = time.time()
        for m in ("A", "B"):
            conn.execute("INSERT INTO tokens(mint, symbol, status, dex, pair_created_at) VALUES (?,?,?,?,?)",
                         (m, m, "passed", "pumpswap", now - 20 * H))
        for i in range(16 * 12):  # every 5 min for 16 h
            ts = now - 16 * H + i * 300 + 1
            for m in ("A", "B"):
                if m == "B" and i % 2:
                    continue
                conn.execute("INSERT INTO snapshots(mint, ts, price_usd, liquidity_usd) VALUES (?,?,?,?)", (m, ts, 1.0, 50000))
        conn.commit()
        from bot.backtest import load_history
        since = now - 8 * H
        recent = load_history(conn, since)
        a = pipeline.honest_parts(conn, [], now, recent, since)
        b = pipeline.honest_parts(conn, [], now)
        flat = lambda parts: [{m: [s["ts"] for s in v] for m, v in p.items()} for p in parts]
        self.assertEqual(flat(a[0]), flat(b[0]))
        self.assertEqual(flat(a[1]), flat(b[1]))
        self.assertEqual(len(recent["A"]), len(load_history(conn, since)["A"]))  # research's lists not touched


class BadVenueSkip(unittest.TestCase):
    def test_trader_skips_untradeable_venues(self):
        from bot import trader as tmod
        t = tmod.PaperTrader.__new__(tmod.PaperTrader)
        t.conn = fresh()
        self.assertIn("fluxbeam", t.bad_venues(time.time()))
        old = config._f
        try:
            config._f = lambda k, d=None: 0 if k == "TRADE_SKIP_BAD_VENUES" else old(k, d)
            t2 = tmod.PaperTrader.__new__(tmod.PaperTrader)
            t2.conn = t.conn
            self.assertEqual(tuple(t2.bad_venues(time.time())), ())
        finally:
            config._f = old


class DashboardThreads(unittest.TestCase):
    def test_each_thread_gets_its_own_connection(self):
        from dashboard import app
        ids = set()

        def grab():
            ids.add(id(app.conn._c()))
            app.conn.execute("SELECT 1").fetchone()
        th = [threading.Thread(target=grab) for _ in range(4)]
        for x in th:
            x.start()
        for x in th:
            x.join()
        self.assertEqual(len(ids), 4)


if __name__ == "__main__":
    unittest.main()
