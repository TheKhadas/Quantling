"""Minimal Solana JSON-RPC client for the live executor: balances, signature status, transaction deltas, sending."""
import time

import httpx

from . import config

TOKEN_PROGRAMS = ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")


class RpcError(Exception):
    pass


class RPC:
    def __init__(self, http=None, url=None):
        self.http = http or httpx.Client(timeout=15)
        self.url = url or config.LIVE_RPC
        self.stats = []  # (ts, seconds, ok) of recent calls

    def host(self):
        """The endpoint without its key (safe to show)."""
        from urllib.parse import urlparse
        u = urlparse(self.url)
        return u.hostname or "?"

    def health(self, window=600):
        now = time.time()
        self.stats = [x for x in self.stats if now - x[0] < window]
        n = len(self.stats)
        lat = sorted(x[1] for x in self.stats if x[2])
        return {"host": self.host(), "calls": n, "errors": sum(1 for x in self.stats if not x[2]),
                "error_rate": (sum(1 for x in self.stats if not x[2]) / n) if n else None,
                "median_ms": 1000 * lat[len(lat) // 2] if lat else None,
                "p90_ms": 1000 * lat[int(len(lat) * 0.9)] if lat else None}

    def call(self, method, params):
        t0 = time.time()
        ok = False
        try:
            r = self.http.post(self.url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=15)
            d = r.json()
            if "error" in d:
                raise RpcError(f"{method}: {d['error']}")
            ok = True
            return d.get("result")
        finally:
            self.stats.append((t0, time.time() - t0, ok))
            del self.stats[:-500]

    def balance(self, pubkey):
        return int(self.call("getBalance", [pubkey, {"commitment": "confirmed"}])["value"])

    def token_balances(self, owner):
        """{mint: {"amount": raw int, "account": token account, "decimals": int, "program": program id}} (largest account)."""
        out = {}
        for prog in TOKEN_PROGRAMS:
            res = self.call("getTokenAccountsByOwner", [owner, {"programId": prog},
                                                        {"encoding": "jsonParsed", "commitment": "confirmed"}])
            for a in (res or {}).get("value", []):
                info = a["account"]["data"]["parsed"]["info"]
                amt = int(info["tokenAmount"]["amount"])
                m = info["mint"]
                if m not in out or amt > out[m]["amount"]:
                    out[m] = {"amount": amt, "account": a["pubkey"], "decimals": info["tokenAmount"]["decimals"], "program": prog}
        return out

    def sig_status(self, sig):
        """None if the network has not seen it, else {"confirmed": bool, "err": error or None}."""
        res = self.call("getSignatureStatuses", [[sig], {"searchTransactionHistory": True}])
        s = (res or {}).get("value", [None])[0]
        if not s:
            return None
        return {"confirmed": s.get("confirmationStatus") in ("confirmed", "finalized"), "err": s.get("err")}

    def tx_deltas(self, sig, owner):
        """What a landed transaction really did to our wallet: {"sol": lamport change, "fee": lamports, "tokens":
        {mint: raw change}, "err": ...}, or None while the transaction is not available yet."""
        tx = self.call("getTransaction", [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0,
                                                "commitment": "confirmed"}])
        if not tx:
            return None
        meta = tx["meta"]
        keys = [k["pubkey"] if isinstance(k, dict) else k for k in tx["transaction"]["message"]["accountKeys"]]
        sol = 0
        if owner in keys:
            i = keys.index(owner)
            sol = meta["postBalances"][i] - meta["preBalances"][i]
        toks = {}
        for side, sign in (("preTokenBalances", -1), ("postTokenBalances", 1)):
            for b in meta.get(side) or []:
                if b.get("owner") == owner:
                    toks[b["mint"]] = toks.get(b["mint"], 0) + sign * int(b["uiTokenAmount"]["amount"])
        return {"sol": sol, "fee": meta.get("fee", 0), "tokens": toks, "err": meta.get("err")}

    def latest_blockhash(self):
        return self.call("getLatestBlockhash", [{"commitment": "confirmed"}])["value"]["blockhash"]

    def send(self, tx_b64):
        return self.call("sendTransaction", [tx_b64, {"encoding": "base64", "skipPreflight": False,
                                                       "preflightCommitment": "confirmed"}])
