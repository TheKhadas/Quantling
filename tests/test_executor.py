"""Execution layer: fee model, sell-route skip, order state machine, dryrun accounting, kill switch and halts."""
import time
import unittest

from tests.helpers import fresh

from bot import config, db, executor, fees, quotes


def clean(conn):
    fees.ensure(conn)
    executor.ensure(conn)
    config.WATCH_ON = False  # tests that want the watcher / entry check turn them on
    config.ENTRY_CHECK = False
    config.BAL_REFRESH_S = 0  # tests change the fake wallet between passes: read it every time
    config.LIVE_MIN_LIQ_USD = {}  # the liquidity floor has its own tests
    for t in ("orders", "exec_modes", "heartbeat", "kv", "trades", "tokens", "events"):
        conn.execute(f"DELETE FROM {t}")
    conn.commit()
    executor.set_kill(False)
    if executor.flatten_path().exists():
        executor.flatten_path().unlink()
    quotes._route_cache.clear()


def beat_now(conn):
    db.beat(conn, "collector")


def q_ok(out, impact=0.001, label="Raydium"):
    return {"status": "ok", "error": None, "data": {"outAmount": str(int(out)), "priceImpactPct": str(impact),
                                                    "routePlan": [{"swapInfo": {"label": label}}]}}


def paper_trade(conn, desk="lab-4", mint="MINTA", entry_ts=None, size=0.5, qty=1_000_000, status="open",
                entry=1.0, exit_=None, pnl=None):
    entry_ts = entry_ts or time.time()
    conn.execute("INSERT OR IGNORE INTO tokens(mint, symbol, pair_created_at, status) VALUES (?,?,?,?)",
                 (mint, mint[:4], entry_ts - 3600, "traded"))
    cur = conn.execute("INSERT INTO trades(strategy, mint, symbol, status, entry_ts, entry_price, size_sol, qty_raw, "
                       "exit_ts, exit_price, pnl_sol, side) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                       (desk, mint, mint[:4], status, entry_ts, entry, size, str(qty),
                        entry_ts + 60 if status == "closed" else None, exit_, pnl, "long"))
    return cur.lastrowid


class Fees(unittest.TestCase):
    def test_new_pair_pays_50bps_old_pair_10bps_plus_network(self):
        now = time.time()
        self.assertEqual(fees.jup_bps(now - 3600, now), 50.0)
        self.assertEqual(fees.jup_bps(now - 30 * 3600, now), 10.0)
        self.assertEqual(fees.jup_bps(None, now), 50.0)  # unknown age counts as new
        self.assertAlmostEqual(fees.swap_fee(1.0, now - 3600, now), 0.005 + config.NETWORK_FEE_SOL)
        self.assertAlmostEqual(fees.swap_fee(1.0, now - 30 * 3600, now), 0.001 + config.NETWORK_FEE_SOL)

    def test_paper_close_takes_fees_off_pnl_only_for_new_trades(self):
        from bot.trader import PaperTrader
        conn = fresh()
        clean(conn)
        tr = PaperTrader.__new__(PaperTrader)
        tr.conn = conn
        now = time.time()
        conn.execute("INSERT INTO tokens(mint, symbol, pair_created_at) VALUES ('F1','F1',?)", (now - 3600,))
        old = conn.execute("INSERT INTO trades(strategy, mint, symbol, status, entry_ts, entry_price, size_sol, params, side) "
                           "VALUES ('d','F1','F1','open',?,1.0,1.0,'{}','long')", (now,)).lastrowid
        new = conn.execute("INSERT INTO trades(strategy, mint, symbol, status, entry_ts, entry_price, size_sol, params, side, fee_sol) "
                           "VALUES ('d','F1','F1','open',?,1.0,1.0,'{}','long',0.0055)", (now,)).lastrowid
        for tid in (old, new):
            t = conn.execute("SELECT * FROM trades WHERE id=?", (tid,)).fetchone()
            tr.close(t, 1.1, "take profit", 0)  # no liquidity reading: fill at the price itself
        o = conn.execute("SELECT pnl_sol, fee_sol FROM trades WHERE id=?", (old,)).fetchone()
        n = conn.execute("SELECT pnl_sol, fee_sol FROM trades WHERE id=?", (new,)).fetchone()
        self.assertAlmostEqual(o[0], 0.1)
        self.assertIsNone(o[1])  # closed the old way: no fee rewritten in
        exit_fee = 1.1 * 0.005 + config.NETWORK_FEE_SOL
        self.assertAlmostEqual(n[1], 0.0055 + exit_fee)
        self.assertAlmostEqual(n[0], 0.1 - 0.0055 - exit_fee)


