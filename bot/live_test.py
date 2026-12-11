"""One manual live round trip, run by the owner in their own terminal, to prove signing, landing and reconciling
work before lab-4 trades live:

    .venv/bin/python -m bot.live_test

Swaps 0.01 SOL into USDC through Jupiter Ultra, then sells all that USDC back to SOL, and closes the USDC token
account. Asks you to type "yes" first. Prints each step and the real cost of the round trip. The orders are kept in
the orders table (mode 'live-test'), outside the live desk's accounting.
"""
import sys
import time

from . import config, db, executor, quotes
from .live import LAMPORTS, LiveExecutor

AMOUNT_SOL = 0.01


def main():
    conn = db.connect_exec()
    lx = LiveExecutor()  # needs the Keychain wallet
    bal = lx.balance(0)
    print(f"wallet {lx.pub}: {bal:.6f} SOL")
    if bal is None or bal < AMOUNT_SOL + 0.01:
        print("not enough SOL for the test (needs about 0.02). Nothing sent.")
        return 1
    if input(f"Swap {AMOUNT_SOL} SOL -> USDC -> SOL for real? Type yes: ").strip() != "yes":
        print("not confirmed. Nothing sent.")
        return 1
    usdc = config.USDC_MINT

    def swap(side, inp, out, amount, slip):
        oid = executor.create_order(conn, strategy="manual-test", mint=usdc, symbol="USDC", side=side, mode="live-test",
                                    size_sol=AMOUNT_SOL, amount_raw=str(amount))
        r = lx.ultra.order(lx.http, inp, out, amount, lx.pub, slip)
        if not r["ok"]:
            executor.transition(conn, oid, "failed", error=r["error"])
            conn.commit()
            print(f"{side}: no order ({r['error']})")
            return None
        res = lx.send(conn, oid, r["data"])
        conn.commit()
        o = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        print(f"{side}: {res} · signature {o['signature']} · {o['error'] or ''}")
        for _ in range(15):
            if res != "landed" and o["state"] != "expired":
                break
            if lx.reconcile(conn, oid):
                break
            conn.commit()
            time.sleep(2)
            o = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        conn.commit()
        o = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        print(f"{side}: state {o['state']}, SOL change {((o['sol_delta'] or 0) / LAMPORTS):+.6f}, "
              f"in {o['real_in_raw']} out {o['real_out_raw']} (raw), network fee {(o['net_fee'] or 0) / LAMPORTS:.6f} SOL")
        return o if o["state"] == "reconciled" else None

    b = swap("buy", quotes.SOL_MINT, usdc, int(AMOUNT_SOL * LAMPORTS), 100)
    if not b:
        print("buy did not complete. Stopping; check the wallet on solscan.io before trying again.")
        return 1
    h = lx.held(usdc)
    if not h or h["amount"] <= 0:
        print("no USDC found in the wallet after the buy. Stopping.")
        return 1
    s = swap("sell", usdc, quotes.SOL_MINT, h["amount"], 100)
    if not s:
        print("sell did not complete. The USDC is still in the wallet; run the test again or sell it by hand.")
        return 1
    rent = lx.close_account(usdc, lx.held(usdc)) if lx.held(usdc) else 0
    conn.commit()
    net = (b["sol_delta"] + s["sol_delta"] + rent) / LAMPORTS
    print(f"round trip done: {net:+.6f} SOL in total (fees + spread), USDC account closed: {'yes' if rent else 'no'}")
    print(f"wallet now {lx.balance(0):.6f} SOL. Signing, landing and reconciling work.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
