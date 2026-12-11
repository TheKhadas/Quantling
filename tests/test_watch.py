"""Fast exit watcher, entry checks, latency, exec DB and the non-blocking event writer (no network)."""
import json
import time
import unittest

from tests.helpers import fresh
from tests.test_executor import beat_now, clean, paper_trade, q_ok
from tests.test_live import L, Rig, live_desk

from bot import config, db, executor, live, quotes, watch

SOL = quotes.SOL_MINT


def quoter(buy_out=100_000, sell_sol=0.0495, sell_impact=0.001, sell_status="ok"):
    def f(inp, out, amount):
        if inp == SOL:
            return q_ok(buy_out)
        if sell_status != "ok":
            return {"status": sell_status, "data": None, "error": sell_status}
        return q_ok(sell_sol * 1e9 * amount / buy_out, impact=sell_impact)
    return f


def dry_desk(conn, name="lab-4"):
    conn.execute("INSERT OR REPLACE INTO exec_modes(strategy, mode, ts) VALUES (?,'dryrun',?)", (name, time.time() - 60))


class EntryCheck(unittest.TestCase):
    def test_passes_a_liquid_coin(self):
        ok, why, info = watch.entry_check("M", 0.05, quoter(sell_sol=0.049))
        self.assertTrue(ok)
        self.assertAlmostEqual(info["roundtrip"], -0.02, places=6)

    def test_refuses_high_sell_impact(self):
        ok, why, _ = watch.entry_check("M", 0.05, quoter(sell_impact=0.05))
        self.assertFalse(ok)
        self.assertIn("impact", why)

    def test_refuses_round_trip_loss(self):
        ok, why, _ = watch.entry_check("M", 0.05, quoter(sell_sol=0.047))  # -6%
        self.assertFalse(ok)
        self.assertIn("round trip", why)

    def test_refuses_no_sell_back_route(self):
        self.assertFalse(watch.entry_check("M", 0.05, quoter(sell_status="no_route"))[0])

    def test_api_error_does_not_block(self):
        self.assertTrue(watch.entry_check("M", 0.05, quoter(sell_status="error"))[0])


class DryrunWatcher(unittest.TestCase):
    def setUp(self):
        self.c = fresh()
        clean(self.c)
        dry_desk(self.c)
        beat_now(self.c)
        self.c.commit()
        config.ENTRY_CHECK = True
        config.WATCH_ON = True
        executor._watch_last.clear()

    def tearDown(self):
        config.ENTRY_CHECK = config.WATCH_ON = False

    def run_pass(self, fn, now=None):
        executor._watch_last.clear()
        return executor.run_once(self.c, executor.DryRunExecutor(quote_fn=fn), now=now)

    def test_entry_check_refusal_is_logged_with_reason(self):
        paper_trade(self.c, mint="THIN")
        r = self.run_pass(quoter(sell_sol=0.04))
        self.assertEqual(r["refused"], 1)
        self.assertIn("entry check", self.c.execute("SELECT error FROM orders").fetchone()[0])

    def test_latency_recorded(self):
        paper_trade(self.c, mint="FAST", entry_ts=time.time() - 1.5)
        self.run_pass(quoter())
        lat = self.c.execute("SELECT lat_s FROM orders WHERE side='buy'").fetchone()[0]
        self.assertTrue(1.4 < lat < 5)

    def test_real_value_past_stop_sells_early_once(self):
        tid = paper_trade(self.c, mint="DROP")
        self.c.execute("UPDATE trades SET params=? WHERE id=?", (json.dumps({"stop_loss": 0.15}), tid))
        self.run_pass(quoter())                                   # buy
        r = self.run_pass(quoter(sell_sol=0.04))                  # real value -20%: out
        self.assertEqual(r["exits"], 1)
        s = self.c.execute("SELECT trigger, state, pnl_sol FROM orders WHERE side='sell'").fetchone()
        self.assertIn("real sell value", s[0])
        self.assertEqual(s[1], "dryrun_ok")
        # paper closes later: no second sell
        self.c.execute("UPDATE trades SET status='closed', exit_ts=?, exit_price=0.7, pnl_sol=-0.15 WHERE id=?", (time.time(), tid))
        self.run_pass(quoter())
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM orders WHERE side='sell'").fetchone()[0], 1)

    def test_small_dip_holds(self):
        paper_trade(self.c, mint="DIP")
        self.run_pass(quoter())
        self.assertEqual(self.run_pass(quoter(sell_sol=0.046))["exits"], 0)  # -8% vs a 15% stop

    def test_liquidity_pull_sells(self):
        now = time.time()
        paper_trade(self.c, mint="PULL")
        self.c.execute("INSERT INTO snapshots(mint, ts, liquidity_usd) VALUES ('PULL', ?, 20000)", (now - 5,))
        self.run_pass(quoter())
        self.c.execute("INSERT INTO snapshots(mint, ts, liquidity_usd) VALUES ('PULL', ?, 4000)", (now + 1,))
        self.run_pass(quoter())  # the real quote is still healthy (-1%): a data glitch, hold
        self.assertIsNone(self.c.execute("SELECT trigger FROM orders WHERE side='sell'").fetchone())
        self.run_pass(quoter(sell_sol=0.0445))  # quote confirms it (-11%, above the 15% stop): out
        self.assertIn("liquidity down 80%", self.c.execute("SELECT trigger FROM orders WHERE side='sell'").fetchone()[0])