class SellRoute(unittest.TestCase):
    def setUp(self):
        quotes._route_cache.clear()
        self._q = quotes.quote

    def tearDown(self):
        quotes.quote = self._q
        quotes._route_cache.clear()

    def test_no_route_skips(self):
        quotes.quote = lambda c, i, o, a, *k, **kw: {"status": "no_route", "data": None, "error": "COULD_NOT_FIND_ANY_ROUTE"}
        r = quotes.sell_route(None, "X", 0.5)
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], "no_route")

    def test_high_impact_skips_low_impact_passes(self):
        quotes.quote = lambda c, i, o, a, *k, **kw: q_ok(1000, impact=0.08 if i != quotes.SOL_MINT else 0.001)
        r = quotes.sell_route(None, "HI", 0.5)
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], "impact")
        quotes.quote = lambda c, i, o, a, *k, **kw: q_ok(1000, impact=0.01)
        self.assertTrue(quotes.sell_route(None, "LO", 0.5)["ok"])

    def test_api_error_does_not_block_and_is_not_cached(self):
        calls = []

        def err(c, i, o, a, *k, **kw):
            calls.append(1)
            return {"status": "error", "data": None, "error": "HTTP 429"}
        quotes.quote = err
        self.assertTrue(quotes.sell_route(None, "E", 0.5)["ok"])
        quotes.sell_route(None, "E", 0.5)
        self.assertEqual(len(calls), 2)

    def test_result_is_cached(self):
        calls = []

        def ok(c, i, o, a, *k, **kw):
            calls.append(1)
            return q_ok(1000)
        quotes.quote = ok
        quotes.sell_route(None, "C", 0.5)
        r = quotes.sell_route(None, "C", 0.5)
        self.assertTrue(r.get("cached"))
        self.assertEqual(len(calls), 2)  # one buy + one sell quote, then the cache


