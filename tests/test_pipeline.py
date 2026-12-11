"""Graduation pipeline: checks, rug-aware adjustment, 12 h newbie expiry, promote, drop + blacklist, retire,
the paper-only guard, the paper desks and the dashboard endpoints."""
import ast
import json
import random
import time
import unittest
from pathlib import Path

from tests.helpers import fresh

from bot import config, executor, migrate, pipeline, research, strategies

H = 3600.0


def clean(conn):
    pipeline.ensure(conn)
    executor.ensure(conn)
    for t in ("pipeline_strategies", "pipeline_trades", "pipeline_research", "pipeline_blacklist", "exec_modes",
              "orders", "trades", "events", "snapshots", "tokens", "kv"):
        conn.execute(f"DELETE FROM {t}")
    conn.commit()


def tr(ret, ts, reason="take profit", mint="M"):
    return {"mint": mint, "entry_ts": ts, "exit_ts": ts + 300, "ret": ret, "pnl": ret * 0.5, "reason": reason,
            "rug": pipeline.is_rug(ret, reason)}


NO_HC = {"gap": 0.0, "hidden_rug": 0.0}
NOON = 1796900000.0 - (1796900000.0 % 86400) + 8 * H  # 10:00 EET (UTC+2), outside the 19-22h rug peak


