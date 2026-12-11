"""Manual sells (Open positions tab), dryrun-only limits, and the EV gate's significance test."""
import json
import time
import unittest

from tests.helpers import add_shadow, add_trade, fresh

from bot import config, ev, executor, fees, limits, manual, pipeline, quotes


def clean(conn):
    pipeline.ensure(conn)
    fees.ensure(conn)
    executor.ensure(conn)
    config.WATCH_ON = False
    config.ENTRY_CHECK = False
    config.LIVE_MIN_LIQ_USD = {}
    for t in ("pipeline_strategies", "pipeline_trades", "orders", "exec_modes", "heartbeat", "trades", "events", "kv",
              "tokens", "snapshots", "shadow_trades"):
        conn.execute(f"DELETE FROM {t}")
    conn.commit()
    executor.set_kill(False)
    quotes._route_cache.clear()


def open_trade(conn, desk="lab-4", mint="MT1"):
    now = time.time()
    conn.execute("INSERT OR IGNORE INTO tokens(mint, symbol, pair_created_at, status) VALUES (?,?,?,?)",
                 (mint, mint, now - 3600, "traded"))
    return conn.execute("INSERT INTO trades(strategy, mint, symbol, status, entry_ts, entry_price, size_sol, qty_raw, side) "
                        "VALUES (?,?,?,?,?,?,?,?,?)", (desk, mint, mint, "open", now, 1.0, 0.5, "1000", "long")).lastrowid


def open_pipe(conn, desk="nb-1", mint="PM1"):
    now = time.time()
    return conn.execute("INSERT INTO pipeline_trades(sid, desk, stage, mint, symbol, status, entry_ts, entry_price, size_sol, "
                        "last_price, peak_price, fee_sol, params) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (1, desk, "newbie", mint, mint, "open", now - 60, 1.0, 0.5, 1.1, 1.1, 0.001,
                         json.dumps({"take_profit": 0.5, "stop_loss": 0.2, "max_hold_min": 30}))).lastrowid


class ManualSell(unittest.TestCase):
    def setUp(self):
        self.c = fresh()
        clean(self.c)

    def test_request_is_queued_for_the_owning_worker(self):
        tid = open_trade(self.c)
        r = manual.request(self.c, "trades", tid)
        self.assertEqual((r["worker"], r["desk"]), ("trader", "lab-4"))
        self.assertIn(tid, manual.pending(self.c, "trades"))
        self.assertEqual(manual.pending(self.c, "pipeline_trades"), {})
        self.assertTrue(self.c.execute("SELECT 1 FROM events WHERE message LIKE 'Manual sell requested%'").fetchone())

    def test_closed_unknown_and_live_are_refused(self):
        tid = open_trade(self.c)
        self.c.execute("UPDATE trades SET status='closed' WHERE id=?", (tid,))
        with self.assertRaises(ValueError):
            manual.request(self.c, "trades", tid)
        with self.assertRaises(ValueError):
            manual.request(self.c, "trades", 99999)
        with self.assertRaises(ValueError):
            manual.request(self.c, "shadow_trades", 1)
        live = open_trade(self.c, desk="momentum_breakout", mint="LV")
        old = manual.live_desks
        manual.live_desks = lambda conn: {"momentum_breakout"}
        self.addCleanup(setattr, manual, "live_desks", old)
        with self.assertRaisesRegex(ValueError, "live"):
            manual.request(self.c, "trades", live)
        self.assertEqual(manual.pending(self.c, "trades"), {})

    def test_stale_and_already_closed_requests_are_dropped(self):
        tid = open_trade(self.c)
        manual.request(self.c, "trades", tid, now=time.time() - 2 * manual.STALE_S)
        self.assertEqual(manual.pending(self.c, "trades"), {})
        tid2 = open_trade(self.c, mint="MT2")
        manual.request(self.c, "trades", tid2)
        self.c.execute("UPDATE trades SET status='closed' WHERE id=?", (tid2,))
        manual.sweep(self.c, "trades")
        self.assertEqual(manual.pending(self.c, "trades"), {})

    def test_pipeline_desk_sells_on_its_own_exit_path(self):
        self.c.execute("INSERT INTO pipeline_strategies(id, stage, params, expires_ts) VALUES (1, 'newbie', '{}', ?)",
                       (time.time() + 3600,))
        tid = open_pipe(self.c)
        manual.request(self.c, "pipeline_trades", tid)
        d = pipeline.Desks(self.c)
        d.step()
        t = self.c.execute("SELECT * FROM pipeline_trades WHERE id=?", (tid,)).fetchone()
        self.assertEqual(t["status"], "closed")
        self.assertTrue(t["exit_reason"].startswith(manual.REASON))
        self.assertLess(t["pnl_sol"], 0.5 * 0.1 + 1e-9)  # booked through book_close: fees come off
        self.assertEqual(manual.pending(self.c, "pipeline_trades"), {})


def q_ok(out):
    return {"status": "ok", "error": None, "data": {"outAmount": str(int(out)), "priceImpactPct": "0.001",
                                                    "routePlan": [{"swapInfo": {"label": "Raydium"}}]}}