class StateMachine(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        clean(self.conn)

    def test_allowed_path_and_illegal_moves(self):
        c = self.conn
        oid = executor.create_order(c, strategy="d", mint="M", side="buy", mode="dryrun", size_sol=0.05)
        with self.assertRaises(executor.OrderStateError):
            executor.transition(c, oid, "dryrun_ok")  # must be quoted first
        executor.transition(c, oid, "quoted", quoted_out="5")
        executor.transition(c, oid, "dryrun_ok")
        with self.assertRaises(executor.OrderStateError):
            executor.transition(c, oid, "dryrun_fail")  # terminal
        o = c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        self.assertEqual(o["state"], "dryrun_ok")
        self.assertIsNotNone(o["ts_quoted"])
        self.assertIsNotNone(o["ts_done"])

    def test_live_mode_is_guarded(self):
        from bot import signer, migrate
        real = signer.available
        migrate.SCORE_FN = lambda: {"lab-4": {"score": 69}, "lab-325": {"score": 40}}
        try:
            signer.available = lambda: False
            with self.assertRaises(RuntimeError):  # no wallet yet
                executor.set_mode(self.conn, "lab-4", "live")
            signer.available = lambda: True
            with self.assertRaises(ValueError):  # only desks scoring >= MIGRATE_MIN_SCORE may go live
                executor.set_mode(self.conn, "lab-325", "live")
        finally:
            signer.available = real
            migrate.SCORE_FN = None
        with self.assertRaises(ValueError):
            executor.set_mode(self.conn, "lab-4", "yolo")
        self.assertEqual(executor.mode_of(self.conn, "nobody"), "paper")


class DryRun(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        clean(self.conn)
        executor.set_mode(self.conn, "lab-4", "dryrun")
        self.conn.execute("UPDATE exec_modes SET ts=?", (time.time() - 60,))
        beat_now(self.conn)
        self.conn.commit()

    def run_with(self, fn):
        return executor.run_once(self.conn, executor.DryRunExecutor(quote_fn=fn))

    def test_round_trip_records_gap_fees_and_pnl(self):
        c = self.conn
        tid = paper_trade(c, qty=1_000_000, size=0.5)  # paper: 0.5 SOL -> 1e6 raw = 5e-7 SOL/raw
        r = self.run_with(lambda i, o, a: q_ok(110_000))  # live: 0.05 SOL -> 110k raw (10% more coins per SOL)
        self.assertEqual(r["entries"], 1)
        b = c.execute("SELECT * FROM orders WHERE side='buy'").fetchone()
        self.assertEqual(b["state"], "dryrun_ok")
        self.assertAlmostEqual(b["gap_bps"], 1000, places=3)
        self.assertAlmostEqual(b["fee_sol"], 0.05 * 0.005 + config.NETWORK_FEE_SOL)  # pair 1 h old: new-token fee
        # paper closes +20%; real sell quote gives back 0.06 SOL
        c.execute("UPDATE trades SET status='closed', exit_ts=?, exit_price=1.2, pnl_sol=0.1 WHERE id=?", (time.time(), tid))
        r = self.run_with(lambda i, o, a: q_ok(60_000_000))
        self.assertEqual(r["exits"], 1)
        s = c.execute("SELECT * FROM orders WHERE side='sell'").fetchone()
        fee_out = 0.06 * 0.005 + config.NETWORK_FEE_SOL
        self.assertAlmostEqual(s["pnl_sol"], 0.06 - 0.05 - b["fee_sol"] - fee_out)
        self.assertAlmostEqual(s["gap_bps"], 0.0, places=6)  # +20% both ways
        p = executor.panel(c)[0]
        self.assertEqual((p["name"], p["entries"], p["round_trips"]), ("lab-4", 1, 1))
        self.assertAlmostEqual(p["paper_ev"], 0.2)
        self.assertEqual(executor.book(c)["open"], 0)

    def test_failed_quote_is_dryrun_fail_and_three_pause_entries(self):
        c = self.conn
        for i in range(3):
            paper_trade(c, mint=f"F{i}")
        r = self.run_with(lambda i, o, a: {"status": "error", "data": None, "error": "HTTP 500"})
        self.assertEqual(r["failed"], 3)
        st = executor.halt_state(c)
        self.assertTrue(st["halted"])
        self.assertIn("failed quotes", " ".join(st["reasons"]))
        paper_trade(c, mint="LATE")
        r = self.run_with(lambda i, o, a: q_ok(1000))
        self.assertEqual((r["entries"], r["refused"]), (0, 1))

    def test_max_open_limit_refuses(self):
        c = self.conn
        for i in range(config.LIVE_MAX_OPEN + 1):
            paper_trade(c, mint=f"O{i}")
        r = self.run_with(lambda i, o, a: q_ok(1000))
        self.assertEqual(r["entries"], config.LIVE_MAX_OPEN)
        self.assertEqual(r["refused"], 1)
        self.assertIn("max open", c.execute("SELECT error FROM orders WHERE state='refused'").fetchone()[0])

    def test_stuck_sell_counts_as_total_loss_after_three_tries(self):
        c = self.conn
        tid = paper_trade(c)
        self.run_with(lambda i, o, a: q_ok(1000))
        c.execute("UPDATE trades SET status='closed', exit_ts=?, exit_price=0, pnl_sol=-0.5 WHERE id=?", (time.time(), tid))
        no = lambda i, o, a: {"status": "no_route", "data": None, "error": "no route"}
        t0 = time.time()
        for k in range(3):
            executor.run_once(c, executor.DryRunExecutor(quote_fn=no), now=t0 + k * 40)
        s = c.execute("SELECT * FROM orders WHERE side='sell' ORDER BY id DESC").fetchone()
        self.assertIn("gave up", s["note"])
        self.assertLess(s["pnl_sol"], -0.05)
        self.assertEqual(executor.book(c, t0 + 120)["open"], 0)


class KillSwitch(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        clean(self.conn)
        executor.set_mode(self.conn, "lab-4", "dryrun")
        self.conn.execute("UPDATE exec_modes SET ts=?", (time.time() - 60,))
        beat_now(self.conn)
        self.conn.commit()

    def tearDown(self):
        executor.set_kill(False)

    def test_kill_refuses_entries_but_exits_still_quote(self):
        c = self.conn
        tid = paper_trade(c, mint="K1")
        executor.run_once(c, executor.DryRunExecutor(quote_fn=lambda i, o, a: q_ok(1000)))
        executor.set_kill(True, "test")
        self.assertTrue(executor.killed())
        paper_trade(c, mint="K2")
        c.execute("UPDATE trades SET status='closed', exit_ts=?, exit_price=1.0, pnl_sol=0 WHERE id=?", (time.time(), tid))
        r = executor.run_once(c, executor.DryRunExecutor(quote_fn=lambda i, o, a: q_ok(50_000_000)))
        self.assertEqual((r["entries"], r["refused"], r["exits"]), (0, 1, 1))
        self.assertIn("kill switch", c.execute("SELECT error FROM orders WHERE state='refused'").fetchone()[0])
        executor.set_kill(False)
        self.assertIsNone(executor.killed())

    def test_stale_collector_heartbeat_halts(self):
        c = self.conn
        c.execute("UPDATE heartbeat SET ts=? WHERE stage='collector'", (time.time() - 300,))
        st = executor.halt_state(c)
        self.assertTrue(st["halted"])
        self.assertIn("heartbeat", st["reasons"][0])

    def test_flatten_is_logged_and_cleared(self):
        c = self.conn
        executor.request_flatten("test")
        executor.run_once(c, executor.DryRunExecutor(quote_fn=lambda i, o, a: q_ok(1000)))
        self.assertFalse(executor.flatten_path().exists())
        self.assertTrue(c.execute("SELECT 1 FROM events WHERE kind='flatten'").fetchone())

    def test_daily_loss_and_hard_stop(self):
        c = self.conn
        old = config.LIVE_DAILY_LOSS_SOL
        config.LIVE_DAILY_LOSS_SOL = 0.07  # the limit is off by default now; check it still works when set
        self.addCleanup(setattr, config, "LIVE_DAILY_LOSS_SOL", old)
        now = time.time()
        c.execute("INSERT INTO orders(side, mode, state, pnl_sol, ts_done) VALUES ('sell','dryrun','dryrun_ok',?,?)",
                  (-config.LIVE_DAILY_LOSS_SOL - 0.001, now))
        self.assertIn("daily loss", " ".join(executor.halt_state(c, now)["reasons"]))
        c.execute("INSERT INTO orders(side, mode, state, pnl_sol, ts_done) VALUES ('sell','dryrun','dryrun_ok',?,?)",
                  (-config.LIVE_HARD_STOP_SOL, now - 3 * 86400))
        self.assertIn("hard stop", " ".join(executor.halt_state(c, now)["reasons"]))


if __name__ == "__main__":
    unittest.main()
