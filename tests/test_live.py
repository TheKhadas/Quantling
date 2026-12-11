"""Live execution with Jupiter and the Solana RPC mocked: nothing here touches the network, a wallet or the Keychain."""
import time
import unittest

from tests.helpers import fresh
from tests.test_executor import beat_now, clean, paper_trade

from bot import config, executor, live

from solders.pubkey import Pubkey  # noqa: E402

ME = str(Pubkey.new_unique())
L = live.LAMPORTS


class FakeUltra:
    """Ultra order/execute. exec_plan: list of results for successive execute calls ("Success", "Failed", "timeout")."""
    def __init__(self, out=110_000, exec_plan=None, order_ok=True, outs=None):
        self.out, self.exec_plan, self.order_ok, self.outs = out, list(exec_plan or []), order_ok, list(outs or [])
        self.orders, self.executes = [], []

    def order(self, http, inp, out, amount, taker, slippage_bps=None):
        self.orders.append({"in": inp, "out": out, "amount": amount, "slip": slippage_bps})
        if not self.order_ok:
            return {"ok": False, "data": None, "error": "order HTTP 400: no route"}
        o = self.outs.pop(0) if self.outs else self.out
        return {"ok": True, "error": None, "data": {"transaction": "TX", "requestId": f"r{len(self.orders)}",
                                                     "outAmount": str(o), "priceImpactPct": "0.001", "slippageBps": slippage_bps,
                                                     "routePlan": [{"swapInfo": {"label": "Pump.fun Amm"}}]}}

    def execute(self, http, signed, request_id):
        self.executes.append((signed, request_id))
        st = self.exec_plan.pop(0) if self.exec_plan else "Success"
        return {"status": st, "signature": "SIG", "code": 0 if st == "Success" else -1,
                "error": None if st == "Success" else st, "data": {}}


