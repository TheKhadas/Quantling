"""Migrating: which desks may go live, activate/withdraw, auto-withdraw, withdraw-and-sell, shared live limits.
Jupiter, the RPC and the wallet are faked (tests/test_live.py): nothing touches the network or the Keychain."""
import time
import unittest

from tests.helpers import fresh
from tests.test_executor import beat_now, clean, paper_trade
from tests.test_live import L, Rig

from bot import config, executor, live, migrate, signer

SCORES = {"lab-4": {"score": 69}, "momentum_breakout": {"score": 69}, "lab-325": {"score": 62},
          "lab-307": {"score": 23}, "volume_spike": {"score": 19}, "lab-58": {"score": 58}}


class Base(unittest.TestCase):
    def setUp(self):
        self.c = fresh()
        clean(self.c)
        executor.ensure(self.c)
        beat_now(self.c)
        self.scores = dict(SCORES)
        migrate.SCORE_FN = lambda: self.scores
        self._avail = signer.available
        signer.available = lambda: True
        executor.set_kill(False)
        self.wallet(0.45)
        self.c.commit()

    def tearDown(self):
        migrate.SCORE_FN = None
        signer.available = self._avail
        executor.set_kill(False)

    def wallet(self, value, ts=None):
        migrate._set_kv(self.c, "live_state", {"ts": ts or time.time(), "sol": value, "value": value})

    def log(self):
        return migrate._kv(self.c, migrate.LOG_KEY, [])


class Eligibility(Base):
    def test_list_and_almost_there(self):
        v = migrate.view(self.c)
        self.assertEqual([x["name"] for x in v["eligible"]], ["lab-4", "momentum_breakout", "lab-325"])
        self.assertEqual([x["name"] for x in v["almost"]], ["lab-58", "lab-307", "volume_spike"])
        self.assertEqual(v["min_score"], 60)
        self.assertEqual(v["limits"]["max_open"], config.LIVE_MAX_OPEN)
        self.assertEqual(v["eligible"][0]["blocked"], [])

    def test_refuses_under_60_and_without_typed_name(self):
        with self.assertRaises(ValueError) as e:
            migrate.activate(self.c, "lab-58", "lab-58")
        self.assertIn("under the 60", str(e.exception))
        with self.assertRaises(ValueError):  # the CLI path has the same gate
            executor.set_mode(self.c, "lab-307", "live")
        with self.assertRaises(ValueError):
            migrate.activate(self.c, "lab-4", "lab-")
        self.assertEqual(executor.mode_of(self.c, "lab-58"), "paper")

    def test_refuses_on_kill_hard_stop_or_low_wallet(self):
        executor.set_kill(True, "test")
        with self.assertRaises(ValueError) as e:
            migrate.activate(self.c, "lab-4", "lab-4")
        self.assertIn("kill switch", str(e.exception))
        executor.set_kill(False)
        self.wallet(0.15)
        with self.assertRaises(ValueError) as e:
            migrate.activate(self.c, "lab-4", "lab-4")
        self.assertIn("hard stop", str(e.exception))
        self.wallet(0.45, ts=time.time() - 600)
        with self.assertRaises(ValueError) as e:
            migrate.activate(self.c, "lab-4", "lab-4")
        self.assertIn("balance unknown", str(e.exception))
        self.assertEqual(executor.mode_of(self.c, "lab-4"), "paper")

    def test_activate_then_withdraw_is_logged_and_alerted(self):
        migrate.activate(self.c, "lab-325", "lab-325")
        self.assertEqual(executor.mode_of(self.c, "lab-325"), "live")
        migrate.withdraw(self.c, "lab-325")
        self.assertEqual(executor.mode_of(self.c, "lab-325"), "dryrun")
        self.assertEqual([e["action"] for e in self.log()], ["activate", "withdraw"])
        sent = []
        real = live.notify
        live.notify = lambda title, body, **k: sent.append(title)
        try:
            self.assertEqual(migrate.flush_alerts(self.c), 2)
            self.assertEqual(migrate.flush_alerts(self.c), 0)  # each entry pushed once
        finally:
            live.notify = real
        self.assertEqual(sent, ["LIVE ON: lab-325", "Live off: lab-325"])


