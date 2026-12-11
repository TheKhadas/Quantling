"""Crypto collector: major coins from Binance public market data (no account, no API key).

Every 30 min it re-screens the coin list (most traded USDT pairs, no stablecoins), and every
minute it stores one snapshot per coin built from 1-minute candles. On start it backfills
recent candles so the strategies and the self-tuning loop have history right away.

Run:  BOT_MARKET=crypto BOT_DB=data/crypto.db python -m bot.crypto   (or ./start.sh crypto)
"""
import asyncio
import json
import logging
import signal
import time

import httpx

from . import config, db

log = logging.getLogger("crypto")

STABLES = {"USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDP", "USDE", "USDS", "USD1", "XUSD", "RLUSD", "BFUSD",
           "AEUR", "EUR", "EURI", "GBP", "TRY", "BRL", "PAXG", "WBTC", "WBETH", "BNSOL"}
LEVERAGED = ("UP", "DOWN", "BULL", "BEAR")
# tokenized stocks, gold and other non-crypto assets that trade against USDT
NON_CRYPTO = {"XAUT", "RWUSD", "U", "NVDAB", "SOXLB", "SOXSB", "MSTRB", "GOOGLB", "SPCXB", "ANTB", "SNDKB", "MUB",
              "TSLAB", "AAPLB", "AMZNB", "METAB", "MSFTB", "COINB", "HOODB", "CRCLB", "QQQB", "SPYB", "AMDB", "NFLXB"}


def snaps_from_klines(kl, depth_usd):
    """1-minute candles (oldest first) -> one snapshot per completed candle, same fields as memecoin mode."""
    close = [float(k[4]) for k in kl]
    qvol = [float(k[7]) for k in kl]
    out = []
    for i in range(5, len(kl)):
        trades = int(kl[i - 4][8]) + int(kl[i - 3][8]) + int(kl[i - 2][8]) + int(kl[i - 1][8]) + int(kl[i][8])
        v5 = sum(qvol[i - 4:i + 1])
        buy_q = sum(float(k[10]) for k in kl[i - 4:i + 1])
        buys = int(round(trades * buy_q / v5)) if v5 else 0
        out.append({
            "ts": int(kl[i][6]) / 1000.0,
            "price_usd": close[i],
            "liquidity_usd": depth_usd,
            "vol_m5": v5,
            "vol_h1": sum(qvol[max(0, i - 59):i + 1]),
            "buys_m5": buys,
            "sells_m5": max(0, trades - buys),
            "change_m5": 100 * (close[i] / close[i - 5] - 1) if close[i - 5] else 0.0,
            "change_h1": 100 * (close[i] / close[i - 60] - 1) if i >= 60 and close[i - 60] else None,
        })
    return out


