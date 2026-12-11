"""bot.withdraw with a fake RPC and a fake signer: no network, no key."""
import sqlite3
import unittest
from unittest import mock

from solders.keypair import Keypair

from bot import executor, withdraw

ME = str(Keypair().pubkey())
DEST = str(Keypair().pubkey())


class FakeRPC:
    def __init__(self, bal=404_800_000, holdings=None):
        self.bal, self.h, self.sent = bal, holdings if holdings is not None else {}, []

    def balance(self, pk):
        return self.bal

    def token_balances(self, owner):
        return self.h

    def latest_blockhash(self):
        return "11111111111111111111111111111111"

    def send(self, tx):
        self.sent.append(tx)
        if tx.startswith("close"):
            self.bal += 2_039_280
        else:
            self.bal = 0

    def sig_status(self, sig):
        return {"confirmed": True, "err": None}


def build(ixs, bh):
    from solders.system_program import ID as SYS
    kind = "xfer" if ixs[0].program_id == SYS else "close"
    build.last = ixs
    return f"{kind}-tx", f"{kind}sig" + "1" * 40


def xconn(states=()):
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE orders(mode, state)")
    c.executemany("INSERT INTO orders VALUES ('live', ?)", [(s,) for s in states])
    return c


class Withdraw(unittest.TestCase):
    def go(self, rpc, answers, killed="dashboard kill switch", modes=None, xc=None):
        out = []
        with mock.patch.object(executor, "killed", return_value=killed), \
                mock.patch.object(executor, "modes", return_value=modes or {"momentum_breakout": {"mode": "dryrun"}}):
            code = withdraw.run(rpc=rpc, xconn=xc or xconn(), pub=ME, build=build, ask=lambda q: answers.pop(0),
                                say=out.append, sleep=lambda s: None)
        return code, out

    def test_full_withdraw_closes_empty_accounts_then_sends_all_minus_fee(self):
        rpc = FakeRPC(holdings={"MintA" + "1" * 38: {"amount": 0, "account": str(Keypair().pubkey()),
                                                    "program": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"}})
        code, out = self.go(rpc, [DEST, DEST[:4]])
        self.assertEqual(code, 0)
        self.assertEqual(rpc.sent, ["close-tx", "xfer-tx"])
        from solders.system_program import decode_transfer
        p = decode_transfer(build.last[0])
        self.assertEqual(str(p["to_pubkey"]), DEST)
        self.assertEqual(p["lamports"], 404_800_000 + 2_039_280 - withdraw.TX_FEE)
        self.assertTrue(any("solscan.io/tx/" in l for l in out))

    def test_refuses_without_kill_switch(self):
        rpc = FakeRPC()
        code, out = self.go(rpc, [], killed=None)
        self.assertEqual(code, 2)
        self.assertEqual(rpc.sent, [])

    def test_refuses_with_live_desk_pending_order_or_coins(self):
        for kw in ({"modes": {"x": {"mode": "live"}}}, {"xc": xconn(["sent"])}):
            rpc = FakeRPC()
            self.assertEqual(self.go(rpc, [], **kw)[0], 2)
            self.assertEqual(rpc.sent, [])
        rpc = FakeRPC(holdings={"M": {"amount": 5, "account": "a", "program": "p"}})
        self.assertEqual(self.go(rpc, [])[0], 2)
        self.assertEqual(rpc.sent, [])

    def test_bad_destination_and_wrong_confirmation_send_nothing(self):
        for dest in ("nope", ME, "11111111111111111111111111111111x"):
            rpc = FakeRPC()
            self.assertEqual(self.go(rpc, [dest])[0], 3)
            self.assertEqual(rpc.sent, [])
        rpc = FakeRPC()
        self.assertEqual(self.go(rpc, [DEST, "zzzz"])[0], 5)
        self.assertEqual(rpc.sent, [])

    def test_off_curve_address_refused(self):
        from solders.pubkey import Pubkey
        pda, _ = Pubkey.find_program_address([b"x"], Pubkey.from_string("11111111111111111111111111111111"))
        self.assertIn("program-owned", withdraw.check_dest(str(pda), ME))


if __name__ == "__main__":
    unittest.main()
