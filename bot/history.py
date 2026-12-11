"""Crypto history backfill: loads months of Binance 1-minute candles (public data, no key) into the crypto
database as snapshots, so the optimizer, the research brain and the time machine learn from real history
instead of waiting days for it to pile up. Only fills the gap before the oldest snapshot each coin already has.

Run:  BOT_MARKET=crypto BOT_DB=data/crypto.db python -m bot.history --days 60
"""
import argparse
import asyncio
import logging
import time

import httpx

from . import config, db
from .crypto import snaps_from_klines

log = logging.getLogger("history")
STEP = 1000 * 60_000  # 1000 one-minute candles per request


async def fetch(http, sem, sym, start_ms, end_ms):
    out, t = [], start_ms
    while t < end_ms:
        async with sem:
            for attempt in range(5):
                r = await http.get("/api/v3/klines", params={"symbol": sym, "interval": "1m", "startTime": t,
                                                             "endTime": min(end_ms, t + STEP) - 1, "limit": 1000})
                if r.status_code in (418, 429):
                    await asyncio.sleep(int(r.headers.get("Retry-After", 30)))
                    continue
                r.raise_for_status()
                break
            kl = r.json()
        if not kl:
            t += STEP
            continue
        out += kl
        t = int(kl[-1][0]) + 60_000
    return out


async def run(days):
    conn = db.connect()
    syms = [r[0] for r in conn.execute("SELECT mint FROM tokens WHERE status IN ('passed','traded')").fetchall()]
    end_now = int(time.time() // 60 * 60 * 1000)
    sem = asyncio.Semaphore(4)
    async with httpx.AsyncClient(base_url=config.BINANCE, timeout=20, headers={"User-Agent": "quantling/0.1"}) as http:
        total = 0
        for sym in syms:
            first = conn.execute("SELECT MIN(ts) FROM snapshots WHERE mint=?", (sym,)).fetchone()[0]
            end_ms = int(first * 1000) - 60_000 if first else end_now
            start_ms = end_now - int(days * 86400 * 1000) - 65 * 60_000  # +65 min so the first rows have 1h context
            if end_ms - start_ms < 2 * 60 * 60_000:
                continue
            depth = conn.execute("SELECT liquidity_usd FROM tokens WHERE mint=?", (sym,)).fetchone()[0]
            # split the range into chunks fetched in parallel
            span = (end_ms - start_ms) // 4 + 1
            parts = await asyncio.gather(*(fetch(http, sem, sym, start_ms + i * span, min(end_ms, start_ms + (i + 1) * span))
                                           for i in range(4)))
            kl = sorted({int(k[0]): k for p in parts for k in p}.values(), key=lambda k: int(k[0]))
            snaps = [s for s in snaps_from_klines(kl, depth) if not first or s["ts"] < first]
            conn.executemany(
                "INSERT INTO snapshots(mint, ts, price_usd, liquidity_usd, fdv_usd, vol_m5, vol_h1, buys_m5, sells_m5, "
                "change_m5, change_h1) VALUES (?,?,?,?,NULL,?,?,?,?,?,?)",
                [(sym, s["ts"], s["price_usd"], s["liquidity_usd"], s["vol_m5"], s["vol_h1"], s["buys_m5"], s["sells_m5"],
                  s["change_m5"], s["change_h1"]) for s in snaps])
            conn.commit()
            total += len(snaps)
            log.info("%s: %d minutes added", sym, len(snaps))
        db.log_event(conn, "sources", "fetch", f"Loaded {days:g} days of Binance history: {total:,} minutes for {len(syms)} coins")
        conn.commit()
    return total


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=60)
    if not config.CRYPTO:
        raise SystemExit("crypto mode only: BOT_MARKET=crypto BOT_DB=data/crypto.db python -m bot.history")
    print(f"added {asyncio.run(run(ap.parse_args().days)):,} snapshots")


if __name__ == "__main__":
    main()