class CryptoCollector:
    def __init__(self, conn):
        self.conn = conn
        self.stop = asyncio.Event()
        self.http = httpx.AsyncClient(base_url=config.BINANCE, timeout=15,
                                      headers={"User-Agent": "quantling/0.1"})
        self.sem = asyncio.Semaphore(5)
        self.depth = {}      # symbol -> depth proxy (24h volume / 100)
        self.last_ts = {}    # symbol -> ts of the last stored snapshot
        self.status = {}     # stage -> detail, re-sent every minute so the dashboard shows them alive

    async def get(self, path, **params):
        async with self.sem:
            for attempt in range(3):
                r = await self.http.get(path, params=params)
                if r.status_code in (418, 429):
                    wait = int(r.headers.get("Retry-After", 30))
                    log.warning("rate limited, waiting %ss", wait)
                    await asyncio.sleep(wait)
                    continue
                r.raise_for_status()
                return r.json()
        raise RuntimeError("rate limited")

    # ---------------- universe (filter + re-screen) ----------------
    async def refresh_universe(self):
        tick = await self.get("/api/v3/ticker/24hr")
        now = time.time()
        rows = []
        for t in tick:
            sym = t["symbol"]
            if not sym.endswith("USDT"):
                continue
            base = sym[:-4]
            if not base or base in STABLES or base in NON_CRYPTO or base in config.CRYPTO_EXCLUDE or base.endswith(LEVERAGED):
                continue
            if float(t.get("lastPrice") or 0) <= 0 or int(t.get("count") or 0) == 0:
                continue
            rows.append((float(t["quoteVolume"]), sym, base, float(t["lastPrice"]), float(t["priceChangePercent"] or 0),
                         float(t["highPrice"] or 0), float(t["lowPrice"] or 0)))
        rows.sort(reverse=True)
        self.conn.execute("UPDATE tokens SET rank=NULL")
        passed = rejected = revived = 0
        for rank, (vol, sym, base, price, chg, hi, lo) in enumerate(rows[:config.CRYPTO_TOP_N + 15], 1):
            reasons = []
            if rank > config.CRYPTO_TOP_N:
                reasons.append(f"rank #{rank} by volume, outside top {config.CRYPTO_TOP_N}")
            if vol < config.CRYPTO_MIN_VOL_24H:
                reasons.append(f"24h volume ${vol / 1e6:,.0f}M below ${config.CRYPTO_MIN_VOL_24H / 1e6:,.0f}M")
            self.depth[sym] = vol / 100
            ok = not reasons
            old = self.conn.execute("SELECT status FROM tokens WHERE mint=?", (sym,)).fetchone()
            if old is None:
                self.conn.execute(
                    "INSERT INTO tokens(mint, symbol, name, source, first_seen, last_update, price, liquidity_usd, "
                    "rug_flags, status, checked_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (sym, base, base, "binance", now, now, price, vol / 100, json.dumps(reasons),
                     "passed" if ok else "rejected", now))
                db.log_event(self.conn, "collector", "store", f"Now tracking {base}", sym)
                if ok:
                    db.log_event(self.conn, "filter", "pass", f"{base} passed: #{rank} by volume, ${vol / 1e6:,.0f}M/24h", sym)
                else:
                    db.log_event(self.conn, "filter", "reject", f"Rejected {base}: {reasons[0]}", sym)
            else:
                st = old["status"]
                if ok and st in ("rejected", "dead"):
                    self.conn.execute("UPDATE tokens SET status='passed', rug_flags='[]', tracking=1 WHERE mint=?", (sym,))
                    db.log_event(self.conn, "rescreen", "revive", f"{base} is back in the top {config.CRYPTO_TOP_N}, trading it again", sym)
                    revived += 1
                elif ok:
                    self.conn.execute("UPDATE tokens SET rug_flags='[]' WHERE mint=?", (sym,))
                elif st in ("passed", "traded"):
                    self.conn.execute("UPDATE tokens SET status='rejected', rug_flags=? WHERE mint=?", (json.dumps(reasons), sym))
                    db.log_event(self.conn, "rescreen", "bury", f"{base} dropped out: {reasons[0]}", sym)
                else:
                    self.conn.execute("UPDATE tokens SET rug_flags=?, rescreen_count=rescreen_count+1 WHERE mint=?",
                                      (json.dumps(reasons), sym))
                    db.log_event(self.conn, "rescreen", "check", f"{base} still out: {reasons[0]}", sym)
                self.conn.execute("UPDATE tokens SET checked_at=?, rescreen_at=?, liquidity_usd=? WHERE mint=?",
                                  (now, now, vol / 100, sym))
            self.conn.execute("UPDATE tokens SET rank=?, vol_24h=?, change_24h=?, high_24h=?, low_24h=?, price=? "
                              "WHERE mint=?", (rank, vol, chg, hi, lo, price, sym))
            passed += ok
            rejected += not ok
        self.status = {"filter": f"{passed} coins pass, {rejected} rejected",
                       "rescreen": f"coin list re-checked at {time.strftime('%H:%M')}, {revived} back in"}
        for stage, detail in self.status.items():
            db.beat(self.conn, stage, "ok", detail)
        self.conn.commit()
        log.info("universe: %d pass, %d rejected", passed, rejected)

    def tracked(self):
        return [r["mint"] for r in self.conn.execute(
            "SELECT mint FROM tokens WHERE status IN ('passed','traded') "
            "OR mint IN (SELECT mint FROM trades WHERE status='open')").fetchall()]

    # ---------------- candles -> snapshots ----------------
    async def update_symbol(self, sym, limit):
        kl = await self.get("/api/v3/klines", symbol=sym, interval="1m", limit=limit)
        if len(kl) < 7:
            return []
        kl = kl[:-1]  # drop the candle that is still forming
        snaps = snaps_from_klines(kl, self.depth.get(sym))
        if sym not in self.last_ts:
            r = self.conn.execute("SELECT MAX(ts) FROM snapshots WHERE mint=?", (sym,)).fetchone()
            self.last_ts[sym] = r[0] or 0
        return [s for s in snaps if s["ts"] > self.last_ts[sym]]

    def store(self, sym, snaps):
        for s in snaps:
            self.conn.execute(
                "INSERT INTO snapshots(mint, ts, price_usd, liquidity_usd, fdv_usd, vol_m5, vol_h1, buys_m5, sells_m5, "
                "change_m5, change_h1) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (sym, s["ts"], s["price_usd"], s["liquidity_usd"], None, s["vol_m5"], s["vol_h1"], s["buys_m5"],
                 s["sells_m5"], s["change_m5"], s["change_h1"]))
        if snaps:
            last = snaps[-1]
            self.last_ts[sym] = last["ts"]
            self.conn.execute("UPDATE tokens SET last_update=?, price=?, volume_5m_usd=?, change_h1=? WHERE mint=?",
                              (last["ts"], last["price_usd"], last["vol_m5"], last["change_h1"], sym))

    async def backfill(self):
        syms = self.tracked()
        need = int(config.CRYPTO_BACKFILL_MIN) + 66
        results = await asyncio.gather(*(self.update_symbol(s, min(1000, need)) for s in syms), return_exceptions=True)
        n = 0
        for sym, snaps in zip(syms, results):
            if isinstance(snaps, Exception):
                log.warning("backfill %s failed: %s", sym, snaps)
                continue
            self.store(sym, snaps)
            n += len(snaps)
        db.log_event(self.conn, "sources", "fetch", f"Backfilled {n} minutes of history for {len(syms)} coins")
        self.conn.commit()
        log.info("backfill: %d snapshots for %d coins", n, len(syms))

    async def snapshot_once(self):
        syms = self.tracked()
        results = await asyncio.gather(*(self.update_symbol(s, 70) for s in syms), return_exceptions=True)
        n, ok, top = 0, 0, None
        for sym, snaps in zip(syms, results):
            if isinstance(snaps, Exception):
                log.warning("klines %s failed: %s", sym, snaps)
                continue
            ok += 1
            self.store(sym, snaps)
            n += len(snaps)
            if sym == "BTCUSDT" and snaps:
                top = snaps[-1]["price_usd"]
        try:  # live 24h stats for the coins we trade (one call)
            tk = await self.get("/api/v3/ticker/24hr", symbols=json.dumps(syms, separators=(",", ":")))
            for t in tk:
                self.conn.execute("UPDATE tokens SET change_24h=?, vol_24h=?, high_24h=?, low_24h=? WHERE mint=?",
                                  (float(t["priceChangePercent"]), float(t["quoteVolume"]), float(t["highPrice"]),
                                   float(t["lowPrice"]), t["symbol"]))
        except Exception as e:
            log.warning("24h ticker failed: %s", e)
        db.log_event(self.conn, "sources", "fetch", f"Binance: 1m candles for {ok}/{len(syms)} coins")
        db.beat(self.conn, "sources", "ok", f"Binance public data, {ok}/{len(syms)} coins answered")
        if n:
            db.log_event(self.conn, "collector", "store",
                         f"Stored {n} price snapshots" + (f" · BTC ${top:,.0f}" if top else ""))
        db.beat(self.conn, "collector", "ok", f"tracking {len(syms)} coins, 1 snapshot per minute")
        for stage, detail in self.status.items():
            db.beat(self.conn, stage, "ok", detail)
        self.conn.commit()
        return n

    # ---------------- loops ----------------
    async def _sleep(self, sec):
        try:
            await asyncio.wait_for(self.stop.wait(), timeout=sec)
        except asyncio.TimeoutError:
            pass

    async def universe_loop(self):
        while not self.stop.is_set():
            await self._sleep(config.CRYPTO_UNIVERSE_EVERY)
            if self.stop.is_set():
                break
            try:
                await self.refresh_universe()
            except Exception:
                log.exception("universe refresh failed")
                db.beat(self.conn, "filter", "error", "coin list refresh failed, retrying")
                self.conn.commit()

    async def snapshot_loop(self):
        while not self.stop.is_set():
            # run just after each minute closes so the newest candle is complete
            await self._sleep(60 - (time.time() % 60) + 2)
            if self.stop.is_set():
                break
            try:
                n = await self.snapshot_once()
                log.info("snapshot: %d new", n)
            except Exception:
                log.exception("snapshot failed")
                db.beat(self.conn, "collector", "error", "snapshot failed, retrying")
                self.conn.commit()

    async def run(self):
        while not self.stop.is_set():
            try:
                await self.refresh_universe()
                await self.backfill()
                break
            except Exception:
                log.exception("start-up failed, retrying in 30s")
                db.beat(self.conn, "sources", "error", "Binance unreachable, retrying")
                self.conn.commit()
                await self._sleep(30)
        await asyncio.gather(self.universe_loop(), self.snapshot_loop())
        await self.http.aclose()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if not config.CRYPTO:
        raise SystemExit("set BOT_MARKET=crypto (use ./start.sh crypto)")
    conn = db.connect()
    c = CryptoCollector(conn)
    loop = asyncio.new_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, c.stop.set)
    log.info("Crypto collector running on %s. Ctrl+C to stop.", db.DB_PATH)
    loop.run_until_complete(c.run())


if __name__ == "__main__":
    main()
