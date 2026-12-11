"""Pre-buy rug signals for pump.fun coins: who got the supply at launch, and who sits on it now.

Launch profile (on-chain, never changes, so it can be measured for old coins too):
  dev_pct        share of supply the creator bought in the create transaction
  bundle_pct     share other wallets bought in the same slot as the create (bundled buys), and how many wallets
  snipe_pct      share bought in the next 3 slots (~1.2 s) by wallets that are not the dev or the bundle
  early_pct      all three together: how much of the supply a handful of wallets grabbed before anyone could react
  curve_txs      trades on the bonding curve before graduation (how organic the run-up was)
Holder profile (RugCheck, as of now: only fair for coins measured when we screen them):
  top1/top10     biggest holders' share, pools and lockers left out
  insiders       holders RugCheck links to the creator, insider networks found
  creator_pct    creator's current holding, creator_launches = how many coins the creator has made

Paper trading research only. Public data, no wallet.
"""
import hashlib
import json
import time

import httpx

PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
RPC = "https://api.mainnet-beta.solana.com"
RUGCHECK = "https://api.rugcheck.xyz/v1/tokens/{}/report"
SUPPLY = 1_000_000_000  # pump.fun coins: 1B tokens
H = {"User-Agent": "quantling/0.1"}

# ---------------- base58 + program address (bonding curve of a mint) ----------------
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58decode(s):
    n = 0
    for ch in s:
        n = n * 58 + B58.index(ch)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\0" * (len(s) - len(s.lstrip("1"))) + raw


