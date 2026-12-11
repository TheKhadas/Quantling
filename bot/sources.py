"""Clients for free Solana market-data sources. All read-only, no keys needed."""
import asyncio
import json
import logging
import time

import httpx

from . import config

log = logging.getLogger("sources")


class RateLimiter:
    """Simple spacing limiter: at most `per_min` calls per minute."""

    def __init__(self, per_min):
        self.gap = 60.0 / per_min
        self.next = 0.0
        self.lock = asyncio.Lock()

    async def wait(self):
        async with self.lock:
            now = time.monotonic()
            if now < self.next:
                await asyncio.sleep(self.next - now)
            self.next = max(now, self.next) + self.gap


async def get_json(client, url, limiter=None, retries=3, **kw):
    for attempt in range(retries):
        if limiter:
            await limiter.wait()
        try:
            r = await client.get(url, timeout=15, **kw)
            if r.status_code == 429:
                await asyncio.sleep(5 * 2 ** attempt)
                continue
            r.raise_for_status()
            return r.json()
        except (httpx.HTTPError, json.JSONDecodeError) as e:
            log.warning("GET %s failed (%s), attempt %d", url, e, attempt + 1)
            await asyncio.sleep(2 * 2 ** attempt)
    return None


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


# ---------------- DexScreener ----------------
class DexScreener:
    def __init__(self, client):
        self.c = client
        self.slow = RateLimiter(55)   # profiles / boosts endpoints: 60/min
        self.fast = RateLimiter(250)  # pairs / tokens endpoints: 300/min

    async def discover(self):
        """New Solana token addresses from the latest profiles and boosts."""
        found = {}
        for path in ("/token-profiles/latest/v1", "/token-boosts/latest/v1"):
            data = await get_json(self.c, config.DEXSCREENER + path, self.slow)
            for item in data or []:
                if item.get("chainId") == "solana" and item.get("tokenAddress"):
                    found[item["tokenAddress"]] = "DexScreener"
        return found

    async def pairs_for(self, mints):
        """Best (most liquid) pair for each mint, up to 30 per request."""
        best = {}
        mints = list(mints)
        self.looked_up = set()  # mints whose lookup answered (a failed request says nothing about whether a pair exists)
        for i in range(0, len(mints), 30):
            chunk = ",".join(mints[i:i + 30])
            data = await get_json(self.c, f"{config.DEXSCREENER}/tokens/v1/solana/{chunk}", self.fast)
            if data is not None:
                self.looked_up.update(mints[i:i + 30])
            for p in data or []:
                mint = (p.get("baseToken") or {}).get("address")
                if not mint:
                    continue
                liq = _num((p.get("liquidity") or {}).get("usd")) or 0
                if mint not in best or liq > best[mint]["liquidity_usd"]:
                    best[mint] = parse_pair(p)
        return best


def parse_pair(p):
    vol, tx, ch = p.get("volume") or {}, p.get("txns") or {}, p.get("priceChange") or {}
    created = p.get("pairCreatedAt")
    return {
        "symbol": (p.get("baseToken") or {}).get("symbol"),
        "name": (p.get("baseToken") or {}).get("name"),
        "pair_address": p.get("pairAddress"),
        "dex": p.get("dexId"),
        "pair_created_at": created / 1000 if created else None,
        "price_usd": _num(p.get("priceUsd")),
        "liquidity_usd": _num((p.get("liquidity") or {}).get("usd")) or 0.0,
        "fdv_usd": _num(p.get("fdv")) or _num(p.get("marketCap")),
        "vol_m5": _num(vol.get("m5")) or 0.0,
        "vol_h1": _num(vol.get("h1")) or 0.0,
        "buys_m5": int((tx.get("m5") or {}).get("buys") or 0),
        "sells_m5": int((tx.get("m5") or {}).get("sells") or 0),
        "change_m5": _num(ch.get("m5")),
        "change_h1": _num(ch.get("h1")),
    }


# ---------------- GeckoTerminal ----------------
class GeckoTerminal:
    def __init__(self, client):
        self.c = client
        self.lim = RateLimiter(4)  # keyless public API allows roughly 5/min

    async def discover(self):
        found = {}
        data = await get_json(self.c, f"{config.GECKOTERMINAL}/networks/solana/new_pools?page=1", self.lim,
                              headers={"Accept": "application/json"})
        for pool in (data or {}).get("data", []):
            base = ((pool.get("relationships") or {}).get("base_token") or {}).get("data") or {}
            tid = base.get("id", "")  # format: "solana_<mint>"
            if tid.startswith("solana_"):
                found[tid[len("solana_"):]] = "GeckoTerminal"
        return found


# ---------------- pump.fun via PumpPortal websocket ----------------
async def pumpfun_stream(on_token, stop: asyncio.Event):
    """Calls on_token(mint, info) for each new pump.fun launch. Reconnects on errors."""
    try:
        import websockets
    except ImportError:
        log.warning("websockets not installed, pump.fun feed disabled")
        return
    backoff = 2
    while not stop.is_set():
        try:
            async with websockets.connect(config.PUMPPORTAL_WS, ping_interval=20) as ws:
                await ws.send(json.dumps({"method": "subscribeNewToken"}))
                backoff = 2
                async for raw in ws:
                    if stop.is_set():
                        break
                    try:
                        msg = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if msg.get("txType") == "create" and msg.get("mint"):
                        await on_token(msg["mint"], {
                            "symbol": msg.get("symbol"),
                            "name": msg.get("name"),
                            "market_cap_sol": _num(msg.get("marketCapSol")),
                        })
        except Exception as e:  # network errors, server closes, etc.
            log.warning("pump.fun stream error: %s (reconnecting in %ss)", e, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)


# ---------------- Solana RPC (on-chain safety facts) ----------------
class SolanaRPC:
    def __init__(self, client):
        self.c = client
        self.lim = RateLimiter(90)
        self.heavy = RateLimiter(6)  # getTokenLargestAccounts is expensive; the public RPC throttles it hard
        self._id = 0

    async def call(self, method, params):
        await (self.heavy if method == "getTokenLargestAccounts" else self.lim).wait()
        self._id += 1
        try:
            r = await self.c.post(config.SOLANA_RPC, json={"jsonrpc": "2.0", "id": self._id, "method": method,
                                                           "params": params}, timeout=15)
            if r.status_code == 429:
                log.debug("RPC %s rate limited", method)
                return None
            r.raise_for_status()
            return r.json().get("result")
        except (httpx.HTTPError, json.JSONDecodeError) as e:
            log.warning("RPC %s failed: %s", method, e)
            return None

    async def mint_info(self, mint):
        """Returns {'mint_authority', 'freeze_authority', 'supply', 'decimals'} or None."""
        res = await self.call("getAccountInfo", [mint, {"encoding": "jsonParsed"}])
        try:
            info = res["value"]["data"]["parsed"]["info"]
        except (TypeError, KeyError):
            return None
        return {
            "mint_authority": info.get("mintAuthority"),
            "freeze_authority": info.get("freezeAuthority"),
            "supply": _num(info.get("supply")),
            "decimals": info.get("decimals"),
        }

    async def top_holder_pct(self, mint, supply_raw):
        """Share of supply held by the top 10 accounts, skipping the single largest
        (normally the liquidity pool or bonding curve). Heuristic, returns None if unknown."""
        if not supply_raw:
            return None
        res = await self.call("getTokenLargestAccounts", [mint])
        try:
            amounts = sorted((_num(a["amount"]) or 0 for a in res["value"]), reverse=True)
        except (TypeError, KeyError):
            return None
        return 100.0 * sum(amounts[1:11]) / supply_raw
