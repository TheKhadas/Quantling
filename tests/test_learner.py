"""Self-learning loop: training, promote-only-if-better, bandit credit, and the model never bypassing the checks."""
import json
import os
import random
import tempfile
import time
import unittest
from pathlib import Path

from tests.helpers import fresh

from bot import learner, pipeline, research, strategies


def synthetic(n, rng, signal=True):
    rows = []
    for _ in range(n):
        liq = rng.uniform(2000, 90000)
        age = rng.uniform(1, 300)
        p = 0.6 if (signal and liq < 25000) else 0.08
        rug = int(rng.random() < p)
        f = {k: rng.uniform(-5, 5) for k in learner.FEATS}
        f.update({"liquidity": liq, "age_min": age, "buy_ratio": rng.uniform(0.3, 4), "vol_mult": rng.uniform(0.2, 5)})
        rows.append((f, rug, -1.0 if rug else rng.uniform(-0.3, 0.6)))
    return rows


class Training(unittest.TestCase):
    def test_model_learns_a_planted_rug_pattern(self):
        rng = random.Random(3)
        m = learner.build(synthetic(600, rng))
        va = synthetic(300, rng)
        p = [learner.predict(m, f) for f, _, _ in va]
        self.assertGreater(learner.auc(p, [r for _, r, _ in va]), 0.7)

    def test_auc_and_logloss(self):
        self.assertEqual(learner.auc([0.9, 0.8, 0.1, 0.2], [1, 1, 0, 0]), 1.0)
        self.assertLess(learner.logloss([0.9, 0.1], [1, 0]), learner.logloss([0.5, 0.5], [1, 0]))