def b58encode(b):
    n = int.from_bytes(b, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = B58[r] + out
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + out


_P = 2 ** 255 - 19
_D = (-121665 * pow(121666, _P - 2, _P)) % _P


def _on_curve(b):
    y = int.from_bytes(b, "little") & ((1 << 255) - 1)
    if y >= _P:
        return False
    u = (y * y - 1) % _P
    v = (_D * y * y + 1) % _P
    x2 = u * pow(v, _P - 2, _P) % _P
    if x2 == 0:
        return not (b[31] >> 7)
    return pow(x2, (_P - 1) // 2, _P) == 1


def find_pda(seeds, program):
    prog = b58decode(program)
    for bump in range(255, -1, -1):
        h = hashlib.sha256(b"".join(seeds) + bytes([bump]) + prog + b"ProgramDerivedAddress").digest()
        if not _on_curve(h):
            return b58encode(h)
    raise ValueError("no PDA")


def bonding_curve(mint):
    return find_pda([b"bonding-curve", b58decode(mint)], PUMP)


# ---------------- launch profile ----------------
class Chain:
    def __init__(self, http=None, gap=0.45):
        self.http = http or httpx.Client(headers=H, timeout=30)
        self.gap, self.last = gap, 0.0

    def rpc(self, method, params, tries=6):
        for i in range(tries):
            w = self.last + self.gap - time.time()
            if w > 0:
                time.sleep(w)
            self.last = time.time()
            try:
                r = self.http.post(RPC, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
                if r.status_code == 429:
                    time.sleep(3 + 3 * i)
                    continue
                j = r.json()
                if "error" in j:
                    time.sleep(1 + 2 * i)
                    continue
                return j.get("result")
            except Exception:
                time.sleep(2 + i)
        return None

    def tx(self, sig):
        return self.rpc("getTransaction", [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}])


def launch_profile(chain, mint, max_pages=40, max_txs=45):
    """Supply grabbed at launch. None if it can't be measured (not a pump.fun coin, RPC down)."""
    if not mint.endswith("pump"):
        return None
    curve = bonding_curve(mint)
    before, last, pages, total = None, None, 0, 0
    while pages < max_pages:
        res = chain.rpc("getSignaturesForAddress", [curve, {"limit": 1000, **({"before": before} if before else {})}])
        if res is None:
            return None
        pages += 1
        if not res:
            break
        last, total = res, total + len(res)
        before = res[-1]["signature"]
        if len(res) < 1000:
            break
    if not last:
        return None
    if pages >= max_pages and len(last) == 1000:
        return {"error": "too many trades to reach the launch", "curve_txs": total}
    first = [s for s in reversed(last) if not s.get("err")]
    create_slot, dev, got, txs = None, None, {}, 0
    for s in first[:max_txs]:
        if create_slot is not None and s["slot"] > create_slot + 3:
            break
        tx = chain.tx(s["signature"])
        if not tx:
            continue
        txs += 1
        meta = tx.get("meta") or {}
        logs = " ".join(meta.get("logMessages") or [])
        payer = tx["transaction"]["message"]["accountKeys"][0]["pubkey"]
        if create_slot is None:
            if "Instruction: Create" not in logs:
                continue  # oldest visible tx isn't the create: can't measure this one
            create_slot, dev = tx["slot"], payer
        pre = {b["owner"]: float(b["uiTokenAmount"]["uiAmount"] or 0) for b in meta.get("preTokenBalances") or [] if b.get("mint") == mint}
        post = {b["owner"]: float(b["uiTokenAmount"]["uiAmount"] or 0) for b in meta.get("postTokenBalances") or [] if b.get("mint") == mint}
        for owner in set(pre) | set(post):
            d = post.get(owner, 0) - pre.get(owner, 0)
            if owner == curve or d <= 0:
                continue
            g = got.setdefault(owner, {"amt": 0.0, "slot": tx["slot"], "create": False})
            g["amt"] += d
            g["create"] |= "Instruction: Create" in logs
    if create_slot is None:
        return {"error": "launch transaction not found", "curve_txs": total}
    pct = lambda ws: 100 * sum(g["amt"] for g in ws) / SUPPLY
    devw = [g for o, g in got.items() if o == dev]
    bundle = [g for o, g in got.items() if o != dev and g["slot"] == create_slot]
    snipe = [g for o, g in got.items() if o != dev and g["slot"] > create_slot]
    t0 = first[0].get("blockTime")
    return {"dev_pct": round(pct(devw), 2), "bundle_pct": round(pct(bundle), 2), "bundle_wallets": len(bundle),
            "create_cobuyers": sum(1 for o, g in got.items() if o != dev and g["create"]),
            "snipe_pct": round(pct(snipe), 2), "snipe_wallets": len(snipe), "early_pct": round(pct(got.values()), 2),
            "curve_txs": total, "curve_minutes": round((last[0]["blockTime"] - t0) / 60, 1) if t0 and last[0].get("blockTime") else None,
            "launch_ts": t0, "dev": dev, "txs_read": txs}


# ---------------- holder profile (RugCheck) ----------------
def rugcheck_profile(http, mint):
    try:
        r = http.get(RUGCHECK.format(mint))
        if r.status_code != 200:
            return None
        d = r.json()
    except Exception:
        return None
    mk = json.dumps(d.get("markets") or [])  # pool / vault accounts appear somewhere in the market entries
    skip = set()
    known = d.get("knownAccounts") or {}
    skip |= {a for a, v in known.items() if (v or {}).get("type") in ("AMM", "LOCKER")}
    skip |= set((d.get("lockers") or {}).keys())
    holders = [h for h in d.get("topHolders") or [] if h.get("owner") not in skip and h.get("address") not in skip
               and (h.get("owner") or "-") not in mk and (h.get("address") or "-") not in mk]
    pcts = sorted((h.get("pct") or 0 for h in holders), reverse=True)
    supply = ((d.get("token") or {}).get("supply") or 0)
    dec = (d.get("token") or {}).get("decimals") or 6
    nets = d.get("insiderNetworks") or []
    return {"top1": round(pcts[0], 2) if pcts else None, "top10": round(sum(pcts[:10]), 2) if pcts else None,
            "insiders": sum(1 for h in holders if h.get("insider")),
            "insider_networks": len(nets), "insider_wallets": sum((n.get("size") or 0) for n in nets),
            "graph_insiders": d.get("graphInsidersDetected") or 0,
            "creator_pct": round(100 * (d.get("creatorBalance") or 0) / supply, 2) if supply else None,
            "creator_launches": len(d.get("creatorTokens") or []),
            "holders": d.get("totalHolders"), "score": d.get("score_normalised"), "rugged": d.get("rugged"),
            "risks": [x.get("name") for x in d.get("risks") or []], "supply_raw_dec": dec}
