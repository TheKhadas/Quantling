import json
import time
import unittest

from tests.helpers import fresh
from bot import config, learning, pipeline, research

IDEA = {"base": None, "rules": [["buy_ratio", ">", 2.5]], "params": {"tp": 0.4, "sl": 0.12, "tod": "all"}}


def add_candidate(c, sid_trades=0, ret=0.1, rug_every=0):
    sid = pipeline.graduate(c, IDEA, "test", [], {}, time.time())
    pipeline.promote(c, sid)
    for i in range(sid_trades):
        r = -1.0 if rug_every and i % rug_every == 0 else ret
        c.execute("INSERT INTO pipeline_trades(sid, desk, stage, mint, symbol, status, entry_ts, exit_ts, entry_price, size_sol, "
                  "pnl_sol, ret, exit_reason, rug) VALUES (?,?,'candidate','M','S','closed',?,?,1,1,?,?,?,?)",
                  (sid, f"pc-{sid}", time.time(), time.time(), r, r, "rug" if r == -1 else "take profit", int(r == -1)))
    return sid


class Ladder(unittest.TestCase):
    def setUp(self):
        self.c = fresh()
        pipeline.ensure(self.c)
        for t in ("hypotheses", "pipeline_strategies", "pipeline_trades"):
            self.c.execute(f"DELETE FROM {t}")
        self.addCleanup(setattr, config, "LADDER", config.LADDER)
        config.LADDER = 1

    def test_research_no_longer_fills_lab_directly(self):
        self.c.execute("INSERT INTO hypotheses(ts, base, rules, params, status, fwd_score) VALUES (?,?,?,?,'ready',5)",
                       (time.time(), None, json.dumps(IDEA["rules"]), json.dumps(IDEA["params"])))
        research.manage_lab(self.c, time.time())
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM hypotheses WHERE status='live'").fetchone()[0], 0)

    def test_candidate_below_bar_stays(self):
        sid = add_candidate(self.c, sid_trades=3)
        self.assertEqual(pipeline.ladder_to_lab(self.c), [])
        self.assertEqual(pipeline._get(self.c, sid)["stage"], "candidate")

    def test_rugs_block_lab(self):
        sid = add_candidate(self.c, sid_trades=20, ret=0.3, rug_every=3)
        ok, why = pipeline.lab_ready(self.c, pipeline._get(self.c, sid))
        self.assertFalse(ok)

    def test_proven_candidate_moves_to_lab_with_same_rules(self):
        sid = add_candidate(self.c, sid_trades=config.LADDER_LAB_MIN_TRADES, ret=0.2)
        msgs = pipeline.ladder_to_lab(self.c)
        self.assertEqual(len(msgs), 1)
        r = pipeline._get(self.c, sid)
        self.assertEqual(r["stage"], "lab")
        h = self.c.execute("SELECT * FROM hypotheses WHERE id=?", (r["lab_id"],)).fetchone()
        self.assertEqual(h["status"], "live")
        self.assertEqual(h["pipeline_sid"], sid)
        self.assertIn(f"lab-{r['lab_id']}", learning.lab_desks(self.c))
        self.assertNotIn(f"pc-{sid}", pipeline.Desks.desks(type("X", (), {"conn": self.c})()) if hasattr(pipeline, "Desks") else {})
        v = pipeline.view_ladder(self.c)
        mine = [x for x in v["strategies"] if x["id"] == sid]
        self.assertEqual(mine[0]["stage"], "lab")
        self.assertEqual(mine[0]["desk"], f"lab-{r['lab_id']}")

    def test_owner_move_respects_slots(self):
        sid = add_candidate(self.c)
        for _ in range(config.LAB_SLOTS):
            self.c.execute("INSERT INTO hypotheses(ts, status, params, rules) VALUES (?, 'live', '{}', '[]')", (time.time(),))
        with self.assertRaises(ValueError):
            pipeline.owner_to_lab(self.c, sid)
        self.c.execute("DELETE FROM hypotheses")
        out = pipeline.owner_to_lab(self.c, sid)
        self.assertTrue(out["desk"].startswith("lab-"))


if __name__ == "__main__":
    unittest.main()
