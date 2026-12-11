"""Re-screening process: gives rejected coins a second look.

Coins rejected for reasons that can change (thin liquidity, no trading yet, mint authority
not yet revoked, top holders too concentrated) are re-checked every few minutes. A coin that
now passes the normal checks also has to pass extra screening (holder concentration and a
RugCheck report) before it is revived and goes back to the collector's watchlist. Coins
with hard red flags, or that keep failing, are dropped for good (status 'dead').

Run:  python -m bot.rescreen
"""
import asyncio
import json
import logging
import signal
import time

import httpx

from . import config, db, safety
from .sources import DexScreener, RateLimiter, SolanaRPC, get_json

log = logging.getLogger("rescreen")

# Reasons that can never improve: drop the coin immediately.
HARD = ("freeze authority", "honeypot", "rugcheck danger")


def is_hard(flags):
    return any(h in f for f in flags for h in HARD)


class RugCheck:
    URL = "https://api.rugcheck.xyz/v1/tokens/{}/report/summary"

    def __init__(self, client):
        self.c = client
        self.lim = RateLimiter(20)

    async def flags(self, mint):
        """Extra screening flags from RugCheck. Returns (flags, score) or (None, None) if unavailable."""
        data = await get_json(self.c, self.URL.format(mint), self.lim, retries=2)
        if not isinstance(data, dict):
            return None, None
        flags = []
        for r in data.get("risks") or []:
            if (r.get("level") or "").lower() == "danger":
                flags.append(f"rugcheck danger: {r.get('name', 'unknown risk')}")
        score = data.get("score_normalised")
        if score is not None and score > config.RUGCHECK_MAX_SCORE:
            flags.append(f"rugcheck risk score {score} > {config.RUGCHECK_MAX_SCORE}")
        lp = data.get("lpLockedPct")
        if lp is not None and lp < config.MIN_LP_LOCKED_PCT:
            flags.append(f"only {lp:.0f}% of liquidity locked")
        return flags, score


class Rescreener:
    def __init__(self, conn, client):
        self.conn = conn
        self.dex = DexScreener(client)
        self.rpc = SolanaRPC(client)
        self.rug = RugCheck(client)
        self.stop = asyncio.Event()

    def candidates(self):
        now = time.time()
        return self.conn.execute(
            "SELECT mint, symbol, rug_flags, rescreen_count, first_seen FROM tokens "
            "WHERE status='rejected' AND first_seen > ? AND COALESCE(rescreen_at, checked_at, 0) < ? "
            "ORDER BY COALESCE(rescreen_at, checked_at, 0) LIMIT ?",
            (now - config.RESCREEN_MAX_AGE_H * 3600, now - config.RESCREEN_GAP_MIN * 60, config.RESCREEN_BATCH),
        ).fetchall()

    def _save(self, mint, status, flags, tries, tracking, score=None):
        self.conn.execute(
            "UPDATE tokens SET status=?, rug_flags=?, rescreen_count=?, rescreen_at=?, tracking=?, "
            "rugcheck_score=COALESCE(?, rugcheck_score) WHERE mint=?",
            (status, json.dumps(flags), tries, time.time(), tracking, score, mint),
        )

    async def screen(self, row, pair):
        mint, sym = row["mint"], row["symbol"]
        tries = (row["rescreen_count"] or 0) + 1
        old = json.loads(row["rug_flags"] or "[]")
        if is_hard(old):
            self._save(mint, "dead", old, tries, 0)
            db.log_event(self.conn, "rescreen", "bury", f"Dropped {sym}: {old[0]}", mint)
            return "dead"

        info = await self.rpc.mint_info(mint)
        flags = safety.evaluate(pair, info, None)
        score = None
        if not flags:  # passes the normal checks now: run the extra screening
            top = await self.rpc.top_holder_pct(mint, (info or {}).get("supply"))
            flags = safety.evaluate(pair, info, top)
            if not flags:
                rc_flags, score = await self.rug.flags(mint)
                if rc_flags is None:
                    flags = ["rugcheck report unavailable"]  # be strict: retry next round
                else:
                    flags = rc_flags

        if not flags:
            self._save(mint, "passed", [], tries, 1, score)
            db.log_event(self.conn, "rescreen", "revive",
                         f"{sym} revived on re-screen #{tries} (liq ${pair['liquidity_usd']:,.0f}, "
                         f"rugcheck {score})", mint)
            return "passed"
        if is_hard(flags) or tries >= config.RESCREEN_MAX_TRIES:
            self._save(mint, "dead", flags, tries, 0, score)
            why = flags[0] if is_hard(flags) else f"still failing after {tries} re-screens"
            db.log_event(self.conn, "rescreen", "bury", f"Dropped {sym}: {why}", mint)
            return "dead"
        self._save(mint, "rejected", flags, tries, 0, score)
        db.log_event(self.conn, "rescreen", "check", f"{sym} still rejected (#{tries}): {flags[0]}", mint)
        return "rejected"

    async def run_once(self):
        rows = self.candidates()
        if not rows:
            db.beat(self.conn, "rescreen", "ok", "no rejected coins due for a re-check")
            self.conn.commit()
            return {}
        db.beat(self.conn, "rescreen", "running", f"re-checking {len(rows)} rejected coins")
        self.conn.commit()
        pairs = await self.dex.pairs_for([r["mint"] for r in rows])
        out = {}
        for r in rows:
            if self.stop.is_set():
                break
            if r["mint"] not in getattr(self.dex, "looked_up", {r["mint"]}):
                continue  # the lookup failed: no verdict, and it doesn't use up one of the coin's re-screens
            res = await self.screen(r, pairs.get(r["mint"]))
            out[res] = out.get(res, 0) + 1
            self.conn.commit()
        db.beat(self.conn, "rescreen", "ok",
                f"last round: {out.get('passed', 0)} revived, {out.get('rejected', 0)} still rejected, "
                f"{out.get('dead', 0)} dropped")
        self.conn.commit()
        log.info("re-screen round: %s", out)
        return out

    async def run(self):
        while not self.stop.is_set():
            try:
                await self.run_once()
            except Exception:
                log.exception("re-screen round failed")
                db.beat(self.conn, "rescreen", "error", "round failed, retrying")
                self.conn.commit()
            try:
                await asyncio.wait_for(self.stop.wait(), timeout=config.RESCREEN_EVERY)
            except asyncio.TimeoutError:
                pass


async def amain():
    conn = db.connect()
    async with httpx.AsyncClient(headers={"User-Agent": config.USER_AGENT}, follow_redirects=True) as client:
        r = Rescreener(conn, client)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, r.stop.set)
        log.info("Re-screener running on %s. Ctrl+C to stop.", db.DB_PATH)
        await r.run()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(amain())


if __name__ == "__main__":
    main()