def good_trades(n_in=30, n_out=12, t0=NOON):
    """Steady winners and losers, +4.5% a trade on average, spread over the day but not in the rug-peak hours."""
    out_in, out_out = [], []
    for i in range(n_in + n_out):
        ret = 0.12 if i % 3 else -0.08
        ts = t0 + (i % 6) * 600 + (i // 6) * 86400
        (out_in if i < n_in else out_out).append(tr(ret, ts, mint=f"M{i}"))
    return out_in, out_out


def idea(rules=None, base=None, **p):
    rules = rules or [["change_h1", ">", 15.0]]
    params = dict({"take_profit": 0.5, "stop_loss": 0.15, "trailing_stop": 0.12, "max_hold_min": 30, "rules": rules}, **p)
    if base:
        params["base"] = base
    return {"base": base, "rules": rules, "params": params}


class Checks(unittest.TestCase):
    def test_good_strategy_passes_everything(self):
        tin, tout = good_trades()
        checks, m = pipeline.run_checks(tin, tout, NO_HC, control=-0.05)
        self.assertTrue(all(c["ok"] for c in checks), [c for c in checks if not c["ok"]])
        self.assertEqual(m["n"], 42)
        self.assertEqual({c["key"] for c in checks},
                         {"edge", "min_trades", "expectancy", "top5", "walk_forward", "drawdown", "rug_rate",
                          "rug_hours", "unique"})

    def failed(self, tin, tout, hc=NO_HC, **kw):
        checks, _ = pipeline.run_checks(tin, tout, hc, **kw)
        return {c["key"] for c in checks if not c["ok"]}

    def test_too_few_trades(self):
        tin, tout = good_trades(10, 3)
        self.assertIn("min_trades", self.failed(tin, tout))

    def test_rug_haircut_kills_a_thin_edge(self):
        tin, tout = good_trades()
        self.assertNotIn("expectancy", self.failed(tin, tout))
        # same trades, but 6% of "normal" paper trades were really rugs and the real fill is 2% worse
        self.assertIn("expectancy", self.failed(tin, tout, hc={"gap": 0.02, "hidden_rug": 0.06}))

    def test_rugs_count_as_minus_100(self):
        self.assertEqual(pipeline.adjust(0.5, True, NO_HC), -1.0)
        tin, tout = good_trades()
        for t in tin[:5]:
            t["ret"], t["reason"], t["rug"] = 0.3, "liquidity pulled", True  # booked as a win, really a rug
        f = self.failed(tin, tout)
        self.assertIn("rug_rate", f)
        self.assertIn("expectancy", f)

    def test_profit_from_a_few_outliers_fails_top5(self):
        tin = [tr(-0.05, NOON + i * 900, mint=f"A{i}") for i in range(30)]
        tout = [tr(-0.05, NOON + 86400 + i * 900, mint=f"B{i}") for i in range(10)] + [tr(5.0, NOON + 90000, mint="X"),
                                                                                         tr(4.0, NOON + 90100, mint="Y")]
        f = self.failed(tin, tout)
        self.assertNotIn("expectancy", f)
        self.assertIn("top5", f)

    def test_out_of_sample_collapse_fails(self):
        tin = [tr(0.10, NOON + i * 900, mint=f"A{i}") for i in range(30)]
        tout = [tr(-0.03, NOON + 86400 + i * 900, mint=f"B{i}") for i in range(10)]
        self.assertIn("walk_forward", self.failed(tin, tout))

    def test_drawdown_cap(self):
        rets = [0.5] * 25 + [-0.9] * 12 + [0.5] * 10
        tin = [tr(r, NOON + i * 900, mint=f"A{i}", reason="stop loss") for i, r in enumerate(rets[:35])]
        tout = [tr(r, NOON + 86400 + i * 900, mint=f"B{i}", reason="stop loss") for i, r in enumerate(rets[35:])]
        self.assertIn("drawdown", self.failed(tin, tout))
        self.assertAlmostEqual(pipeline.max_drawdown([-1.0, -1.0], equity=10, size=0.5), 0.1)

    def test_rug_peak_hours(self):
        tin, tout = good_trades()
        peak = NOON + 9.5 * H  # 19:30 EET
        self.assertEqual(pipeline.hour(peak), 19)
        tout += [tr(-0.4, peak + i * 60, mint=f"P{i}", reason="stop loss") for i in range(6)]
        self.assertIn("rug_hours", self.failed(tin, tout))

    def test_edge_over_no_rules(self):
        tin, tout = good_trades()
        self.assertIn("edge", self.failed(tin, tout, control=0.2))

    def test_duplicate_and_blacklist_fail_unique(self):
        tin, tout = good_trades()
        self.assertIn("unique", self.failed(tin, tout, dup={"id": 3, "stage": "newbie"}))
        self.assertIn("unique", self.failed(tin, tout, black={"fingerprint": "x"}))


class Helpers(unittest.TestCase):
    def test_near_duplicate(self):
        a = idea([["change_h1", ">", 15.0], ["liquidity", "<", 30000.0]])
        self.assertTrue(pipeline.near_duplicate(a, idea([["liquidity", "<", 33000.0], ["change_h1", ">", 17.0]])))
        self.assertFalse(pipeline.near_duplicate(a, idea([["change_h1", ">", 25.0], ["liquidity", "<", 30000.0]])))
        self.assertFalse(pipeline.near_duplicate(a, idea([["change_h1", "<", 15.0], ["liquidity", "<", 30000.0]])))
        self.assertFalse(pipeline.near_duplicate(a, idea(a["rules"], base="momentum_breakout")))

    def test_fingerprint_matches_research_key(self):
        i = idea([["zscore", "<", -1.0], ["change_h1", ">", 15.0]], base="momentum_breakout")
        self.assertEqual(pipeline.fingerprint(i["base"], i["rules"], i["params"]),
                         research.idea_key(i["base"], i["rules"], "long"))

    def test_rug_scan_finds_an_emptied_pool(self):
        t0 = NOON
        snaps = [{"ts": t0 + 15 * k, "price_usd": 1.0 + 0.01 * k, "liquidity_usd": 40000 if k < 6 else 0} for k in range(20)]
        trade = {"mint": "LIVE", "entry_ts": t0, "exit_ts": t0 + 15 * 19, "ret": 0.15, "pnl": 0.075, "reason": "take profit"}
        out = pipeline.rug_scan([trade], {"LIVE": snaps})
        self.assertEqual(out[0]["ret"], -1.0)
        self.assertTrue(out[0]["rug"])
        # history candles have no real liquidity reading: left alone
        h = pipeline.rug_scan([dict(trade, mint="h:X")], {"h:X": snaps})
        self.assertEqual(h[0]["ret"], 0.15)

    def test_untradeable_venue_trades_are_left_out(self):
        trade = {"mint": "F", "entry_ts": NOON, "exit_ts": NOON + 60, "ret": 1.3, "pnl": 0.65, "reason": "take profit"}
        skipped = []
        self.assertEqual(pipeline.rug_scan([trade], {"F": []}, {"F": "fluxbeam"}, {"fluxbeam"}, skipped), [])
        self.assertEqual(skipped, ["F"])

    def test_untradeable_venues_from_fill_sources(self):
        conn = fresh()
        clean(conn)
        now = time.time()
        for i in range(6):
            for dex, src in (("fluxbeam", "model"), ("pumpswap", "jupiter")):
                m = f"{dex}{i}"
                conn.execute("INSERT INTO tokens(mint, dex) VALUES (?,?)", (m, dex))
                conn.execute("INSERT INTO trades(strategy, mint, status, entry_ts, size_sol, fill_src) VALUES (?,?,?,?,?,?)",
                             ("x", m, "closed", now - 60, 0.5, src))
        conn.commit()
        bad = pipeline.untradeable_venues(conn)
        self.assertIn("fluxbeam", bad)
        self.assertNotIn("pumpswap", bad)

    def test_haircut_calibration(self):
        hc = pipeline.haircut_from([])
        self.assertAlmostEqual(hc["gap"], pipeline.GAP_DEFAULT)
        self.assertAlmostEqual(hc["hidden_rug"], pipeline.HIDDEN_RUG_DEFAULT)
        pairs = [(0.10, 0.13)] * 18 + [(-1.0, 0.25)] * 2  # 2 rugs paper never saw, real fills 3% worse
        hc = pipeline.haircut_from(pairs)
        self.assertGreater(hc["hidden_rug"], pipeline.HIDDEN_RUG_DEFAULT)
        self.assertGreater(hc["gap"], pipeline.GAP_DEFAULT)
        self.assertEqual(hc["hidden_n"], 2)

    def test_time_windows(self):
        self.assertFalse(pipeline.window_ok({"tod": "no_peak"}, NOON + 9.5 * H))  # 19:30
        self.assertTrue(pipeline.window_ok({"tod": "no_peak"}, NOON))           # 10:00
        self.assertFalse(pipeline.window_ok({"tod": "busy"}, NOON))
        self.assertTrue(pipeline.window_ok({"tod": "busy"}, NOON + 14 * H))     # 00:00
        self.assertTrue(pipeline.window_ok({}, NOON + 9.5 * H))


def grad(conn, now, rules=None):
    i = idea(rules)
    return pipeline.graduate(conn, i, "test", [{"key": "x", "label": "x", "ok": True, "value": "", "need": ""}], {}, now)


class Stages(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        clean(self.conn)

    def stage(self, sid):
        return self.conn.execute("SELECT stage FROM pipeline_strategies WHERE id=?", (sid,)).fetchone()[0]

    def open_trade(self, sid, desk, now):
        self.conn.execute("INSERT INTO pipeline_trades(sid, desk, stage, mint, symbol, status, entry_ts, entry_price, size_sol, "
                          "last_price, peak_price, fee_sol, params) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (sid, desk, "newbie", "MM", "MM", "open", now - 60, 1.0, 0.5, 1.2, 1.2, 0.001, json.dumps(idea()["params"])))
        self.conn.commit()

    def test_newbie_lives_exactly_12_hours(self):
        now = time.time()
        sid = grad(self.conn, now)
        r = self.conn.execute("SELECT * FROM pipeline_strategies WHERE id=?", (sid,)).fetchone()
        self.assertAlmostEqual(r["expires_ts"] - r["graduated_ts"], 12 * H)
        self.open_trade(sid, f"nb-{sid}", now)
        self.assertEqual(pipeline.expire(self.conn, now + 12 * H - 1), [])
        self.assertEqual(self.stage(sid), "newbie")
        self.assertEqual(pipeline.expire(self.conn, now + 12 * H), [sid])
        self.assertEqual(self.stage(sid), "awaiting")
        t = self.conn.execute("SELECT * FROM pipeline_trades WHERE desk=?", (f"nb-{sid}",)).fetchone()
        self.assertEqual(t["status"], "closed")  # it stops trading: open positions are closed
        self.assertIn("lifespan over", t["exit_reason"])
        d = pipeline.Desks(self.conn)
        self.assertNotIn(f"nb-{sid}", d.desks())  # and it gets no new trades

    def test_promote_during_and_after_lifespan(self):
        now = time.time()
        a, b = grad(self.conn, now), grad(self.conn, now, [["zscore", "<", -2.0]])
        self.open_trade(a, f"nb-{a}", now)
        pipeline.promote(self.conn, a, now + H)  # during the 12 h
        self.assertEqual(self.stage(a), "candidate")
        self.assertEqual(self.conn.execute("SELECT status FROM pipeline_trades WHERE desk=?", (f"nb-{a}",)).fetchone()[0], "closed")
        pipeline.expire(self.conn, now + 13 * H)
        self.assertEqual(self.stage(a), "candidate")  # a candidate has no lifespan
        pipeline.promote(self.conn, b, now + 14 * H)  # after it, while awaiting a decision
        self.assertEqual(self.stage(b), "candidate")
        self.assertEqual(set(pipeline.Desks(self.conn).desks()), {f"pc-{a}", f"pc-{b}"})
        with self.assertRaises(ValueError):
            pipeline.promote(self.conn, a)  # already a candidate

    def test_drop_is_permanent_and_blacklisted(self):
        now = time.time()
        sid = grad(self.conn, now, [["change_h1", ">", 15.0], ["liquidity", "<", 30000.0]])
        pipeline.drop(self.conn, sid, now)
        self.assertEqual(self.stage(sid), "dropped")
        with self.assertRaises(ValueError):
            pipeline.promote(self.conn, sid)
        with self.assertRaises(ValueError):
            pipeline.drop(self.conn, sid)
        same = idea([["liquidity", "<", 30000.0], ["change_h1", ">", 15.0]])
        near = idea([["change_h1", ">", 16.0], ["liquidity", "<", 31000.0]])
        other = idea([["zscore", "<", -2.0]])
        self.assertIsNotNone(pipeline.blacklisted(self.conn, same))
        self.assertIsNotNone(pipeline.blacklisted(self.conn, near))
        self.assertIsNone(pipeline.blacklisted(self.conn, other))
        # research skips the exact fingerprint before it even tests it
        self.assertIn(research.idea_key(None, same["rules"], "long"), pipeline.blacklist_keys(self.conn))

    def test_blacklisted_idea_never_graduates_again(self):
        now = time.time()
        sid = grad(self.conn, now)
        pipeline.drop(self.conn, sid, now)
        tin, tout = good_trades()
        i = idea()
        checks, _ = pipeline.run_checks(tin, tout, NO_HC, -0.05, pipeline.duplicate_of(self.conn, i),
                                        pipeline.blacklisted(self.conn, i))
        self.assertFalse(next(c for c in checks if c["key"] == "unique")["ok"])

    def test_retire_candidate(self):
        now = time.time()
        sid = grad(self.conn, now)
        with self.assertRaises(ValueError):
            pipeline.retire(self.conn, sid)  # newbies are dropped or promoted, not retired
        pipeline.promote(self.conn, sid, now)
        pipeline.retire(self.conn, sid, now + H)
        self.assertEqual(self.stage(sid), "retired")
        self.assertEqual(pipeline.Desks(self.conn).desks(), {})
        self.assertIsNone(pipeline.blacklisted(self.conn, idea()))  # retiring isn't blacklisting

    def test_views(self):
        now = time.time()
        a, b = grad(self.conn, now), grad(self.conn, now, [["zscore", "<", -2.0]])
        pipeline.promote(self.conn, b, now)
        v = pipeline.view_newbies(self.conn, now + 60)
        self.assertEqual([x["id"] for x in v["newbies"]], [a])
        self.assertAlmostEqual(v["newbies"][0]["remaining_s"], 12 * H - 60, delta=1)
        self.assertTrue(v["paper_only"])
        c = pipeline.view_candidates(self.conn, now)
        self.assertEqual([x["id"] for x in c["candidates"]], [b])
        self.assertIn("curve", c["candidates"][0]["desk"])


class PaperOnly(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        clean(self.conn)

    def test_set_mode_refuses_anything_but_paper(self):
        for name in ("nb-1", "pc-7"):
            for mode in ("dryrun", "live"):
                with self.assertRaises(pipeline.PaperOnlyError):
                    executor.set_mode(self.conn, name, mode)
            executor.set_mode(self.conn, name, "paper")  # paper is fine

    def test_executor_ignores_a_hand_written_mode(self):
        self.conn.execute("INSERT INTO exec_modes(strategy, mode, ts, note) VALUES ('pc-3','live',?,'hand-written')", (time.time(),))
        self.conn.execute("INSERT INTO exec_modes(strategy, mode, ts, note) VALUES ('nb-4','dryrun',?,'hand-written')", (time.time(),))
        self.conn.commit()
        self.assertNotIn("pc-3", executor.modes(self.conn))
        self.assertNotIn("nb-4", executor.modes(self.conn))
        self.assertEqual(executor.mode_of(self.conn, "pc-3"), "paper")
        self.assertEqual(executor.mode_of(self.conn, "nb-4"), "paper")

    def test_migrate_refuses_pipeline_desks(self):
        with self.assertRaises(ValueError) as e:
            migrate.activate(self.conn, "pc-3", "pc-3")
        self.assertIn("paper only", str(e.exception))

    def test_desk_trades_never_reach_the_trades_table(self):
        now = time.time()
        sid = grad(self.conn, now)
        run_desk(self.conn, now)
        self.assertGreater(self.conn.execute("SELECT COUNT(*) FROM pipeline_trades WHERE desk=?", (f"nb-{sid}",)).fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)

    def test_module_imports_nothing_that_can_trade(self):
        src = Path(pipeline.__file__).read_text()
        names = set()
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.ImportFrom):
                names |= {a.name for a in node.names} | {node.module or ""}
            elif isinstance(node, ast.Import):
                names |= {a.name for a in node.names}
        for bad in ("executor", "live", "signer", "wallet_setup", "withdraw", "migrate"):
            self.assertNotIn(bad, names)
        self.assertTrue(pipeline.PAPER_ONLY)


def run_desk(conn, now, quote_fn=None):
    """One desk cycle on a pumping coin with a fresh snapshot."""
    mint = "PUMP"
    conn.execute("INSERT OR IGNORE INTO tokens(mint, symbol, status, dex, pair_created_at) VALUES (?,?,?,?,?)",
                 (mint, "PUMP", "passed", "pumpswap", now - 3600))
    for k in range(10):
        conn.execute("INSERT INTO snapshots(mint, ts, price_usd, liquidity_usd, change_h1, change_m5, vol_m5, buys_m5, sells_m5) "
                     "VALUES (?,?,?,?,?,?,?,?,?)", (mint, now - 135 + 15 * k, 1.0 + 0.01 * k, 50000, 30.0, 5.0, 1000, 20, 10))
    conn.commit()
    d = pipeline.Desks(conn, quote_fn=quote_fn)
    return d, d.step(now)


class Desk(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        clean(self.conn)
        self._jf = config.JUPITER_FILLS

    def tearDown(self):
        config.JUPITER_FILLS = self._jf

    def test_buys_on_signal_and_takes_profit(self):
        now = time.time()
        sid = grad(self.conn, now)
        config.JUPITER_FILLS = 1
        d, n = run_desk(self.conn, now, quote_fn=lambda m, side, amt: {"cost": 0.01, "out": 1_000_000, "route": "x"})
        self.assertEqual(n, 1)
        t = self.conn.execute("SELECT * FROM pipeline_trades").fetchone()
        self.assertEqual((t["desk"], t["status"], t["fill_src"]), (f"nb-{sid}", "open", "jupiter"))
        # price runs past the +50% take profit: the sale is priced from the real (quoted) sell
        self.conn.execute("INSERT INTO snapshots(mint, ts, price_usd, liquidity_usd, change_h1) VALUES ('PUMP',?,?,?,?)",
                          (now + 15, 1.7, 60000, 40.0))
        self.conn.commit()
        d.quote_fn = lambda m, side, amt: {"cost": 0.01, "out": int(t["size_sol"] * 1.6 * 1e9), "route": "x"}
        d.step(now + 16)
        t = self.conn.execute("SELECT * FROM pipeline_trades").fetchone()
        self.assertEqual(t["status"], "closed")
        self.assertEqual(t["exit_reason"], "take profit")
        self.assertGreater(t["pnl_sol"], 0)
        self.assertEqual(t["rug"], 0)

    def test_no_real_route_no_buy(self):
        now = time.time()
        grad(self.conn, now)
        config.JUPITER_FILLS = 1
        _, n = run_desk(self.conn, now, quote_fn=lambda m, side, amt: None)
        self.assertEqual(n, 0)

    def test_untradeable_venue_is_skipped(self):
        now = time.time()
        grad(self.conn, now)
        config.JUPITER_FILLS = 0
        self.conn.execute("INSERT INTO tokens(mint, symbol, status, dex) VALUES ('PUMP','PUMP','passed','fluxbeam')")
        _, n = run_desk(self.conn, now)
        self.assertEqual(n, 0)

    def test_emptied_pool_books_minus_100_and_a_rug(self):
        now = time.time()
        sid = grad(self.conn, now)
        config.JUPITER_FILLS = 0
        d, n = run_desk(self.conn, now)
        self.assertEqual(n, 1)
        for k in range(1, 5):  # the pool reads empty for a minute, while the stale price looks fine
            self.conn.execute("INSERT INTO snapshots(mint, ts, price_usd, liquidity_usd) VALUES ('PUMP',?,?,?)",
                              (now + 15 * k, 1.2, 0))
        self.conn.commit()
        d.step(now + 61)
        t = self.conn.execute("SELECT * FROM pipeline_trades WHERE desk=?", (f"nb-{sid}",)).fetchone()
        self.assertEqual(t["status"], "closed")
        self.assertTrue(t["exit_reason"].startswith("liquidity pulled"))
        self.assertEqual(t["rug"], 1)
        self.assertLess(t["ret"], -0.99)
        self.assertEqual(pipeline.desk_stats(self.conn, f"nb-{sid}")["rugs"], 1)


class ResearchHook(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        clean(self.conn)
        self._ev, self._hp, self._cal = pipeline.evaluate, pipeline.honest_parts, pipeline.calibrate
        pipeline.calibrate = lambda conn=None: dict(NO_HC, n=0)

    def tearDown(self):
        pipeline.evaluate, pipeline.honest_parts, pipeline.calibrate = self._ev, self._hp, self._cal

    def test_graduates_only_when_every_check_passes(self):
        good, bad = idea(), idea([["zscore", "<", -2.0]])
        pipeline.honest_parts = lambda conn, pin, now, *a: ([{}], [{}])

        def fake_eval(p, pin, pout, hc, venues=None, bad_v=(), skipped=None):
            if not p["rules"]:  # the no-rules control
                return [tr(-0.05, NOON, mint="C")], []
            tin, tout = good_trades()
            if p["rules"] == bad["rules"]:
                tout = [dict(t, ret=-0.2) for t in tout]
            return tin, tout
        pipeline.evaluate = fake_eval
        res = {"why": None, "robust": 1.0}
        now = time.time()
        msgs = pipeline.research_hook(self.conn, [("random", None, good["rules"], good["params"], res),
                                                  ("random", None, bad["rules"], bad["params"], res)],
                                      [], [], [], random.Random(3), now)
        rows = self.conn.execute("SELECT * FROM pipeline_strategies").fetchall()
        self.assertEqual(len(rows), 1, msgs)  # the good idea; its time-of-day variant is a near-duplicate of it
        self.assertEqual(json.loads(rows[0]["rules"]), good["rules"])
        self.assertEqual(rows[0]["stage"], "newbie")
        self.assertEqual(len(msgs), 1)
        r = self.conn.execute("SELECT * FROM pipeline_research ORDER BY id").fetchall()
        self.assertEqual(len(r), 4)  # every evaluation is recorded with its checks
        failed = [x for x in r if x["rules"] == json.dumps(bad["rules"])]
        self.assertTrue(all(not x["passed"] for x in failed))
        self.assertTrue(all("Holds up out of sample" in x["failed"] for x in failed))
        self.assertEqual(len(json.loads(r[0]["checks"])), 9)


class Dashboard(unittest.TestCase):
    def test_endpoints(self):
        conn = fresh()
        clean(conn)
        from fastapi.testclient import TestClient
        from dashboard import app as appmod
        c = TestClient(appmod.app)
        now = time.time()
        sid = grad(conn, now)
        conn.commit()
        v = c.get("/api/grad/newbies").json()
        self.assertEqual(v["newbies"][0]["id"], sid)
        self.assertEqual(c.get("/api/grad/research").status_code, 200)
        r = c.post("/api/grad/drop", json={"id": sid})  # no confirmation: refused
        self.assertEqual(r.status_code, 400)
        r = c.post("/api/grad/promote", json={"id": sid})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(c.get("/api/grad/candidates").json()["candidates"][0]["id"], sid)
        self.assertEqual(c.post("/api/grad/retire", json={"id": sid, "confirm": True}).status_code, 200)
        sid2 = grad(conn, now, [["zscore", "<", -2.0]])
        conn.commit()
        self.assertEqual(c.post("/api/grad/drop", json={"id": sid2, "confirm": True}).status_code, 200)
        self.assertEqual(c.get("/api/grad/newbies").json()["dropped"][0]["id"], sid2)


if __name__ == "__main__":
    unittest.main()