class FakeRPC:
    """Wallet: SOL balance and token balances; transactions apply when they 'land'."""
    def __init__(self, sol=0.5, tokens=None, on_chain=None):
        self.sol = int(sol * L)
        self.tokens = dict(tokens or {})
        self.on_chain = dict(on_chain or {})  # sig -> status dict
        self.deltas = {}                      # sig -> deltas
        self.sent = []
        self.acct = {}

    def balance(self, pub):
        return self.sol

    def token_balances(self, owner):
        return {m: {"amount": a, "account": self.acct.setdefault(m, str(Pubkey.new_unique())), "decimals": 6, "program": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"}
                for m, a in self.tokens.items()}

    def sig_status(self, sig):
        return self.on_chain.get(sig)

    def tx_deltas(self, sig, owner):
        return self.deltas.get(sig)

    def latest_blockhash(self):
        return "11111111111111111111111111111111"

    def send(self, tx):
        self.sent.append(tx)
        return "CLOSESIG"


class Rig:
    """A LiveExecutor wired to fakes. Each signed swap gets its own signature; landing applies its balance change."""
    def __init__(self, ultra=None, rpc=None, quote_fn=None):
        self.ultra, self.rpc, self.n = ultra or FakeUltra(), rpc or FakeRPC(), 0
        self.sell_value = 0.0495  # what a coin->SOL quote of the held coins returns (SOL)
        self.pending = {}  # sig -> (sol change, mint, token change)
        self.lx = live.LiveExecutor(http=object(), rpc=self.rpc, ultra=self.ultra, sign=self.sign, build=self.build,
                                    pub=ME, sleep=lambda s: None, alert=self.alert,
                                    quote_fn=quote_fn or self.quote)
        self.alerts = []
        orig = self.ultra.execute

        def execute(http, signed, rid):
            r = orig(http, signed, rid)
            r["signature"] = signed
            if r["status"] == "Success":
                self.land(signed)
            return r
        self.ultra.execute = execute

    def quote(self, inp, out, amount):
        from tests.test_executor import q_ok
        return q_ok(100_000) if inp == live.quotes.SOL_MINT else q_ok(self.sell_value * 1e9)

    def sign(self, tx):
        self.n += 1
        return f"SIGNED{self.n}", f"SIGNED{self.n}"

    def build(self, ixs, bh):
        return "CLOSETX", "CLOSESIG"

    def alert(self, t, b):
        self.alerts.append(t)

    def expect(self, sol, mint, tok):
        """The next signed swap will move the wallet by these amounts when it lands."""
        self.pending[f"SIGNED{self.n + 1}"] = (sol, mint, tok)

    def land(self, sig):
        sol, mint, tok = self.pending.get(sig, (0, None, 0))
        self.rpc.sol += sol
        if mint:
            self.rpc.tokens[mint] = self.rpc.tokens.get(mint, 0) + tok
        self.rpc.on_chain[sig] = {"confirmed": True, "err": None}
        self.rpc.deltas[sig] = {"sol": sol, "fee": 5000, "tokens": {mint: tok} if mint else {}, "err": None}


def live_desk(conn):
    conn.execute("INSERT OR REPLACE INTO exec_modes(strategy, mode, ts) VALUES ('lab-4','live',?)", (time.time() - 60,))
    conn.commit()


class States(unittest.TestCase):
    def test_live_path_and_illegal_moves(self):
        c = fresh()
        clean(c)
        executor.ensure(c)
        oid = executor.create_order(c, strategy="lab-4", mint="M", side="buy", mode="live")
        for st in ("quoted", "signed", "sent", "expired", "landed", "reconciled"):
            executor.transition(c, oid, st)
        with self.assertRaises(executor.OrderStateError):
            executor.transition(c, oid, "landed")
        oid = executor.create_order(c, strategy="lab-4", mint="M", side="buy", mode="live")
        with self.assertRaises(executor.OrderStateError):
            executor.transition(c, oid, "sent")  # must be signed first


class LiveBuySell(unittest.TestCase):
    def setUp(self):
        self.c = fresh()
        clean(self.c)
        executor.ensure(self.c)
        live_desk(self.c)
        beat_now(self.c)
        self.c.commit()

    def run_pass(self, rig):
        return executor.run_once(self.c, executor.DryRunExecutor(quote_fn=lambda i, o, a: None), live=rig.lx)

    def test_round_trip_reconciles_real_fills_and_closes_account(self):
        c, rig = self.c, Rig()
        tid = paper_trade(c, mint="MEME", qty=1_000_000, size=0.5)  # paper: 2e6 coins per SOL
        rig.expect(-int(0.0521 * L), "MEME", 105_000)               # real: 0.05 SOL + rent + fee -> 105k coins
        r = self.run_pass(rig)
        self.assertEqual(r["live_entries"], 1)
        b = c.execute("SELECT * FROM orders WHERE mode='live' AND side='buy'").fetchone()
        self.assertEqual(b["state"], "reconciled")
        self.assertEqual((b["real_in_raw"], b["real_out_raw"]), (str(int(0.0521 * L)), "105000"))
        self.assertAlmostEqual(b["gap_bps"], 500, places=3)  # 2.1M vs 2.0M coins per SOL; rent + fee not in the price
        self.assertEqual(live.book(c, 0.28)["open"], 1)
        # paper sells: the live position is sold for real, the account closed, real P/L booked
        c.execute("UPDATE trades SET status='closed', exit_ts=?, exit_price=1.2, pnl_sol=0.1 WHERE id=?", (time.time(), tid))
        rig.expect(int(0.06 * L), "MEME", -105_000)
        rig.rpc.deltas["CLOSESIG"] = {"sol": 2_039_280, "fee": 5000, "tokens": {}, "err": None}
        rig.rpc.on_chain["CLOSESIG"] = {"confirmed": True, "err": None}
        r = self.run_pass(rig)
        self.assertEqual(r["live_exits"], 1)
        s = c.execute("SELECT * FROM orders WHERE mode='live' AND side='sell'").fetchone()
        self.assertEqual(s["state"], "reconciled")
        self.assertEqual(rig.ultra.orders[-1]["slip"], 1500)  # first sell try: 15% cap
        self.assertAlmostEqual(s["pnl_sol"], (0.06 * L - int(0.0521 * L) + 2_039_280) / L, places=9)
        self.assertIn("rent back", s["note"])  # the round trip's P/L gets the token account's rent back
        self.assertEqual(rig.rpc.sent, ["CLOSETX"])
        self.assertTrue(any(x.startswith("Live SELL MEME") for x in rig.alerts))
        self.assertEqual(live.book(c, 0.3)["open"], 0)
        p = [r for r in executor.panel(c) if r["mode"] == "live"][0]
        self.assertEqual((p["entries"], p["round_trips"]), (1, 1))

    def test_price_moved_is_requoted_once_then_skipped(self):
        c = self.c
        rig = Rig(ultra=FakeUltra(outs=[90_000, 90_000]))  # paper 100k per 0.05 SOL: 10% worse twice
        paper_trade(c, mint="MOVE", qty=1_000_000, size=0.5)
        r = self.run_pass(rig)
        self.assertEqual(r["live_refused"], 1)
        self.assertEqual(len(rig.ultra.orders), 2)
        self.assertEqual(rig.ultra.executes, [])
        self.assertIn("price moved", c.execute("SELECT error FROM orders WHERE mode='live'").fetchone()[0])

    def test_requote_recovers(self):
        c = self.c
        rig = Rig(ultra=FakeUltra(outs=[90_000, 99_000]))  # 1% worse on the re-quote: ok
        paper_trade(c, mint="REQ", qty=1_000_000, size=0.5)
        rig.expect(-int(0.0521 * L), "REQ", 99_000)
        self.assertEqual(self.run_pass(rig)["live_entries"], 1)

    def test_timeout_checks_chain_and_never_sends_a_second_transaction(self):
        c = self.c
        rig = Rig(ultra=FakeUltra(out=100_000, exec_plan=["timeout", "timeout", "timeout"]))
        paper_trade(c, mint="TO", qty=1_000_000, size=0.5)
        self.run_pass(rig)
        b = c.execute("SELECT * FROM orders WHERE mode='live' AND side='buy'").fetchone()
        self.assertEqual(b["state"], "expired")
        self.assertEqual({s for s, _ in rig.ultra.executes}, {"SIGNED1"})  # the same signed tx, every retry
        self.assertEqual(rig.n, 1)
        self.assertEqual(live.book(c, 0.3)["open"], 1)  # unknown = counted as open
        # it did land after all: the next pass finds it on chain and reconciles it, without buying again
        rig.expect(-int(0.0521 * L), "TO", 100_000)
        rig.land("SIGNED1")
        self.run_pass(rig)
        b = c.execute("SELECT * FROM orders WHERE mode='live' AND side='buy'").fetchone()
        self.assertEqual(b["state"], "reconciled")
        self.assertEqual(rig.n, 1)

    def test_sell_ladder_halves_then_stuck_alert(self):
        c = self.c
        rig = Rig(ultra=FakeUltra(out=100_000))
        tid = paper_trade(c, mint="STK", qty=1_000_000, size=0.5)
        rig.expect(-int(0.0521 * L), "STK", 100_000)
        self.run_pass(rig)
        c.execute("UPDATE trades SET status='closed', exit_ts=?, exit_price=0.5, pnl_sol=-0.25 WHERE id=?", (time.time(), tid))
        rig.ultra.exec_plan = ["Failed"] * 8
        t0 = time.time()
        for k in range(7):
            executor.run_once(c, executor.DryRunExecutor(quote_fn=lambda i, o, a: None), now=t0 + 70 * (k + 1), live=rig.lx)
        sells = c.execute("SELECT amount_raw, slippage_bps, state, note FROM orders WHERE mode='live' AND side='sell' "
                          "ORDER BY id").fetchall()
        self.assertEqual([s[1] for s in sells[:5]], [1500, 2500, 4000, 4000, 4000])
        self.assertEqual([s[0] for s in sells[:5]], ["100000", "100000", "100000", "50000", "50000"])
        self.assertEqual(sells[5][3], "stuck")
        self.assertEqual(rig.alerts, ["Live BUY STK", "Live sell stuck"])  # buy alert, then one stuck alert

    def test_kill_switch_and_limits_against_real_wallet(self):
        c = self.c
        rig = Rig()
        executor.set_kill(True, "test")
        paper_trade(c, mint="K1")
        r = self.run_pass(rig)
        self.assertEqual((r["live_entries"], r["live_refused"]), (0, 1))
        self.assertIn("kill switch", c.execute("SELECT error FROM orders WHERE mode='live'").fetchone()[0])
        executor.set_kill(False)
        rig.rpc.sol = int(0.07 * L)  # not enough for trade + rent + fees + 0.03 reserve
        hs, config.LIVE_HARD_STOP_WALLET_SOL = config.LIVE_HARD_STOP_WALLET_SOL, 0.0  # this test is about the reserve
        try:
            paper_trade(c, mint="K2")
            self.run_pass(rig)
        finally:
            config.LIVE_HARD_STOP_WALLET_SOL = hs
        self.assertIn("fee reserve", c.execute("SELECT error FROM orders WHERE mode='live' ORDER BY id DESC").fetchone()[0])

    def test_hard_stop_latches_until_rearmed(self):
        c = self.c
        rig = Rig(rpc=FakeRPC(sol=0.15))
        paper_trade(c, mint="H1")
        self.run_pass(rig)
        self.assertTrue(live.hard_stop(c))
        rig.rpc.sol = int(0.5 * L)
        rig.lx._bal = (0, None)
        paper_trade(c, mint="H2")
        self.run_pass(rig)
        self.assertIn("hard stop", c.execute("SELECT error FROM orders WHERE mode='live' ORDER BY id DESC").fetchone()[0])
        live.rearm(c)
        paper_trade(c, mint="H3")
        rig.expect(-int(0.0521 * L), "H3", 100_000)
        self.assertEqual(self.run_pass(rig)["live_entries"], 1)

    def test_max_two_open(self):
        c = self.c
        rig = Rig()
        for m in ("A1", "A2", "A3"):
            paper_trade(c, mint=m)
        for i in range(3):
            rig.pending[f"SIGNED{i + 1}"] = (-int(0.0521 * L), ("A1", "A2", "A3")[i], 100_000)
        r = self.run_pass(rig)
        self.assertEqual((r["live_entries"], r["live_refused"]), (2, 1))

    def test_flatten_sells_live_positions_and_kills(self):
        c = self.c
        rig = Rig()
        paper_trade(c, mint="F1")  # paper still open
        rig.expect(-int(0.0521 * L), "F1", 100_000)
        self.run_pass(rig)
        executor.request_flatten("test")
        rig.expect(int(0.049 * L), "F1", -100_000)
        self.run_pass(rig)
        self.assertTrue(executor.killed())
        self.assertEqual(c.execute("SELECT state FROM orders WHERE mode='live' AND side='sell'").fetchone()[0], "reconciled")
        self.assertEqual(live.book(c, 0.3)["open"], 0)
        executor.set_kill(False)

    def test_no_wallet_refuses_live_entries(self):
        c = self.c
        paper_trade(c, mint="NW")
        r = executor.run_once(c, executor.DryRunExecutor(quote_fn=lambda i, o, a: None), live=None)
        self.assertEqual(r["live_refused"], 1)


    def test_sent_order_left_by_a_crashed_pass_is_settled_from_the_chain(self):
        c, rig = self.c, Rig()
        tid = paper_trade(c, mint="CRS", qty=1_000_000, size=0.5)
        oid = executor.create_order(c, strategy="lab-4", mint="CRS", symbol="CRS", side="buy", mode="live",
                                    size_sol=0.05, amount_raw=str(int(0.05 * L)), paper_trade_id=tid)
        for st in ("quoted", "signed"):
            executor.transition(c, oid, st)
        executor.transition(c, oid, "sent", signature="SIGNED9", ts_sent=time.time() - 30)  # the pass died here
        rig.pending["SIGNED9"] = (-int(0.0521 * L), "CRS", 100_000)
        rig.land("SIGNED9")
        self.run_pass(rig)
        o = c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        self.assertEqual(o["state"], "reconciled")
        self.assertEqual(o["real_out_raw"], "100000")
        self.assertEqual(rig.n, 0)  # nothing re-signed or re-sent


class LiquidityFloor(unittest.TestCase):
    def setUp(self):
        self.c = fresh()
        clean(self.c)
        executor.ensure(self.c)
        live_desk(self.c)
        beat_now(self.c)
        config.LIVE_MIN_LIQ_USD = {"lab-4": 15000}

    def tearDown(self):
        config.LIVE_MIN_LIQ_USD = {}

    def test_thin_pool_skipped_live_thick_pool_bought(self):
        c, rig = self.c, Rig()
        now = time.time()
        c.execute("INSERT INTO snapshots(mint, ts, price_usd, liquidity_usd) VALUES ('THIN', ?, 1, 14200)", (now - 2,))
        c.execute("INSERT INTO snapshots(mint, ts, price_usd, liquidity_usd) VALUES ('THICK', ?, 1, 16000)", (now - 2,))
        paper_trade(c, mint="THIN", qty=1_000_000, size=0.5)
        paper_trade(c, mint="THICK", qty=1_000_000, size=0.5)
        rig.expect(-int(0.0521 * L), "THICK", 100_000)
        r = executor.run_once(c, executor.DryRunExecutor(quote_fn=lambda i, o, a: None), live=rig.lx)
        self.assertEqual((r["live_entries"], r["live_refused"]), (1, 1))
        err = c.execute("SELECT error FROM orders WHERE mode='live' AND state='refused'").fetchone()[0]
        self.assertIn("live liquidity floor: pool $14,200 < $15,000", err)
        self.assertIsNone(live.liq_floor(c, "momentum_breakout", "THIN"))  # other desks: no floor
        self.assertEqual(c.execute("SELECT COUNT(*) FROM trades WHERE mint='THIN' AND status='open'").fetchone()[0], 1)  # paper keeps it


class BalanceCache(unittest.TestCase):
    def setUp(self):
        self.refresh, config.BAL_REFRESH_S = config.BAL_REFRESH_S, 20

    def tearDown(self):
        config.BAL_REFRESH_S = self.refresh

    def test_rate_limit_keeps_cached_value_backs_off_then_goes_unknown(self):
        rig = Rig()
        lx, calls = rig.lx, []
        real = rig.rpc.balance

        def limited(pub):
            calls.append(1)
            raise RuntimeError("getBalance: {'code': 429, 'message': 'Connection rate limits exceeded'}")
        self.assertAlmostEqual(lx.balance(), 0.5)
        rig.rpc.balance = limited
        self.assertAlmostEqual(lx.balance(), 0.5)  # inside the 20 s refresh: no RPC call at all
        self.assertEqual(calls, [])
        lx._bal_next = 0.0
        self.assertAlmostEqual(lx.balance(), 0.5)  # read fails with a 429: the cached value stays
        self.assertAlmostEqual(lx.balance(), 0.5)  # and the next pass doesn't hammer the RPC (5 s backoff)
        self.assertEqual(len(calls), 1)
        lx._bal = (time.time() - 61, 0.5)  # last good read over 60 s old: unknown
        self.assertIsNone(lx.balance())
        rig.rpc.balance = real
        lx._bal_retry = 0.0
        self.assertAlmostEqual(lx.balance(), 0.5)

    def test_fill_updates_cache_and_pending_buys_count(self):
        rig = Rig()
        lx = rig.lx
        lx.balance()
        lx.apply_fill(-int(0.0521 * L), time.time() + 1)  # tx after the cached read: folded in
        self.assertAlmostEqual(lx._bal[1], 0.5 - 0.0521, places=6)
        self.assertEqual(lx._bal_next, 0.0)  # and a fresh read is due
        b = {"open": 1, "sol": 0.30, "pending": 0.05}
        self.assertIn("hard stop + fee reserve", live.entry_limit(b))  # 0.30 - 0.05 in flight - 0.05 < 0.23
        b["pending"] = 0.0
        self.assertIsNone(live.entry_limit(b))


if __name__ == "__main__":
    unittest.main()