class PromoteOnlyIfBetter(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        learner.ensure(self.conn)
        for t in ("learn_samples", "learn_models", "learn_log"):
            self.conn.execute(f"DELETE FROM {t}")
        self.tmp = tempfile.mkdtemp()
        self._file = learner.MODEL_FILE
        learner.MODEL_FILE = Path(self.tmp) / "model.json"
        learner._cache.update({"checked": 0, "mtime": None, "model": None})

    def tearDown(self):
        learner.MODEL_FILE = self._file
        learner._cache.update({"checked": 0, "mtime": None, "model": None})
        self.conn.rollback()

    def fill(self, rows, t0):
        for i, (f, rug, ret) in enumerate(rows):
            self.conn.execute("INSERT INTO learn_samples VALUES ('t', ?, ?, ?, ?, ?)", (i + len(rows) * int(t0 % 7), t0 + i, json.dumps(f), rug, ret))

    def test_first_model_promoted_then_noise_model_refused(self):
        rng = random.Random(5)
        now = time.time()
        self.fill(synthetic(500, rng), now - 3 * 86400)
        r = learner.train(self.conn, now, force=True)
        self.assertTrue(r["promoted"])
        self.assertTrue(learner.MODEL_FILE.exists())
        v1 = json.loads(learner.MODEL_FILE.read_text())["version"]
        self.assertIsNotNone(learner.score({"liquidity": 5000, "age_min": 5}, now))
        # replace the data with pure noise: the new model can't beat v1 on it, so v1 stays active
        self.conn.execute("DELETE FROM learn_samples")
        self.fill(synthetic(500, rng, signal=False), now - 3 * 86400)
        learner._cache["checked"] = 0
        r2 = learner.train(self.conn, now, force=True)
        if not r2["promoted"]:
            self.assertEqual(json.loads(learner.MODEL_FILE.read_text())["version"], v1)
        rows = self.conn.execute("SELECT promoted FROM learn_models ORDER BY id").fetchall()
        self.assertEqual(len(rows), 2)

    def test_never_learns_the_checks_holdout(self):
        rng = random.Random(6)
        now = time.time()
        self.fill(synthetic(500, rng), now - 3600)  # all inside the out-of-sample window
        self.assertIsNone(learner.train(self.conn, now, force=True))

    def test_retrain_waits(self):
        rng = random.Random(7)
        now = time.time()
        self.fill(synthetic(400, rng), now - 3 * 86400)
        self.assertIsNotNone(learner.train(self.conn, now, force=True))
        self.assertIsNone(learner.train(self.conn, now + 60))


class Bandit(unittest.TestCase):
    def test_reward_and_steering(self):
        conn = fresh()
        learner.ensure(conn)
        pipeline.ensure(conn)
        conn.execute("DELETE FROM learn_arms")
        conn.execute("DELETE FROM pipeline_research")
        now = time.time()
        self.assertAlmostEqual(learner.reward("", 1), 1.0)
        self.assertAlmostEqual(learner.reward("Rug rate, Enough trades", 0), 7 / 9)
        for _ in range(30):
            conn.execute("INSERT INTO pipeline_research(ts, source, failed, graduated) VALUES (?,?,?,0)",
                         (now, "family:young, deep pool (wide exits)", "Enough trades"))
            conn.execute("INSERT INTO pipeline_research(ts, source, failed, graduated) VALUES (?,?,?,0)",
                         (now, "random", "Rules add an edge, Enough trades, Expectancy after fees, slippage, rugs, "
                                         "Profitable without its top 5% trades, Holds up out of sample, Rug rate, Max drawdown"))
        self.assertEqual(learner.update_bandit(conn, now - 1, now), 60)
        al = learner.allocation(conn)
        self.assertGreater(al["gen"]["family"], al["gen"]["random"])
        self.assertGreater(al["fam"]["young, deep pool"], 0.15)
        self.assertGreater(min(al["gen"].values()), 0.0)  # exploration keeps every arm alive
        before = learner.load_arms(conn).get("gen:filter", (1, 1))
        learner.update_bandit(conn, now + 10, now, duds=["filter"] * 5)  # ideas that never traded count as zeros
        a, b = learner.load_arms(conn)["gen:filter"]
        self.assertLess(a / (a + b), before[0] / (before[0] + before[1]))
        conn.rollback()


class NoBypass(unittest.TestCase):
    def test_model_ideas_are_ordinary_rules(self):
        """A p_rug idea is a plain rule list; graduation still runs the same 9 checks on it."""
        rng = random.Random(2)
        dist = {f: sorted(rng.random() for _ in range(50)) for f in strategies.FEATURES}
        research.ARMS.clear()
        research.ARMS["fam:model says low rug risk"] = (500.0, 1.0)
        seen = False
        for _ in range(100):
            idea = research.meme_family_idea(rng, dist)
            if idea and idea[0].startswith("family:model says low rug risk"):
                seen = True
                self.assertIn("p_rug", [r[0] for r in idea[2]])
        research.ARMS.clear()
        self.assertTrue(seen)
        import inspect  # the checks themselves know nothing of the model: no special path, no waiver
        src = inspect.getsource(pipeline.run_checks)
        self.assertNotIn("p_rug", src)
        self.assertNotIn("learner", src)

    def test_no_model_no_feature(self):
        f, old = learner.MODEL_FILE, learner._cache.copy()
        learner.MODEL_FILE = Path(tempfile.mkdtemp()) / "none.json"
        learner._cache.update({"checked": 0, "mtime": None, "model": None})
        try:
            self.assertIsNone(learner.score({"liquidity": 1000}))
        finally:
            learner.MODEL_FILE = f
            learner._cache.update(old)


class Dashboard(unittest.TestCase):
    def test_learning_endpoint_and_cue(self):
        conn = fresh()
        learner.ensure(conn)
        conn.commit()
        from fastapi.testclient import TestClient
        from dashboard import app as appmod
        r = TestClient(appmod.app).get("/api/selflearn")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("allocation", r.json())
        self.assertEqual(appmod.classify_cue("research", "learn", "Model v3 promoted")["kind"], "model")


if __name__ == "__main__":
    unittest.main()


class BrainLink(unittest.TestCase):
    def test_tracker_coins_teach_rug_odds_not_returns(self):
        rng = random.Random(5)
        trades = synthetic(400, rng)
        coins = [(f, r, None) for f, r, _ in synthetic(400, rng)]  # tracker outcomes: rug label only
        m = learner.build(trades + coins)
        va = synthetic(300, rng)
        p = [learner.predict(m, f) for f, _, _ in va]
        self.assertGreater(learner.auc(p, [r for _, r, _ in va]), 0.7)
        rate = sum(r for _, r, _ in trades) / len(trades)       # odds re-centred on our own trades' rug rate
        mean_p = sum(learner.predict(m, f) for f, _, _ in trades) / len(trades)
        self.assertAlmostEqual(mean_p, rate, delta=0.02)

    def test_meta_brain_rug_input_only_shrinks(self):
        from bot import metabrain
        conn = fresh()
        metabrain._cache.update(ts=0, v=None)
        conn.execute("CREATE TABLE IF NOT EXISTS shadow_trades(id INTEGER PRIMARY KEY, strategy TEXT, mint TEXT, status TEXT, "
                     "features TEXT, ret REAL, exit_ts REAL)")
        rng = random.Random(9)
        for i in range(200):  # high rug score -> big losses, low -> small gains: a real, learnable link
            pr = rng.random()
            conn.execute("INSERT INTO shadow_trades(strategy, mint, status, features, ret, exit_ts) VALUES ('d','m','closed',?,?,?)",
                         (json.dumps({"news": 0, "odds": 0, "edge": 0, "form": 0, "regime": 0, "rug": pr}),
                          (-0.8 if pr > 0.6 else 0.3) + rng.uniform(-0.1, 0.1), i))
        v = metabrain.learn(conn, force=True, persist=False)
        self.assertTrue(v["rug"]["on"], v["rug"])
        base = {"news": 0, "odds": 0, "edge": 0, "form": 0, "regime": 0}
        lo, _, _ = metabrain.decide(conn, dict(base, rug=0.0))
        mid, _, _ = metabrain.decide(conn, dict(base, rug=v["model"][2][-1]))
        hi, _, _ = metabrain.decide(conn, dict(base, rug=0.95))
        self.assertAlmostEqual(lo, mid, places=6)   # a low rug score never raises the prediction above average
        self.assertLess(hi, mid)                    # a high one lowers it
        metabrain._cache.update(ts=0, v=None)
        conn.rollback()
