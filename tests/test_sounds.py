"""Dashboard sound cues: event classification, the no-replay cursor, and pipeline sells being logged."""
import time
import unittest

from tests.helpers import fresh

from bot import db, pipeline


class Classify(unittest.TestCase):
    def test_kinds(self):
        from dashboard.app import classify_cue as c
        self.assertEqual(c("wallet", "open", "Paper BUY 0.0312 SOL of ABTC (lab-909, ×0.06, Jupiter cost 1.10%)")["desk"], "lab-909")
        self.assertEqual(c("wallet", "close", "Paper SELL ABTC (trailing stop, Jupiter cost 1.11%) -0.002 SOL -6.6% · lab-909")["kind"], "loss")
        self.assertEqual(c("wallet", "close", "Paper SELL A (take profit) +0.010 SOL +12.0% · lab-4")["kind"], "win")
        self.assertEqual(c("wallet", "close", "Paper SELL A (take profit) +0.300 SOL +73.3% · lab-4")["kind"], "bigwin")
        self.assertEqual(c("wallet", "close", "Paper SELL N (liquidity pulled (pool reads empty)) -0.130 SOL -101.3% · lab-241")["kind"], "rug")
        self.assertEqual(c("research", "pipeline", "Paper BUY 0.5 SOL of PEPE (nb-3, newbie desk)")["desk"], "nb-3")
        self.assertEqual(c("research", "graduate", "Strategy #4 graduated to Newbie (paper desk nb-4, 12 h): x")["kind"], "graduated")
        self.assertEqual(c("research", "graduate", "Newbie #3 finished its 12 h: awaiting your decision")["kind"], "awaiting")
        self.assertIsNone(c("research", "graduate", "Strategy #3 promoted to Promising Candidates: paper desk pc-3"))
        self.assertIsNone(c("strategy", "signal", "lab-4 -> BUY X: something"))


class Cursor(unittest.TestCase):
    def test_fresh_page_replays_nothing_then_sees_new_events(self):
        conn = fresh()
        conn.execute("DELETE FROM events")
        db.log_event(conn, "wallet", "close", "Paper SELL OLD (take profit) +0.300 SOL +80.0% · lab-4")
        conn.commit()
        from fastapi.testclient import TestClient
        from dashboard import app as appmod
        c = TestClient(appmod.app)
        first = c.get("/api/cues").json()
        self.assertEqual(first["cues"], [])  # the old big win is not replayed
        db.log_event(conn, "wallet", "open", "Paper BUY 0.05 SOL of NEW (lab-4, ×0.10)")
        db.log_event(conn, "research", "graduate", "Newbie #9 finished its 12 h: awaiting your decision")
        conn.commit()
        r = c.get(f"/api/cues?after={first['cursor']}&sv={first['sv']}").json()
        self.assertEqual([x["kind"] for x in r["cues"] if x["kind"] != "crash"], ["buy", "awaiting"])
        again = c.get(f"/api/cues?after={r['cursor']}&sv={r['sv']}").json()
        self.assertEqual([x for x in again["cues"] if x["kind"] != "crash"], [])


class PipelineSellLogged(unittest.TestCase):
    def test_book_close_logs_an_event(self):
        conn = fresh()
        pipeline.ensure(conn)
        conn.execute("DELETE FROM events")
        conn.execute("DELETE FROM pipeline_trades")
        conn.execute("INSERT INTO pipeline_trades(sid, desk, stage, mint, symbol, status, entry_ts, entry_price, size_sol, fee_sol, params) "
                     "VALUES (1,'nb-1','newbie','M','PEPE','open',?,1.0,0.5,0.0,'{}')", (time.time() - 60,))
        t = conn.execute("SELECT * FROM pipeline_trades").fetchone()
        pipeline.book_close(conn, t, 1.2, 50000, "take profit", time.time())
        msg = conn.execute("SELECT message FROM events ORDER BY id DESC LIMIT 1").fetchone()[0]
        from dashboard.app import classify_cue
        cue = classify_cue("research", "pipeline", msg)
        self.assertEqual((cue["kind"], cue["desk"]), ("win", "nb-1"))
        conn.rollback()


if __name__ == "__main__":
    unittest.main()