class DryrunLimits(unittest.TestCase):
    def setUp(self):
        self.c = fresh()
        clean(self.c)
        executor.set_mode(self.c, "lab-4", "dryrun")
        self.c.execute("UPDATE exec_modes SET ts=?", (time.time() - 60,))
        from bot import db
        db.beat(self.c, "collector")
        # the virtual dryrun book is nearly spent: below the fee reserve and past the hard stop
        self.c.execute("INSERT INTO orders(side, mode, state, pnl_sol, ts_done) VALUES ('sell','dryrun','dryrun_ok',?,?)",
                       (-(config.DRYRUN_BANKROLL_SOL - 0.06), time.time() - 3 * 86400))
        self.c.commit()
        self.old = (config.DRYRUN_STRICT_LIMITS, config.LIVE_HARD_STOP_SOL)
        config.LIVE_HARD_STOP_SOL = 0.15
        self.addCleanup(lambda: (setattr(config, "DRYRUN_STRICT_LIMITS", self.old[0]),
                                 setattr(config, "LIVE_HARD_STOP_SOL", self.old[1])))

    def test_dryrun_keeps_quoting_when_the_virtual_book_is_spent(self):
        config.DRYRUN_STRICT_LIMITS = 0
        open_trade(self.c, mint="D1")
        r = executor.run_once(self.c, executor.DryRunExecutor(quote_fn=lambda i, o, a: q_ok(1000)))
        self.assertEqual((r["entries"], r["refused"]), (1, 0))
        st = executor.halt_state(self.c)
        self.assertFalse(st["halted"])
        self.assertIn("reported only", " ".join(st["reasons"]))  # still shown, not enforced

    def test_strict_mode_enforces_them_like_before(self):
        config.DRYRUN_STRICT_LIMITS = 1
        open_trade(self.c, mint="D2")
        r = executor.run_once(self.c, executor.DryRunExecutor(quote_fn=lambda i, o, a: q_ok(1000)))
        self.assertEqual((r["entries"], r["refused"]), (0, 1))
        self.assertTrue(executor.halt_state(self.c)["halted"])

    def test_kill_switch_still_stops_dryrun(self):
        config.DRYRUN_STRICT_LIMITS = 0
        executor.set_kill(True, "test")
        self.addCleanup(executor.set_kill, False)
        open_trade(self.c, mint="D3")
        r = executor.run_once(self.c, executor.DryRunExecutor(quote_fn=lambda i, o, a: q_ok(1000)))
        self.assertEqual((r["entries"], r["refused"]), (0, 1))


class EvGateNoise(unittest.TestCase):
    def setUp(self):
        self.c = fresh()
        clean(self.c)

    def test_a_noisy_lead_does_not_switch_the_skip_off(self):
        now = time.time()
        for i in range(60):  # real trades around +1%, with the usual memecoin spread
            add_trade(self.c, "a", (0.6, -0.5, 0.0)[i % 3] - 0.023, now - 3600 - i * 60, mint=f"R{i}")
        for i in range(ev.GUARD_MIN):  # skipped buys around +8%, just as noisy
            add_shadow(self.c, "a", (0.7, -0.5, 0.05)[i % 3] + 0.0, now - 3600 - i * 60, mint=f"S{i}", blocked_by=ev.BLOCK)
        st = ev.self_check(self.c, prev={"gate": {"on": True}})
        self.assertTrue(st["gate"]["on"], st["gate"]["why"])
        self.assertIsNotNone(st["gate"]["se"])


