"""Jupiter Ultra: order (a ready transaction for our wallet) and execute (Jupiter lands our signed transaction).
Keyed host when JUPITER_API_KEY is set in the environment, the keyless lite host otherwise."""
import httpx

from . import config


def _base():
    if config.JUPITER_API_KEY:
        return "https://api.jup.ag/ultra/v1", {"x-api-key": config.JUPITER_API_KEY}
    return "https://lite-api.jup.ag/ultra/v1", {}


def order(http, inp, out, amount, taker, slippage_bps=None):
    """-> {"ok": bool, "data": order json (transaction, requestId, outAmount, ...), "error"}."""
    base, hdr = _base()
    p = {"inputMint": inp, "outputMint": out, "amount": str(int(amount)), "taker": taker}
    if slippage_bps:
        p["slippageBps"] = int(slippage_bps)
    try:
        r = http.get(base + "/order", params=p, headers=hdr, timeout=10)
        d = r.json()
    except (httpx.HTTPError, ValueError) as e:
        return {"ok": False, "data": None, "error": f"order: {type(e).__name__}"}
    if r.status_code != 200 or not d.get("transaction") or not d.get("requestId"):
        return {"ok": False, "data": d, "error": f"order HTTP {r.status_code}: {str(d.get('error') or d.get('errorMessage') or 'no transaction')[:160]}"}
    return {"ok": True, "data": d, "error": None}


def execute(http, signed_b64, request_id, timeout=30):
    """-> {"status": "Success"|"Failed"|"timeout"|"error", "signature", "code", "error", "data"}.
    "timeout"/"error" mean we don't know: check the signature on chain before doing anything else."""
    base, hdr = _base()
    try:
        r = http.post(base + "/execute", json={"signedTransaction": signed_b64, "requestId": request_id},
                      headers=hdr, timeout=timeout)
    except httpx.TimeoutException:
        return {"status": "timeout", "signature": None, "code": None, "error": "execute timed out", "data": None}
    except httpx.HTTPError as e:
        return {"status": "error", "signature": None, "code": None, "error": f"execute: {type(e).__name__}", "data": None}
    try:
        d = r.json()
    except ValueError:
        d = {}
    if r.status_code != 200:
        return {"status": "error", "signature": d.get("signature"), "code": d.get("code"),
                "error": f"execute HTTP {r.status_code}: {str(d.get('error') or '')[:160]}", "data": d}
    st = "Success" if d.get("status") == "Success" else "Failed"
    return {"status": st, "signature": d.get("signature"), "code": d.get("code"),
            "error": None if st == "Success" else str(d.get("error") or d.get("status"))[:200], "data": d}