class AutoWithdraw(Base):
    def test_score_under_55_goes_back_to_dryrun(self):
        migrate.activate(self.c, "lab-4", "lab-4")
        migrate.activate(self.c, "lab-325", "lab-325")
        self.scores["lab-325"] = {"score": 57}  # under the bar but above 55: stays live
        self.assertEqual(migrate.auto_withdraw(self.c), [])
        self.scores["lab-325"] = {"score": 54}
        self.assertEqual(migrate.auto_withdraw(self.c), ["lab-325"])
        self.assertEqual(executor.mode_of(self.c, "lab-325"), "dryrun")
        self.assertEqual(executor.mode_of(self.c, "lab-4"), "live")
        self.assertEqual(self.log()[-1]["action"], "auto-withdraw")
        # still listed while it has to be watched? no live positions: it drops to "almost there"
        v = migrate.view(self.c)
        self.assertNotIn("lab-325", [x["name"] for x in v["eligible"]])


class LiveDesks(Base):
    def setUp(self):
        super().setUp()
        migrate.activate(self.c, "lab-4", "lab-4")
        migrate.activate(self.c, "momentum_breakout", "momentum_breakout")
        self.c.execute("UPDATE exec_modes SET ts=? WHERE mode='live'", (time.time() - 60,))
        self.c.commit()

    def run_pass(self, rig):
        return executor.run_once(self.c, executor.DryRunExecutor(quote_fn=lambda i, o, a: None), live=rig.lx)

    def test_limits_are_shared_by_every_live_desk(self):
        rig = Rig()
        for desk, mint in (("lab-4", "A1"), ("momentum_breakout", "B1"), ("lab-4", "A2")):
            paper_trade(self.c, desk=desk, mint=mint)
        for mint in ("A1", "B1"):
            rig.expect(-int(0.0521 * L), mint, 100_000)
        r = self.run_pass(rig)
        self.assertEqual(r["live_entries"], 2)  # one per desk
        self.assertEqual(r["live_refused"], 1)  # the third hits max 2 open, across both desks
        self.assertIn("max open live positions (2/2)",
                      self.c.execute("SELECT error FROM orders WHERE mode='live' AND state='refused'").fetchone()[0])

    def test_withdraw_keeps_exits_and_sell_now_sells_only_that_desk(self):
        rig = Rig()
        paper_trade(self.c, desk="lab-4", mint="A1")
        paper_trade(self.c, desk="momentum_breakout", mint="B1")
        rig.pending["SIGNED1"] = (-int(0.0521 * L), None, 0)
        rig.pending["SIGNED2"] = (-int(0.0521 * L), None, 0)
        rig.rpc.tokens.update(A1=100_000, B1=100_000)  # both buys' coins (which desk buys first doesn't matter)
        self.run_pass(rig)
        self.assertEqual(live.book(self.c, 0.3)["open"], 2)
        # plain withdraw: no sell, position stays managed by the normal exits
        migrate.withdraw(self.c, "momentum_breakout")
        self.run_pass(rig)
        self.assertEqual(live.book(self.c, 0.3)["open"], 2)
        # withdraw and sell now: only lab-4's position is sold
        migrate.withdraw(self.c, "lab-4", sell_now=True)
        rig.expect(int(0.049 * L), "A1", -100_000)
        rig.rpc.deltas["CLOSESIG"] = {"sol": 2_039_280, "fee": 5000, "tokens": {}, "err": None}
        rig.rpc.on_chain["CLOSESIG"] = {"confirmed": True, "err": None}
        self.run_pass(rig)
        self.run_pass(rig)
        sells = self.c.execute("SELECT strategy, symbol, trigger FROM orders WHERE mode='live' AND side='sell'").fetchall()
        self.assertEqual([(s[0], s[1]) for s in sells], [("lab-4", "A1")])
        self.assertIn("withdrawn", sells[0][2])
        left = live.positions(self.c)
        self.assertEqual([p["strategy"] for p in left], ["momentum_breakout"])
        self.assertEqual(migrate.sell_desks(self.c), {})  # done, cleared
        self.assertFalse(executor.killed())  # unlike flatten, the kill switch stays off
        # the withdrawn desk with an open position is still listed, so it can be watched / sold
        self.scores["momentum_breakout"] = {"score": 40}
        self.assertIn("momentum_breakout", [x["name"] for x in migrate.view(self.c)["eligible"]])


if __name__ == "__main__":
    unittest.main()