class LiveWatcher(unittest.TestCase):
    def setUp(self):
        self.c = fresh()
        clean(self.c)
        live_desk(self.c)
        beat_now(self.c)
        self.c.commit()
        config.ENTRY_CHECK = True
        config.WATCH_ON = True

    def tearDown(self):
        config.ENTRY_CHECK = config.WATCH_ON = False

    def test_live_sells_on_trigger_while_paper_still_open(self):
        rig = Rig()
        paper_trade(self.c, mint="LW")
        rig.expect(-int(0.0521 * L), "LW", 100_000)
        executor.run_once(self.c, executor.DryRunExecutor(quote_fn=quoter()), live=rig.lx)
        self.assertEqual(live.book(self.c, 0.3)["open"], 1)
        rig.sell_value = 0.03  # real value -42%
        rig.lx.watched.clear()
        rig.expect(int(0.03 * L), "LW", -100_000)
        r = executor.run_once(self.c, executor.DryRunExecutor(quote_fn=quoter()), live=rig.lx)
        self.assertEqual(r["live_exits"], 1)
        s = self.c.execute("SELECT trigger, state FROM orders WHERE mode='live' AND side='sell'").fetchone()
        self.assertIn("real sell value", s[0])
        self.assertEqual(s[1], "reconciled")
        self.assertEqual(live.book(self.c, 0.3)["open"], 0)

    def test_live_entry_check_refuses(self):
        rig = Rig()
        rig.sell_value = 0.04  # instant round trip -20%
        paper_trade(self.c, mint="LE")
        r = executor.run_once(self.c, executor.DryRunExecutor(quote_fn=quoter()), live=rig.lx)
        self.assertEqual(r["live_refused"], 1)
        self.assertEqual((rig.n, rig.ultra.executes), (0, []))  # nothing signed or sent


class ExecDb(unittest.TestCase):
    def test_migration_and_side_writer(self):
        c = fresh()
        clean(c)
        executor.ensure(c)
        executor.create_order(c, strategy="lab-4", mint="M", side="buy", mode="dryrun")
        c.execute("INSERT OR REPLACE INTO exec_modes(strategy, mode, ts) VALUES ('lab-4','dryrun',1)")
        c.execute("INSERT OR REPLACE INTO kv(key, value) VALUES ('live_state', '{}')")
        c.commit()
        for f in (db.exec_path(), db.exec_path().with_name("exec.db-wal"), db.exec_path().with_name("exec.db-shm")):
            f.unlink(missing_ok=True)
        e = db.connect_exec()
        self.assertEqual(e.execute("SELECT COUNT(*) FROM main.orders").fetchone()[0], 1)
        self.assertEqual(executor.mode_of(e, "lab-4"), "dryrun")
        self.assertEqual(e.execute("SELECT value FROM main.kv WHERE key='live_state'").fetchone()[0], '{}')
        self.assertTrue(e.execute("SELECT 1 FROM trades LIMIT 1").fetchone() is None)  # resolves to bot.trades
        e.close()
        w = db.SideWriter()
        w.event("executor", "live", "hello")
        w.beat("executor", "ok", "fine")
        c.execute("INSERT INTO events(ts, stage, kind, message) VALUES (0,'x','y','z')")  # we hold the write lock
        self.assertFalse(w.flush(timeout=0.01))  # does not wait, keeps the queue
        c.commit()
        self.assertTrue(w.flush())
        self.assertEqual(c.execute("SELECT COUNT(*) FROM events WHERE message='hello'").fetchone()[0], 1)


class RpcHealth(unittest.TestCase):
    def test_host_hides_key_and_stats(self):
        from bot import solana_rpc

        class H:
            def post(self, url, json=None, timeout=None):
                class R:
                    def json(self_):
                        return {"result": {"value": 5}}
                return R()
        r = solana_rpc.RPC(H(), url="https://mainnet.helius-rpc.com/?api-key=SECRET")
        self.assertEqual(r.balance("x"), 5)
        h = r.health()
        self.assertEqual(h["host"], "mainnet.helius-rpc.com")
        self.assertNotIn("SECRET", str(h))
        self.assertEqual((h["calls"], h["errors"]), (1, 0))



class BackgroundQuotes(unittest.TestCase):
    def test_worker_fetches_and_hands_back(self):
        calls = []
        bg = watch.Background(lambda i, o, a: calls.append(a) or q_ok(a))
        self.assertIsNone(bg.take("k"))
        bg.submit("k", "M", 123)
        for _ in range(50):
            time.sleep(0.02)
            v = bg.take("k")
            if v:
                break
        self.assertEqual(v["data"]["outAmount"], "123")
        self.assertEqual(calls, [123])

    def test_exit_trigger_waits_for_background_quote(self):
        c = fresh()
        clean(c)
        tid = paper_trade(c, mint="BGQ")
        t = c.execute("SELECT * FROM trades WHERE id=?", (tid,)).fetchone()

        class Fake:
            def __init__(self):
                self.v, self.asked = None, []

            def take(self, k):
                return self.v

            def submit(self, k, m, a):
                self.asked.append(a)
        bg = Fake()
        self.assertEqual(watch.exit_trigger(c, t, 0.05, 1000, None, time.time(), bg=bg, key=1), (None, {"pending": True}))
        bg.v = q_ok(0.03e9)
        self.assertIn("real sell value", watch.exit_trigger(c, t, 0.05, 1000, None, time.time(), bg=bg, key=1)[0])
        self.assertEqual(bg.asked, [1000, 1000])


if __name__ == "__main__":
    unittest.main()
