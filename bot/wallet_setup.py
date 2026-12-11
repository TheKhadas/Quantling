"""Create the live burner wallet. Run it yourself in your own terminal:

    .venv/bin/python -m bot.wallet_setup

It makes a new Solana keypair on this Mac, stores the secret key straight into the macOS Keychain (service
"memecoin-bot", account "live-wallet") and prints ONLY the public address to fund. The secret is never printed,
logged or written to a file. To back it up, open Keychain Access and look for "memecoin-bot".
It refuses to run if a live wallet already exists, so a funded wallet is never overwritten.

    .venv/bin/python -m bot.wallet_setup --address    show the existing wallet's public address
"""
import sys

from . import config


def main():
    import keyring
    from solders.keypair import Keypair
    existing = keyring.get_password(config.KEYCHAIN_SERVICE, config.KEYCHAIN_ACCOUNT)
    if "--address" in sys.argv:
        if not existing:
            print("No live wallet yet. Run without --address to create one.")
            return 1
        print(Keypair.from_base58_string(existing).pubkey())
        return 0
    if existing:
        print("A live wallet already exists in the Keychain; not replacing it (funds could be lost).")
        print("Its address:", Keypair.from_base58_string(existing).pubkey())
        return 1
    kp = Keypair()
    keyring.set_password(config.KEYCHAIN_SERVICE, config.KEYCHAIN_ACCOUNT, str(kp))
    check = keyring.get_password(config.KEYCHAIN_SERVICE, config.KEYCHAIN_ACCOUNT)
    if not check or Keypair.from_base58_string(check).pubkey() != kp.pubkey():
        print("Could not store the key in the Keychain. Nothing to fund.")
        return 1
    print("Live wallet created. The secret key is in the macOS Keychain (memecoin-bot / live-wallet) only.")
    print("Fund this address:")
    print(kp.pubkey())
    return 0


if __name__ == "__main__":
    sys.exit(main())
