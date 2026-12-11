"""Fast live prices for the coins we hold, so stops and targets fire within seconds instead of waiting for the
next full snapshot (15 s memecoins, 60 s crypto). Read-only public endpoints, no keys."""
import json

import httpx

from . import config

DEX_TOKENS = "https://api.dexscreener.com/tokens/v1/solana/{}"


def fetch(client, mints, pairs=None):
    """{mint: (price_usd, liquidity_usd or None)} for the given coins. pairs: {mint: pair address we track}."""
    out = {}
    if not mints:
        return out
    try:
        if config.CRYPTO:
            r = client.get(config.BINANCE + "/api/v3/ticker/price",
                           params={"symbols": json.dumps(sorted(set(mints)), separators=(",", ":"))}, timeout=5)
            for x in r.json() if r.status_code == 200 else []:
                out[x["symbol"]] = (float(x["price"]), None)
        else:
            ms = sorted(set(mints))
            for i in range(0, len(ms), 30):
                r = client.get(DEX_TOKENS.format(",".join(ms[i:i + 30])), timeout=5)
                for p in r.json() if r.status_code == 200 else []:
                    m = (p.get("baseToken") or {}).get("address")
                    if m not in ms or not p.get("priceUsd"):
                        continue
                    liq = (p.get("liquidity") or {}).get("usd")
                    mine = pairs and pairs.get(m) == p.get("pairAddress")
                    best = out.get(m)
                    # prefer the pair the collector tracks, otherwise the deepest pool
                    if best is None or mine or (not best[2] and (liq or 0) > (best[1] or 0)):
                        out[m] = (float(p["priceUsd"]), liq, mine)
            out = {m: v[:2] for m, v in out.items()}
    except (httpx.HTTPError, ValueError):
        return {}
    return out


# ---------------- Jupiter: real memecoin fills (quotes only, nothing is ever signed or sent) ----------------
SOL_MINT = "So11111111111111111111111111111111111111112"
JUP_HOSTS = ("https://lite-api.jup.ag/swap/v1/quote", "https://api.jup.ag/swap/v1/quote")


def _jq(client, inp, out, amount):
    for url in JUP_HOSTS:
        try:
            r = client.get(url, params={"inputMint": inp, "outputMint": out, "amount": str(int(amount)),
                                        "slippageBps": 300}, timeout=4)
            if r.status_code == 200:
                d = r.json()
                if d.get("outAmount"):
                    return d
        except (httpx.HTTPError, ValueError):
            continue
    return None


def jupiter(client, mint, side, amount_raw):
    """What this exact trade would really cost on Solana right now, from Jupiter's router (quotes only).
    buy: amount_raw = lamports of SOL in; sell: amount_raw = raw token units in.
    Returns {"cost": total cost vs the mid price as a fraction (pool fees + spread + price impact),
             "out": raw amount out, "route": dexes} or None.
    The mid price comes from a tiny buy and a tiny sell of the same coin (their rates sit either side of it)."""
    amount_raw = int(amount_raw)
    if amount_raw <= 0:
        return None
    big = _jq(client, SOL_MINT, mint, amount_raw) if side == "buy" else _jq(client, mint, SOL_MINT, amount_raw)
    if not big:
        return None
    probe = 10_000_000  # 0.01 SOL
    sb = _jq(client, SOL_MINT, mint, probe)
    if not sb or int(sb["outAmount"]) <= 0:
        return None
    ss = _jq(client, mint, SOL_MINT, int(sb["outAmount"]))
    if not ss or int(ss["outAmount"]) <= 0:
        return None
    b = int(sb["outAmount"]) / probe          # tokens per lamport, buying small (a little under mid)
    s_ = int(ss["outAmount"]) / int(sb["outAmount"])  # lamports per token, selling small (a little under mid)
    mid = (b / s_) ** 0.5                     # tokens per lamport at the mid price
    rate = int(big["outAmount"]) / amount_raw
    cost = 1 - rate / mid if side == "buy" else 1 - rate * mid
    route = sorted({(x.get("swapInfo") or {}).get("label", "?") for x in big.get("routePlan") or []})
    return {"cost": min(0.95, max(0.0, cost)), "out": int(big["outAmount"]), "route": ", ".join(route)}


# ---------------- Jupiter quote with status (quote only: no taker, no transaction, nothing signed) ----------------
NO_ROUTE_CODES = ("COULD_NOT_FIND_ANY_ROUTE", "TOKEN_NOT_TRADABLE", "NO_ROUTES_FOUND", "ROUTE_NOT_FOUND")


