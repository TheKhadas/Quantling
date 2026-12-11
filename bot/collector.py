"""Live data collector: discovers new Solana memecoins, snapshots their market data,
and runs safety checks. Read-only: no wallet, no trading.

Run:  python -m bot.collector
"""
import asyncio
import json
import logging
import signal
import time

import httpx

from . import config, db, safety
from .rescreen import RugCheck
from .sources import DexScreener, GeckoTerminal, SolanaRPC, pumpfun_stream

log = logging.getLogger("collector")


def short(mint):
    return mint[:4] + "…" + mint[-4:]


class Collector:
    def __init__(self, conn, client):
        self.conn = conn
        self.dex = DexScreener(client)
        self.gecko = GeckoTerminal(client)
        self.rpc = SolanaRPC(client)
        self.rug = RugCheck(client)
        self.latest = {}  # mint -> latest parsed pair
        self.idle = {}  # mint -> first time we saw it with no liquidity and no trades (dead pool)
        self.stop = asyncio.Event()
        self.lock = asyncio.Lock()

    # ---------------- discovery ----------------
    async def add_token(self, mint, source, info=None):
        info = info or {}
        if config.excluded(mint, info.get("symbol")):  # wrapped SOL, stablecoins, LSTs: not memecoins
            return False
        async with self.lock:
            now = time.time()
            sym = info.get("symbol") or short(mint)
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO tokens(mint, symbol, name, source, first_seen, last_update, status, tracking) "
                "VALUES (?,?,?,?,?,?, 'new', 1)",
                (mint, sym, info.get("name") or sym, source, now, now),
            )
            if cur.rowcount == 0:  # already known
                self.conn.commit()  # end the implicit transaction now: never hold the write lock across awaits
                return False
            db.log_event(self.conn, "sources", "fetch", f"{source} found new token {sym}", mint)
            db.log_event(self.conn, "collector", "store", f"Now tracking {sym}", mint)
            self.conn.commit()
        return True

    async def _discovery_loop(self, name, fn, every):
        while not self.stop.is_set():
            try:
                found = await fn()
                new = 0
                for mint, src in found.items():
                    new += await self.add_token(mint, src)
                db.beat(self.conn, "sources", "ok", f"{name}: {len(found)} seen, {new} new")
                self.conn.commit()
                log.info("%s: %d tokens seen, %d new", name, len(found), new)
            except Exception:
                log.exception("%s discovery failed", name)
                db.beat(self.conn, "sources", "error", f"{name} failed, retrying")
                self.conn.commit()
            await self._sleep(every)

    async def _on_pumpfun(self, mint, info):
        await self.add_token(mint, "pump.fun", info)

    # ---------------- snapshots ----------------
    def tracked_mints(self):
        cutoff = time.time() - config.TRACK_HOURS * 3600
        self.conn.execute("UPDATE tokens SET tracking=0 WHERE tracking=1 AND first_seen < ?", (cutoff,))
        self.conn.commit()  # commit before the (slow) DexScreener calls, or every other worker waits on our lock
        # tokens we hold a position in are always refreshed first, however old they are,
        # so exits (stop loss, take profit, time limit) always see a live price
        rows = self.conn.execute(
            "SELECT mint FROM tokens WHERE (tracking=1 AND status != 'rejected') "
            "OR mint IN (SELECT mint FROM trades WHERE status='open') "
            "ORDER BY (mint IN (SELECT mint FROM trades WHERE status='open')) DESC, "
            "(status IN ('passed','traded')) DESC, first_seen DESC LIMIT ?",  # coins that passed beat the unchecked queue
            (config.MAX_TRACKED,),
        ).fetchall()
        out = [r["mint"] for r in rows]
        seen = set(out)
        if config.NEW_TRACK_SLOTS:  # unchecked new coins always get some slots of their own
            out += [r[0] for r in self.conn.execute(
                "SELECT mint FROM tokens WHERE status='new' AND first_seen >= ? ORDER BY first_seen DESC LIMIT ?",
                (cutoff, config.NEW_TRACK_SLOTS + len(seen))) if r[0] not in seen][:config.NEW_TRACK_SLOTS]
        return out

    async def snapshot_once(self):
        mints = self.tracked_mints()
        if not mints:
            return 0
        pairs = await self.dex.pairs_for(mints)
        self.looked_up = (getattr(self, "looked_up", set()) - set(mints)) | getattr(self.dex, "looked_up", set(mints))
        now = time.time()
        async with self.lock:
            for mint, p in pairs.items():
                self.latest[mint] = p
                self.conn.execute(
                    "INSERT INTO snapshots(mint, ts, price_usd, liquidity_usd, fdv_usd, vol_m5, vol_h1, buys_m5, "
                    "sells_m5, change_m5, change_h1) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (mint, now, p["price_usd"], p["liquidity_usd"], p["fdv_usd"], p["vol_m5"], p["vol_h1"],
                     p["buys_m5"], p["sells_m5"], p["change_m5"], p["change_h1"]),
                )
                self.conn.execute(
                    "UPDATE tokens SET last_update=?, price=?, liquidity_usd=?, volume_5m_usd=?, market_cap_usd=?, "
                    "pair_address=?, dex=?, pair_created_at=?, "
                    "symbol=CASE WHEN symbol LIKE '%…%' AND ? IS NOT NULL THEN ? ELSE symbol END, "
                    "name=CASE WHEN name LIKE '%…%' AND ? IS NOT NULL THEN ? ELSE name END WHERE mint=?",
                    (now, p["price_usd"], p["liquidity_usd"], p["vol_m5"], p["fdv_usd"], p["pair_address"], p["dex"],
                     p["pair_created_at"], p["symbol"], p["symbol"], p["name"], p["name"], mint),
                )
            # dead coins (no liquidity reading and no trades for DEAD_AFTER_MIN) stop being snapshotted, so their slots go
            # to new coins (before this, dead coins filled most of the MAX_TRACKED slots and new coins fell off the list)
            held = {r[0] for r in self.conn.execute("SELECT DISTINCT mint FROM trades WHERE status='open'")}
            dropped = 0
            for mint, p in pairs.items():
                if (p["liquidity_usd"] or 0) > 0 or (p["buys_m5"] or 0) + (p["sells_m5"] or 0) > 0:
                    self.idle.pop(mint, None)
                    continue
                first = self.idle.setdefault(mint, now)
                if now - first >= config.DEAD_AFTER_MIN * 60 and mint not in held:
                    self.conn.execute("UPDATE tokens SET tracking=0, status=CASE WHEN status IN ('passed','traded','new') "
                                      "THEN 'dead' ELSE status END WHERE mint=?", (mint,))
                    self.idle.pop(mint, None)
                    dropped += 1
            if dropped:
                db.log_event(self.conn, "collector", "store", f"stopped tracking {dropped} dead coins (no liquidity, no trades "
                             f"for {config.DEAD_AFTER_MIN:g} min)")
            db.beat(self.conn, "collector", "ok", f"tracking {len(mints)} tokens, {len(pairs)} with live pairs")
            self.conn.commit()
        return len(pairs)

    async def _snapshot_loop(self):
        while not self.stop.is_set():
            try:
                n = await self.snapshot_once()
                log.info("snapshot: %d pairs updated", n)
            except Exception:
                log.exception("snapshot failed")
                db.beat(self.conn, "collector", "error", "snapshot failed, retrying")
                self.conn.commit()
            await self._sleep(config.SNAPSHOT_EVERY)

    # ---------------- safety ----------------
    async def check_one(self, row):
        mint, sym = row["mint"], row["symbol"]
        if not self.latest:
            return None  # just (re)started: wait for the first market snapshot instead of calling every coin pairless
        pair = self.latest.get(mint)
        age_min = (time.time() - row["first_seen"]) / 60
        if pair is None and age_min < config.PUMPFUN_GRACE_MIN:
            return None  # no market data yet, check again later
        if pair is None and mint not in getattr(self, "looked_up", set()):
            return None  # never actually looked up (no slot yet, or the request failed): don't call it pairless
        info = await self.rpc.mint_info(mint)
        top = None
        pre = safety.evaluate(pair, info, None)
        if not pre and info:  # only spend the extra RPC call on tokens that passed everything else
            top = await self.rpc.top_holder_pct(mint, info.get("supply"))
        flags = safety.evaluate(pair, info, top)
        score, rug_note = None, ""
        if not flags:  # RugCheck dangers (dev who rugged before, one wallet holding a big chunk, mint/freeze...)
            rflags, score = await self.rug.flags(mint)
            if rflags is None:
                if age_min < config.HOLDER_CHECK_WAIT_MIN:
                    return None  # report not ready yet, retry next round
                rug_note = ", rugcheck unavailable"
            else:  # RugCheck's holder dangers also cover our own holder check when the public RPC can't answer it
                flags = [f for f in rflags if f.startswith("rugcheck danger")
                         and f.split(": ", 1)[-1] not in config.RUGCHECK_FIRST_IGNORE]
                rug_note = f", rugcheck {score}" if score is not None else ""
        status = "rejected" if flags else "passed"
        async with self.lock:
            self.conn.execute(
                "UPDATE tokens SET status=?, rug_flags=?, checked_at=?, tracking=?, "
                "rugcheck_score=COALESCE(?, rugcheck_score) WHERE mint=?",
                (status, json.dumps(flags), time.time(), 0 if flags else 1, score, mint),
            )
            if flags:
                db.log_event(self.conn, "filter", "reject", f"Rejected {sym}: {flags[0]}", mint)
            else:
                extra = f", top10 {top:.0f}%" if top is not None else ", holder check skipped"
                db.log_event(self.conn, "filter", "pass",
                             f"{sym} passed (liq ${pair['liquidity_usd']:,.0f}{extra}{rug_note})", mint)
            self.conn.commit()
        return status

    async def _safety_loop(self):
        while not self.stop.is_set():
            try:
                rows = self.conn.execute(
                    "SELECT mint, symbol, first_seen FROM tokens WHERE status='new' ORDER BY first_seen"
                ).fetchall()
                # coins that already trade on a DEX first; pump.fun coins still waiting for a pair can't block the queue
                rows = sorted(rows, key=lambda r: (r["mint"] not in self.latest, r["first_seen"]))[:25]
                done = 0
                for r in rows:
                    if self.stop.is_set():
                        break
                    done += (await self.check_one(r)) is not None
                db.beat(self.conn, "filter", "ok", f"{len(rows)} waiting, {done} checked this round")
                self.conn.commit()
            except Exception:
                log.exception("safety loop failed")
                db.beat(self.conn, "filter", "error", "safety checks failed, retrying")
                self.conn.commit()
            await self._sleep(config.SAFETY_EVERY)

    # ---------------- plumbing ----------------
    async def _sleep(self, secs):
        try:
            await asyncio.wait_for(self.stop.wait(), timeout=secs)
        except asyncio.TimeoutError:
            pass

    async def run(self):
        tasks = [
            self._discovery_loop("DexScreener", self.dex.discover, config.DEX_DISCOVERY_EVERY),
            self._discovery_loop("GeckoTerminal", self.gecko.discover, config.GECKO_DISCOVERY_EVERY),
            self._snapshot_loop(),
            self._safety_loop(),
        ]
        if config.ENABLE_PUMPFUN:
            tasks.append(pumpfun_stream(self._on_pumpfun, self.stop))
        await asyncio.gather(*tasks)


async def amain():
    conn = db.connect()
    headers = {"User-Agent": config.USER_AGENT}
    async with httpx.AsyncClient(headers=headers, follow_redirects=True) as client:
        c = Collector(conn, client)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, c.stop.set)
        log.info("Collector running, writing to %s. Ctrl+C to stop.", db.DB_PATH)
        await c.run()
    log.info("Stopped.")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(amain())


if __name__ == "__main__":
    main()
