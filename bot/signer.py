"""The live wallet's key: the only module that loads it. It is read from the macOS Keychain (service KEYCHAIN_SERVICE,
account KEYCHAIN_ACCOUNT) and kept in memory only. It is never logged, printed, written to a file or the database.
Create it with `python -m bot.wallet_setup` (run it yourself; it prints only the public address).
"""
import base64

from . import config

_kp = None


def _load():
    global _kp
    if _kp is None:
        import keyring
        from solders.keypair import Keypair
        s = keyring.get_password(config.KEYCHAIN_SERVICE, config.KEYCHAIN_ACCOUNT)
        if not s:
            return None
        _kp = Keypair.from_base58_string(s)
        del s
    return _kp


def available():
    try:
        return _load() is not None
    except Exception:
        return False


def pubkey():
    kp = _load()
    if kp is None:
        raise RuntimeError("no live wallet in the Keychain: run `python -m bot.wallet_setup` first")
    return str(kp.pubkey())


def sign_b64(tx_b64):
    """Sign a base64 versioned transaction (e.g. from Jupiter) as our wallet. -> (signed base64, signature string).
    Only our signature slot is filled; other signers (if any) are left as they were."""
    from solders.message import to_bytes_versioned
    from solders.transaction import VersionedTransaction
    kp = _load()
    if kp is None:
        raise RuntimeError("no live wallet in the Keychain")
    tx = VersionedTransaction.from_bytes(base64.b64decode(tx_b64))
    msg = tx.message
    keys = list(msg.account_keys)[: msg.header.num_required_signatures]
    me = kp.pubkey()
    if me not in keys:
        raise RuntimeError("this transaction does not need our wallet's signature")
    sigs = list(tx.signatures)
    i = keys.index(me)
    sigs[i] = kp.sign_message(to_bytes_versioned(msg))
    signed = VersionedTransaction.populate(msg, sigs)
    return base64.b64encode(bytes(signed)).decode(), str(sigs[i])


def build_signed(instructions, blockhash):
    """A new transaction of our own (e.g. closing an empty token account), paid and signed by our wallet."""
    from solders.hash import Hash
    from solders.message import MessageV0
    from solders.transaction import VersionedTransaction
    kp = _load()
    if kp is None:
        raise RuntimeError("no live wallet in the Keychain")
    msg = MessageV0.try_compile(kp.pubkey(), instructions, [], Hash.from_string(blockhash))
    tx = VersionedTransaction(msg, [kp])
    return base64.b64encode(bytes(tx)).decode(), str(tx.signatures[0])
