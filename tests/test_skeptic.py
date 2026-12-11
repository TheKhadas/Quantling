import json
import time
import unittest

from tests.helpers import fresh

from bot import newsbrain, skeptic, smartmoney


class Rules(unittest.TestCase):
    def test_promo(self):
        self.assertEqual(skeptic.promo("XYZ price prediction: could soar 100x"), 1.0)
        self.assertEqual(skeptic.promo("Sponsored: the next big presale"), 1.0)
        self.assertEqual(skeptic.promo("SEC sues exchange over unregistered offering"), 0.0)

    def test_reliability_shrinks_toward_a_coin_flip(self):
        self.assertAlmostEqual(skeptic.reliability(0, 0), 0.5)
        self.assertLess(skeptic.reliability(3, 3), 0.75)  # 3 for 3 is not proof
        self.assertGreater(skeptic.reliability(90, 100), 0.8)

    def test_weight(self):
        self.assertAlmostEqual(skeptic.weight(0.5), 0.5)
        self.assertAlmostEqual(skeptic.weight(0.75), 1.0)
        self.assertEqual(skeptic.weight(0.0), 0.1)
        self.assertEqual(skeptic.weight(1.0), 1.5)

    def test_corroboration(self):
        now = time.time()
        one = [{"source": "A", "weight": 1.0, "promo": 0, "ts": now}]
        three = one + [{"source": "B", "weight": 1.0, "promo": 0, "ts": now}, {"source": "C", "weight": 1.0, "promo": 0, "ts": now}]
        c1, n1, _ = skeptic.confidence(one, now)
        c3, n3, _ = skeptic.confidence(three, now)
        self.assertEqual((n1, n3), (1, 3))
        self.assertAlmostEqual(c1, 0.4)
        self.assertAlmostEqual(c3, 1.0)
        dup = one * 5  # the same outlet five times is still one source
        self.assertEqual(skeptic.confidence(dup, now)[1], 1)

    def test_promo_and_stale_items_do_not_corroborate(self):
        now = time.time()
        items = [{"source": "A", "weight": 1.0, "promo": 0, "ts": now},
                 {"source": "B", "weight": 1.0, "promo": 1, "ts": now},
                 {"source": "C", "weight": 1.0, "promo": 0, "ts": now - 24 * 3600}]
        conf, n, share = skeptic.confidence(items, now)
        self.assertEqual(n, 1)
        self.assertGreater(share, 0)
        self.assertLess(conf, 0.4)

    def test_bearish_keeps_more_weight(self):
        self.assertAlmostEqual(skeptic.apply(0.1, 0.25), 0.025)
        self.assertAlmostEqual(skeptic.apply(-0.1, 0.25), -0.05)
        self.assertAlmostEqual(skeptic.apply(-0.1, 0.0), -0.05)


class NewsBrain(unittest.TestCase):
    def setUp(self):
        self.c = fresh()

    def add(self, source, title, coin="ETH", ago_min=10, url=None):
        self.c.execute("INSERT INTO news(url, ts, source, title, summary, coins, sentiment, event, severe) VALUES (?,?,?,?,?,?,?,?,?)",
                       (url or f"{source}/{title}", time.time() - ago_min * 60, source, title, "", json.dumps([coin]), 0.5,
                        "partnership", 0))

    def test_single_source_hype_counts_little(self):
        self.add("CoinDesk", "ETH partners with big bank")
        one = newsbrain.state(self.c)["coins"]["ETH"]
        self.add("Decrypt", "ETH partnership with big bank")
        self.add("The Block", "Big bank partners with Ethereum")
        three = newsbrain.state(self.c)["coins"]["ETH"]
        self.assertEqual(one["sources"], 1)
        self.assertEqual(three["sources"], 3)
        self.assertGreater(three["confidence"], one["confidence"])
        self.assertLess(one["score"], one["raw"])
        self.assertGreater(three["score"] / three["raw"], one["score"] / one["raw"])

    def test_promotional_headline_discounted(self):
        self.add("CryptoSlate", "ETH price prediction: could soar after partnership")
        st = newsbrain.state(self.c)["coins"]["ETH"]
        self.assertEqual(st["sources"], 0)
        self.assertEqual(st["score"], 0)
        self.assertGreater(st["raw"], 0)

    def test_source_hit_rate_learned_from_outcomes(self):
        for i in range(30):
            self.add("Good", f"good {i}", url=f"g{i}")
            self.add("Bad", f"bad {i}", url=f"b{i}")
        for r in self.c.execute("SELECT id, source FROM news").fetchall():
            x = 0.01 if r["source"] == "Good" else -0.01
            self.c.execute("INSERT INTO news_impact(news_id, coin, ts, p0, b0, x1h) VALUES (?,?,?,?,?,?)",
                           (r["id"], "ETH", time.time(), 1, 1, x))
        w = skeptic.learn_news(self.c)
        self.assertGreater(w["Good"], 1.0)
        self.assertLess(w["Bad"], 0.2)
        rows = {r["source"]: r for r in self.c.execute("SELECT * FROM source_skill WHERE kind='news'")}
        self.assertEqual(rows["Good"]["n"], 30)


class SmartMoney(unittest.TestCase):
    def setUp(self):
        self.c = fresh()

    def sig(self, kind, wallet=None, mint="MINT", ago_min=2):
        self.c.execute("INSERT INTO signals(ts, mint, symbol, kind, wallet, detail) VALUES (?,?,?,?,?,?)",
                       (time.time() - ago_min * 60, mint, "SYM", kind, wallet, kind))

    def test_paid_boost_counts_little(self):
        self.sig("boost")
        st = smartmoney.state(self.c)["coins"]["MINT"]
        self.assertEqual(st["sources"], 0)
        self.assertLess(st["score"], 0.2 * st["raw"])

    def test_more_wallets_more_confidence(self):
        self.sig("smart buy", "W1")
        one = smartmoney.state(self.c)["coins"]["MINT"]
        self.sig("smart buy", "W2")
        self.sig("smart buy", "W3")
        three = smartmoney.state(self.c)["coins"]["MINT"]
        self.assertGreater(three["confidence"], one["confidence"])
        self.assertEqual(three["sources"], 3)

    def test_learn_signals(self):
        for i in range(20):
            self.c.execute("INSERT INTO signals(ts, mint, kind, wallet, r1h) VALUES (?,?,?,?,?)",
                           (time.time() - 7200, f"m{i}", "smart buy", "W1", 0.1))
            self.c.execute("INSERT INTO signals(ts, mint, kind, r1h) VALUES (?,?,?,?)",
                           (time.time() - 7200, f"n{i}", "boost", -0.1))
        kinds, wallets = skeptic.learn_signals(self.c, smartmoney.KINDS)
        self.assertGreater(wallets["W1"], 1.0)
        self.assertLess(kinds["boost"], 0.2)


if __name__ == "__main__":
    unittest.main()
