"""Control centre: paper-only actions, refusal of anything live, pause flags honoured, one aggregated view."""
import json
import time
import unittest

from tests.helpers import fresh

from bot import control


class Validate(unittest.TestCase):
    def test_refuses_anything_live(self):
        for a, t in [("enable_live", None), ("pause_desk", "live-desk"), ("restart_worker", "executor"),
                     ("pause_desk", "kill"), ("set_exec_mode", "lab-4"), ("pause_desk", "wallet"), ("delete_everything", None)]:
            self.assertIsNotNone(control.validate(a, t), (a, t))
        self.assertIsNone(control.validate("pause_desk", "lab-4"))
        self.assertIsNone(control.validate("restart_worker", "research"))
        self.assertIsNotNone(control.validate("pause_desk", None))


class Flags(unittest.TestCase):
    def test_pause_resume(self):
        conn = fresh()
        conn.execute("DELETE FROM kv WHERE key='control'")
        control.apply(conn, "pause_desk", "lab-4")
        self.assertTrue(control.paused(conn, "lab-4"))
        self.assertFalse(control.paused(conn, "lab-5"))
        control.apply(conn, "pause_all")
        self.assertTrue(control.paused(conn, "lab-5"))
        control.apply(conn, "resume_all")
        control.apply(conn, "resume_desk", "lab-4")
        self.assertFalse(control.paused(conn, "lab-4"))
        ev = conn.execute("SELECT COUNT(*) FROM events WHERE stage='control'").fetchone()[0]
        self.assertGreaterEqual(ev, 4)  # every action is logged
        with self.assertRaises(ValueError):
            control.apply(conn, "pause_desk", "live")
        conn.rollback()


