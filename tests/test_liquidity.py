import json
import time
import unittest

from tests.helpers import add_shadow, add_trade, fresh

from bot import rugguard, strategies


class FakeHttp:
    def __init__(self, report):
        self.report, self.calls = report, 0

    def get(self, url, timeout=None):
        self.calls += 1
        rep = self.report

        class R:
            status_code = 200

            def json(self_inner):
                return rep
        return R()


def report(lp_locked=100.0, creator_tokens=0, holders=500):
    return {"totalHolders": holders, "topHolders": [], "markets": [{"lp": {"lpLockedPct": lp_locked, "quoteUSD": 40000, "baseUSD": 40000}}],
            "creatorTokens": [{}] * creator_tokens, "token": {"supply": 10 ** 9}, "rugged": False}


class PoolRule(unittest.TestCase):
    def test_launch_size_pool(self):
        now = time.time()
        self.assertEqual(rugguard.pool_hits({"liquidity_usd": 86000, "pair_created_at": now - 300}, now), ["launch-size pool"])
        self.assertEqual(rugguard.pool_hits({"liquidity_usd": 86000, "pair_created_at": now - 3600}, now), [])  # old pool
        self.assertEqual(rugguard.pool_hits({"liquidity_usd": 20000, "pair_created_at": now - 300}, now), [])   # lab-4's pools
        self.assertEqual(rugguard.pool_hits({"liquidity_usd": 120000, "pair_created_at": now - 300}, now), [])
        self.assertEqual(rugguard.pool_hits({"liquidity_usd": 86000}, now), [])                                   # age unknown

    def test_pool_rule_blocks_without_asking_rugcheck(self):
        conn = fresh()
        http = FakeHttp(report())
        rugguard._cache.clear()
        act, _, rule, why, f = rugguard.check(conn, http, "lab-1", "P1", {}, {"liquidity_usd": 88000, "pair_created_at": time.time() - 200})
        self.assertEqual((act, rule, http.calls), ("block", "launch-size pool", 0))
        self.assertIn("pool", why)
        row = conn.execute("SELECT hits, action, feats FROM rug_checks WHERE mint='P1'").fetchone()
        self.assertEqual(json.loads(row["hits"]), ["launch-size pool"])
        self.assertEqual(json.loads(row["feats"])["pool_liq"], 88000)

    def test_pool_rule_can_be_switched_off(self):
        conn = fresh()
        rugguard._cache.clear()
        act, *_ = rugguard.check(conn, FakeHttp(report()), "lab-1", "P2", {"launch-size pool": False},
                                 {"liquidity_usd": 88000, "pair_created_at": time.time() - 200})
        self.assertEqual(act, "ok")


class WatchRules(unittest.TestCase):
    def test_recorded_but_not_blocking_until_on(self):
        conn = fresh()
        rugguard._cache.clear()
        act, _, _, _, f = rugguard.check(conn, FakeHttp(report(lp_locked=0, creator_tokens=5)), "lab-1", "W1", {})
        self.assertEqual(act, "ok")
        self.assertEqual(f["lp_locked_pct"], 0)
        hits = json.loads(conn.execute("SELECT hits FROM rug_checks WHERE mint='W1'").fetchone()[0])
        self.assertEqual(set(hits), {"LP unlocked", "serial deployer"})
        rugguard._cache.clear()
        act, _, rule, _, _ = rugguard.check(conn, FakeHttp(report(lp_locked=0)), "lab-1", "W2", {"LP unlocked": True})
        self.assertEqual((act, rule), ("block", "LP unlocked"))

    def test_watch_rule_switches_on_when_its_buys_rug(self):
        conn = fresh()
        now = time.time()
        for i in range(40):  # ordinary trades: mostly fine
            add_trade(conn, "d", 0.1 if i % 10 else -0.9, now - 7200 - i * 60, mint=f"OK{i}")
        for i in range(16):  # trades the watch rule flagged before the buy: most rugged
            m = f"LP{i}"
            add_trade(conn, "d", -0.95 if i % 4 else 0.05, now - 3600 - i * 60, mint=m)
            conn.execute("INSERT INTO rug_checks(ts, mint, strategy, feats, hits, action) VALUES (?,?,?,?,?,?)",
                         (now - 3600 - i * 60 - 5, m, "d", "{}", json.dumps(["LP unlocked"]), "ok"))
        st = rugguard.self_check(conn, now)
        self.assertTrue(st["LP unlocked"]["on"], st["LP unlocked"])
        self.assertFalse(st["serial deployer"]["on"])


class PulledFills(unittest.TestCase):
    def test_selling_into_an_emptied_pool_gets_almost_nothing(self):
        normal = strategies.fill_price(1.0, 0.5, 100000, "sell", sol_usd=150)
        self.assertGreater(normal, 0.99)
        drained = strategies.fill_price(1.0, 0.5, 200, "sell", sol_usd=150)  # $75 position, $200 left in the pool
        self.assertLess(drained, 0.6)  # constant product: Q/(Q+V) = 100/175 of the value
        empty = strategies.fill_price(1.0, 0.5, 5, "sell", sol_usd=150)
        self.assertLess(empty, 0.05)  # no more 50% floor
        self.assertGreaterEqual(empty, 0.0)

    def test_drain_warning(self):
        t0 = 1000.0
        snap = lambda dt, p, l: {"ts": t0 + dt, "price_usd": p, "liquidity_usd": l}
        self.assertTrue(strategies.lp_draining([snap(0, 1.0, 50000), snap(15, 1.0, 30000)]))   # liquidity gone, price same
        self.assertFalse(strategies.lp_draining([snap(0, 1.0, 50000), snap(15, 0.5, 36000)]))  # a sell-off: sqrt(0.5)=0.71
        self.assertFalse(strategies.lp_draining([snap(0, 1.0, 50000), snap(15, 1.0, 500)]))    # already pulled: other rule
        self.assertFalse(strategies.lp_draining([snap(0, 1.0, 50000), snap(400, 1.0, 30000)])) # too long ago


if __name__ == "__main__":
    unittest.main()
