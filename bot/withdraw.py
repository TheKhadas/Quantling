"""Withdraw all SOL from the live wallet to an address you choose. Run it yourself, in your own terminal:

    .venv/bin/python -m bot.withdraw

It refuses unless the kill switch is on, no desk is in live mode, no live order is still pending and the wallet holds no
coins. It shows the wallet and its balance, asks for the destination (a normal Solana wallet address, not the bot's
own), asks you to confirm by typing the first 4 characters of that address, closes empty token accounts (their rent
comes back to the wallet), then sends everything minus the network fee in one transfer signed by bot/signer.py.
Nothing is sent without your typed confirmation. The key never leaves the Keychain and is never printed.
"""
import sys
import time

from . import config, db, executor, signer
from .solana_rpc import RPC

LAMPORTS = 1_000_000_000
TX_FEE = 5000  # lamports: one signature
PENDING = ("intent", "quoted", "signed", "sent", "landed", "expired")


def blockers(xconn, holdings):
    """Reasons not to withdraw now (empty list = safe)."""
    out = []
    if not executor.killed():
        out.append("the kill switch is off: press it on the dashboard first, so nothing buys while you withdraw")
    live = [n for n, m in executor.modes(xconn).items() if m["mode"] == "live"]
    if live:
        out.append(f"desks still in live mode: {', '.join(live)} (withdraw them on the Migrating tab)")
    n = xconn.execute("SELECT COUNT(*) FROM orders WHERE mode='live' AND state IN (%s)" % ",".join("?" * len(PENDING)),
                      PENDING).fetchone()[0]
    if n:
        out.append(f"{n} live order(s) still pending: wait for them to settle")
    if holdings is None:
        out.append("could not read the wallet's coins from the RPC: try again in a minute")
    else:
        held = [m for m, h in holdings.items() if h["amount"] > 0]
        if held:
            out.append(f"the wallet still holds {len(held)} coin(s) ({', '.join(m[:6] for m in held)}): "
                       "sell them first (Flatten on the Live tab)")
    return out


def check_dest(addr, me):
    """None if addr is a valid normal wallet address that is not ours, else why not."""
    from solders.pubkey import Pubkey
    addr = (addr or "").strip()
    try:
        pk = Pubkey.from_string(addr)
    except Exception:
        return "not a valid Solana address"
    if str(pk) != addr:
        return "not a valid Solana address"
    if addr == me:
        return "that is the bot wallet itself"
    if not pk.is_on_curve():
        return "that is a program-owned address, not a normal wallet: use your own wallet's address"
    return None


def close_empty(rpc, me, holdings, build, sleep=time.sleep, say=print):
    """Close every empty token account (rent back to the wallet). -> how many closed."""
    from solders.instruction import AccountMeta, Instruction
    from solders.pubkey import Pubkey
    owner = Pubkey.from_string(me)
    sigs = []
    for mint, h in holdings.items():
        if h["amount"]:
            continue
        ix = Instruction(Pubkey.from_string(h["program"]), bytes([9]),  # spl-token CloseAccount
                         [AccountMeta(Pubkey.from_string(h["account"]), False, True), AccountMeta(owner, False, True),
                          AccountMeta(owner, True, False)])
        tx, sig = build([ix], rpc.latest_blockhash())
        rpc.send(tx)
        sigs.append(sig)
        say(f"  closing empty token account for {mint[:6]}… ({sig[:12]}…)")
    if sigs:
        wait_all(rpc, sigs, sleep)
    return len(sigs)


def wait_all(rpc, sigs, sleep=time.sleep, tries=30):
    left = set(sigs)
    for _ in range(tries):
        for s in list(left):
            st = rpc.sig_status(s)
            if st and st["confirmed"]:
                left.discard(s)
        if not left:
            return True
        sleep(2)
    return False


def transfer_tx(me, dest, lamports, blockhash, build):
    from solders.pubkey import Pubkey
    from solders.system_program import TransferParams, transfer
    ix = transfer(TransferParams(from_pubkey=Pubkey.from_string(me), to_pubkey=Pubkey.from_string(dest),
                                 lamports=lamports))
    return build([ix], blockhash)


def run(rpc=None, xconn=None, pub=None, build=None, ask=input, say=print, sleep=time.sleep):
    rpc = rpc or RPC()
    xconn = xconn or db.connect_exec(readonly=True)
    me = pub or signer.pubkey()
    build = build or signer.build_signed

    try:
        holdings = rpc.token_balances(me)
    except Exception:
        holdings = None
    bal = rpc.balance(me)
    say(f"Bot wallet: {me}")
    say(f"Balance:    {bal / LAMPORTS:.6f} SOL")
    why = blockers(xconn, holdings)
    if why:
        say("Not withdrawing:")
        for w in why:
            say(f"  - {w}")
        return 2

    dest = ask("Destination wallet address: ").strip()
    bad = check_dest(dest, me)
    if bad:
        say(f"Stopped: {bad}.")
        return 3

    if any(not h["amount"] for h in holdings.values()):
        n = close_empty(rpc, me, holdings, build, sleep, say)
        bal = rpc.balance(me)
        say(f"Closed {n} empty token account(s); balance now {bal / LAMPORTS:.6f} SOL")

    amount = bal - TX_FEE
    if amount <= 0:
        say("Nothing to send after the network fee.")
        return 4
    typed = ask(f"Send ALL {amount / LAMPORTS:.6f} SOL (balance minus the {TX_FEE / LAMPORTS:g} SOL network fee) "
                f"to {dest}?\nType the first 4 characters of the address to confirm: ").strip()
    if typed != dest[:4]:
        say("Not confirmed: nothing sent.")
        return 5

    tx, sig = transfer_tx(me, dest, amount, rpc.latest_blockhash(), build)
    rpc.send(tx)
    say(f"Sent. https://solscan.io/tx/{sig}")
    ok = wait_all(rpc, [sig], sleep)
    st = rpc.sig_status(sig)
    if not ok or not st or st.get("err"):
        say(f"Not confirmed yet{' (error: ' + str(st['err']) + ')' if st and st.get('err') else ''}: "
            "check the Solscan link before trying again.")
        return 6
    say(f"Confirmed. Bot wallet balance now {rpc.balance(me) / LAMPORTS:.6f} SOL")
    return 0


if __name__ == "__main__":
    sys.exit(run())