class Endpoints(unittest.TestCase):
    def test_action_endpoint(self):
        conn = fresh()
        conn.execute("DELETE FROM kv WHERE key='control'")
        conn.commit()
        from fastapi.testclient import TestClient
        from dashboard import app as appmod
        c = TestClient(appmod.app)
        self.assertEqual(c.post("/api/control/action", json={"action": "pause_all"}).status_code, 400)  # no confirm
        self.assertEqual(c.post("/api/control/action", json={"action": "enable_live", "confirm": True}).status_code, 400)
        self.assertEqual(c.post("/api/control/action", json={"action": "restart_worker", "target": "executor", "confirm": True}).status_code, 400)
        r = c.post("/api/control/action", json={"action": "pause_desk", "target": "lab-7", "confirm": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("lab-7", json.loads(conn.execute("SELECT value FROM kv WHERE key='control'").fetchone()[0])["paused_desks"])
        c.post("/api/control/action", json={"action": "resume_desk", "target": "lab-7", "confirm": True})
        v = c.get("/api/control")
        self.assertEqual(v.status_code, 200, v.text)
        d = v.json()
        for k in ("workers", "memory", "equity", "desks", "funnel", "learning", "market", "feed", "control"):
            self.assertIn(k, d)
        self.assertTrue(d["paper_only"])
        self.assertNotIn("kill", json.dumps(d["control"]))


class TraderHonoursPause(unittest.TestCase):
    def test_pipeline_desks_skip_paused(self):
        import inspect
        from bot import pipeline, trader
        self.assertIn("control.paused", inspect.getsource(pipeline.Desks.step))
        from bot import deskstatus
        self.assertIn("deskstatus.status", inspect.getsource(trader))
        self.assertIn("control.paused", inspect.getsource(deskstatus.status))


if __name__ == "__main__":
    unittest.main()


class RiskPerTrade(unittest.TestCase):
    def test_stake_never_above_2pct(self):
        from bot import config, trader
        old = config.RISK_PER_TRADE
        try:
            config.RISK_PER_TRADE = 0.02
            self.assertAlmostEqual(trader.stake(10.0, 1.0), 0.2)
            self.assertAlmostEqual(trader.stake(10.0, 3.7), 0.2)     # smart money / tiers / EV can't push it above 2%
            self.assertAlmostEqual(trader.stake(10.0, 0.5), 0.1)     # they can shrink it
            self.assertAlmostEqual(trader.stake(15.0, 1.0), 0.3)     # compounds with equity
            self.assertAlmostEqual(trader.stake(10.0, 0.0), 0.01)    # no dust: 0.1% floor
            self.assertLessEqual(trader.stake(0.4, 0.0), 0.02 * 0.4)  # the floor never breaks the cap
            self.assertEqual(trader.stake(0.0, 1.0), 0.0)
        finally:
            config.RISK_PER_TRADE = old

    def test_size_for_capped(self):
        from bot import config, trader
        t = trader.PaperTrader.__new__(trader.PaperTrader)
        t.weight = lambda name, mult=1.0: 2.5 * mult
        t.realized = lambda name: 2.0
        t.pf = {"brakes": {"mult": 1.0}}
        old = config.RISK_PER_TRADE
        config.RISK_PER_TRADE = 0.02
        self.addCleanup(setattr, config, "RISK_PER_TRADE", old)
        cap = round(config.RISK_PER_TRADE * (config.START_EQUITY_SOL + 2.0), 4)
        self.assertEqual(t.size_for("lab-9", 1.0), cap)            # labs at the full 2% too
        self.assertLessEqual(t.size_for("x", 1.8), cap)             # a 1.8x smart-money boost is capped
        self.assertLess(t.size_for("x", 0.5), cap)                  # a rug-check halving still shrinks it


class Honest(unittest.TestCase):
    def test_bar_and_cost(self):
        from bot import honest
        conn = fresh()
        now = time.time()
        for i in range(200):  # 200 trades over 4 days, +0.02 each on a 0.2 stake
            conn.execute("INSERT INTO trades(strategy, mint, symbol, status, entry_ts, exit_ts, entry_price, size_sol, pnl_sol) "
                         "VALUES ('d1','m','S','closed',?,?,1,0.2,0.02)", (now - 4 * 86400 + i * 1700, now - 4 * 86400 + i * 1700 + 60))
        cost = {"rate": 0.05, "desks": {"d1": {"n": 30, "gap_bps": -50}}}
        r = honest.desk_report(conn, cost)["d1"]
        self.assertAlmostEqual(r["pnl"], 4.0, places=6)
        self.assertAlmostEqual(r["honest"], 4.0 - 200 * 0.2 * 0.05, places=6)   # raw kept, honest computed beside it
        self.assertTrue(r["go"], r["checks"])
        cost["rate"] = 0.2                                                       # real costs eat the edge: no-go
        self.assertFalse(honest.desk_report(conn, cost)["d1"]["go"])
        cost["rate"], cost["desks"] = 0.05, {}                                   # no dryrun quotes: no-go
        self.assertFalse(honest.desk_report(conn, cost)["d1"]["go"])
        conn.rollback()


class FixedStake(unittest.TestCase):
    def test_one_sol_capped_by_equity(self):
        from bot import config, trader
        t = trader.PaperTrader.__new__(trader.PaperTrader)
        t.weight = lambda name, mult=1.0: mult
        t.pf = {"brakes": {"mult": 1.0}}
        old = (config.RISK_PER_TRADE, config.STAKE_SOL, config.STAKE_MAX_SHARE)
        config.RISK_PER_TRADE, config.STAKE_SOL, config.STAKE_MAX_SHARE = 0.0, 1.0, 0.10
        try:
            t.realized = lambda name: 2.0                     # 12 SOL desk: full 1 SOL
            self.assertEqual(t.size_for("x", 3.0), 1.0)
            t.realized = lambda name: -4.0                    # 6 SOL desk: at most 10% = 0.6
            self.assertEqual(t.size_for("x"), 0.6)
            t.realized = lambda name: -12.0                   # broke desk: stakes nothing
            self.assertEqual(t.size_for("x"), 0.0)
        finally:
            config.RISK_PER_TRADE, config.STAKE_SOL, config.STAKE_MAX_SHARE = old

    def test_half_sol_max(self):
        from bot import config, trader
        t = trader.PaperTrader.__new__(trader.PaperTrader)
        t.weight = lambda name, mult=1.0: 2.5 * mult
        t.realized = lambda name: 2.0
        t.pf = {"brakes": {"mult": 1.0}}
        old = (config.RISK_PER_TRADE, config.STAKE_SOL)
        config.RISK_PER_TRADE, config.STAKE_SOL = 0.0, 0.5
        t.realized = lambda name: 2.0
        try:
            self.assertEqual(t.size_for("lab-9"), 0.5)       # every desk, labs included
            self.assertEqual(t.size_for("x", 1.8), 0.5)      # a boost can't go above 0.5 SOL
            self.assertEqual(t.size_for("x", 0.5), 0.25)     # rug-check halving still shrinks it
            t.pf = {"brakes": {"mult": 0.5}}
            self.assertEqual(t.size_for("x"), 0.25)          # account drawdown brake halves it
        finally:
            config.RISK_PER_TRADE, config.STAKE_SOL = old