class LimitSells(unittest.TestCase):
    def setUp(self):
        self.c = fresh()
        clean(self.c)
        self.old = (config.SELL_LIMIT, config.SELL_LIMIT_SLIP, config.SELL_LIMIT_FALLBACK_S)
        config.SELL_LIMIT, config.SELL_LIMIT_SLIP, config.SELL_LIMIT_FALLBACK_S = 1, 0.03, 120
        self.addCleanup(lambda: (setattr(config, "SELL_LIMIT", self.old[0]), setattr(config, "SELL_LIMIT_SLIP", self.old[1]),
                                 setattr(config, "SELL_LIMIT_FALLBACK_S", self.old[2])))

    def test_off_means_market(self):
        config.SELL_LIMIT = 0
        self.assertEqual(limits.check(self.c, "trades", 1, 0.5, 1.0, "stop loss"), (True, "stop loss"))

    def test_auto_exit_waits_then_falls_back_to_market(self):
        t0 = 1000.0
        self.assertTrue(limits.check(self.c, "trades", 1, 0.98, 1.0, "stop loss", t0)[0])  # within 3%
        self.assertFalse(limits.check(self.c, "trades", 2, 0.90, 1.0, "stop loss", t0)[0])
        self.assertIn(2, limits.waiting(self.c, "trades"))
        self.assertFalse(limits.check(self.c, "trades", 2, 0.90, 1.0, "stop loss", t0 + 60)[0])
        ok, why = limits.check(self.c, "trades", 2, 0.90, 1.0, "stop loss", t0 + 121)
        self.assertTrue(ok)
        self.assertIn("market", why)
        self.assertNotIn(2, limits.waiting(self.c, "trades"))

    def test_strict_never_falls_back(self):
        config.SELL_LIMIT_FALLBACK_S = 0
        self.assertFalse(limits.check(self.c, "trades", 3, 0.5, 1.0, "stop loss", 0.0)[0])
        self.assertFalse(limits.check(self.c, "trades", 3, 0.5, 1.0, "stop loss", 1e6)[0])
        self.assertTrue(limits.check(self.c, "trades", 5, 0.0, 1.0, "liquidity pulled", 0.0)[0])  # empty pool: book it

    def test_manual_limit_holds_until_reached(self):
        self.assertFalse(limits.check(self.c, "trades", 4, 1.05, 1.05, "manual sell", 0.0, limit=1.2)[0])
        self.assertFalse(limits.check(self.c, "trades", 4, 1.15, 1.15, "manual sell", 1e6, limit=1.2)[0])  # no fallback
        ok, why = limits.check(self.c, "trades", 4, 1.21, 1.21, "manual sell", 1e6 + 1, limit=1.2)
        self.assertTrue(ok)
        self.assertIn("limit", why)

    def test_pipeline_manual_limit_sell(self):
        self.c.execute("INSERT INTO pipeline_strategies(id, stage, params, expires_ts) VALUES (1, 'newbie', '{}', ?)",
                       (time.time() + 3600,))
        tid = open_pipe(self.c)  # last price 1.1, no snapshots: the no-data path books it without a limit check
        t = dict(self.c.execute("SELECT * FROM pipeline_trades WHERE id=?", (tid,)).fetchone())
        self.assertIsNone(pipeline.book_close(self.c, t, 1.1, None, "manual sell", time.time(), limit=2.0, check_limit=True))
        self.assertEqual(self.c.execute("SELECT status FROM pipeline_trades WHERE id=?", (tid,)).fetchone()[0], "open")
        self.assertIsNotNone(pipeline.book_close(self.c, t, 1.1, None, "manual sell", time.time(), limit=1.0, check_limit=True))
        self.assertEqual(self.c.execute("SELECT status FROM pipeline_trades WHERE id=?", (tid,)).fetchone()[0], "closed")

    def test_manual_sell_without_limit_is_market(self):
        self.assertEqual(limits.check(self.c, "trades", 9, 0.5, 1.0, "manual sell"), (True, "manual sell"))

    def test_manual_request_stores_the_limit(self):
        tid = open_trade(self.c)
        manual.request(self.c, "trades", tid, limit=1.5)
        self.assertEqual(manual.pending(self.c, "trades")[tid]["limit"], 1.5)
        with self.assertRaises(ValueError):
            manual.request(self.c, "trades", tid, limit=0)


class PipelineFastExits(unittest.TestCase):
    def setUp(self):
        self.c = fresh()
        clean(self.c)
        self.c.execute("INSERT INTO pipeline_strategies(id, stage, params, expires_ts) VALUES (1, 'newbie', '{}', ?)",
                       (time.time() + 3600,))
        self.c.commit()

    def _desks(self, px):
        d = pipeline.Desks(self.c) if hasattr(pipeline, "Desks") else None
        d.http = object()
        orig = pipeline.quotes_fetch if hasattr(pipeline, "quotes_fetch") else None
        from bot import quotes as qmod
        self.addCleanup(setattr, qmod, "fetch", qmod.fetch)
        qmod.fetch = lambda client, mints, pairs=None: {m: (px, 30000.0) for m in mints}
        d.quote = lambda *a, **k: None
        return d

    def test_stop_fires_on_live_price(self):
        tid = open_pipe(self.c)
        self.c.execute("UPDATE pipeline_trades SET params=?, entry_price=1.0, peak_price=1.0 WHERE id=?",
                       (json.dumps({"take_profit": 0.5, "stop_loss": 0.2, "trailing_stop": 0.3, "max_hold_min": 60}), tid))
        self.c.commit()
        d = self._desks(0.7)
        self.assertEqual(d.refresh_prices(), 1)
        r = self.c.execute("SELECT status, exit_reason FROM pipeline_trades WHERE id=?", (tid,)).fetchone()
        self.assertEqual((r[0], r[1]), ("closed", "stop loss"))

    def test_no_exit_just_updates_price(self):
        tid = open_pipe(self.c)
        self.c.execute("UPDATE pipeline_trades SET params=?, entry_price=1.0, peak_price=1.0 WHERE id=?",
                       (json.dumps({"take_profit": 0.5, "stop_loss": 0.2, "trailing_stop": 0.3, "max_hold_min": 60}), tid))
        self.c.commit()
        d = self._desks(1.05)
        self.assertEqual(d.refresh_prices(), 0)
        r = self.c.execute("SELECT status, last_price FROM pipeline_trades WHERE id=?", (tid,)).fetchone()
        self.assertEqual((r[0], round(r[1], 2)), ("open", 1.05))


if __name__ == "__main__":
    unittest.main()