def quote(client, inp, out, amount, slippage_bps=300, timeout=5):
    """One Jupiter quote. -> {"status": "ok"|"no_route"|"error", "data": quote json or None, "error": text}.
    Uses JUPITER_API_KEY from the environment on the keyed host when set, the keyless lite host otherwise."""
    hosts = ([("https://api.jup.ag/swap/v1/quote", {"x-api-key": config.JUPITER_API_KEY})] if config.JUPITER_API_KEY else []) \
        + [("https://lite-api.jup.ag/swap/v1/quote", {})]
    err = "no response"
    for url, hdr in hosts:
        try:
            r = client.get(url, params={"inputMint": inp, "outputMint": out, "amount": str(int(amount)),
                                        "slippageBps": int(slippage_bps)}, headers=hdr, timeout=timeout)
        except httpx.HTTPError as e:
            err = f"{type(e).__name__}"
            continue
        try:
            d = r.json()
        except ValueError:
            d = {}
        if r.status_code == 200 and d.get("outAmount") and int(d["outAmount"]) > 0:
            return {"status": "ok", "data": d, "error": None}
        code = str(d.get("errorCode") or "")
        text = str(d.get("error") or d.get("message") or r.status_code)[:160]
        if r.status_code in (400, 404) and (code in NO_ROUTE_CODES or "route" in text.lower() or "not tradable" in text.lower()):
            return {"status": "no_route", "data": None, "error": f"{code or r.status_code}: {text}"}
        if r.status_code == 200:  # an answer with nothing out: no usable route
            return {"status": "no_route", "data": None, "error": "zero out amount"}
        err = f"HTTP {r.status_code}: {text}"
    return {"status": "error", "data": None, "error": err}


def impact(q):
    try:
        return abs(float(q.get("priceImpactPct") or 0.0))  # a fraction: 0.01 = 1%
    except (TypeError, ValueError):
        return None


def router(q):
    return ", ".join(sorted({(x.get("swapInfo") or {}).get("label", "?") for x in (q or {}).get("routePlan") or []}))


_route_cache = {}  # mint -> (ts, result)


def sell_route(client, mint, size_sol, max_impact=None, now=None, cache_s=None):
    """Can the coins a size_sol buy would get be sold back to SOL right now? Quote buy SOL->coin for the size, then
    coin->SOL for what came out. -> {"ok": bool, "status": ok|no_route|impact|error, "why", "impact", "out_sol"}.
    ok is False only on a real "no" (no route, or price impact over max_impact); API errors return ok=True
    (status "error") so an outage never blocks the paper bot. Cached per coin for cache_s seconds."""
    import time as _t
    now = now or _t.time()
    max_impact = config.SELL_ROUTE_MAX_IMPACT if max_impact is None else max_impact
    cache_s = config.SELL_ROUTE_CACHE_S if cache_s is None else cache_s
    hit = _route_cache.get(mint)
    if hit and now - hit[0] < cache_s:
        return dict(hit[1], cached=True)
    lam = int(size_sol * 1e9)
    b = quote(client, SOL_MINT, mint, lam)
    if b["status"] == "ok":
        s = quote(client, mint, SOL_MINT, int(b["data"]["outAmount"]))
    else:
        s = b
    if s["status"] == "error":
        res = {"ok": True, "status": "error", "why": f"Jupiter quote error ({s['error']})", "impact": None, "out_sol": None}
    elif s["status"] == "no_route":
        side = "buy" if b["status"] != "ok" else "sell"
        res = {"ok": False, "status": "no_route", "why": f"no Jupiter {side} route ({s['error']})", "impact": None, "out_sol": None}
    else:
        imp = impact(s["data"])
        out_sol = int(s["data"]["outAmount"]) / 1e9
        if imp is not None and imp > max_impact:
            res = {"ok": False, "status": "impact", "impact": imp, "out_sol": out_sol,
                   "why": f"selling back would move the price {100 * imp:.1f}% (> {100 * max_impact:.0f}%, via {router(s['data'])})"}
        else:
            res = {"ok": True, "status": "ok", "impact": imp, "out_sol": out_sol, "why": f"sell route via {router(s['data'])}"}
    if res["status"] != "error":  # errors are not cached: the next buy tries again
        _route_cache[mint] = (now, res)
        if len(_route_cache) > 2000:
            for k in sorted(_route_cache, key=lambda k: _route_cache[k][0])[:1000]:
                _route_cache.pop(k, None)
    return res
