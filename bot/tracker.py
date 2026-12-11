"""Coin tracker (memecoins): researches every coin that passes the safety filters and follows what happens next.

For each coin that passed:
- Profile: website and socials, image, DexScreener boosts, market cap, pair age when it passed (DexScreener),
  and the RugCheck risk score and danger flags.
- Outcome: price and liquidity at the moment it passed, then its return after 15 min, 1 h and 4 h, the best and
  worst point since, and where it is now. From that it gets a verdict: runner, mooned, steady, fading, rugged, dead.
- Trades: which desks bought it and how they did.
The dashboard's Tracker tab also compares outcomes by profile (for example coins with a website vs without),
so you can see which checks actually matter.

Run:  python -m bot.tracker
"""
import json
import logging
import signal
import time

import httpx

from . import config, db

log = logging.getLogger("tracker")
EVERY = config._f("TRACKER_EVERY", 60)
INFO_REFRESH = 1800      # re-read socials / RugCheck every 30 min
DEX = "https://api.dexscreener.com/tokens/v1/solana/{}"
RUGCHECK = "https://api.rugcheck.xyz/v1/tokens/{}/report/summary"
MILESTONES = (("ret_15m", 15), ("ret_1h", 60), ("ret_4h", 240))


def register(conn):
    """Start tracking coins that passed (first time we see them passed or traded)."""
    rows = conn.execute(
        "SELECT t.mint, t.symbol, t.source, t.dex, COALESCE(t.checked_at, t.first_seen) AS passed_at, t.rescreen_count "
        "FROM tokens t LEFT JOIN token_research r ON r.mint = t.mint "
        "WHERE t.status IN ('passed','traded') AND r.mint IS NULL").fetchall()
    for t in rows:
        s = conn.execute("SELECT ts, price_usd, liquidity_usd, fdv_usd FROM snapshots WHERE mint=? AND ts>=? "
                         "AND price_usd > 0 ORDER BY ts LIMIT 1", (t["mint"], t["passed_at"] - 60)).fetchone()
        conn.execute(
            "INSERT INTO token_research(mint, symbol, source, dex, passed_at, revived, pass_price, pass_liq, pass_mcap) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (t["mint"], t["symbol"], t["source"], t["dex"], t["passed_at"], 1 if (t["rescreen_count"] or 0) > 0 else 0,
             s["price_usd"] if s else None, s["liquidity_usd"] if s else None, s["fdv_usd"] if s else None))
    return len(rows)


def enrich(conn, client):
    """Socials and boosts from DexScreener (30 coins per call), danger flags from RugCheck."""
    due = conn.execute("SELECT mint FROM token_research WHERE COALESCE(info_at,0) < ? ORDER BY passed_at DESC LIMIT 60",
                       (time.time() - INFO_REFRESH,)).fetchall()
    mints = [r["mint"] for r in due]
    for i in range(0, len(mints), 30):
        chunk = mints[i:i + 30]
        try:
            r = client.get(DEX.format(",".join(chunk)), timeout=20)
            r.raise_for_status()
            pairs = r.json() or []
        except Exception as e:
            log.warning("DexScreener info failed: %s", e)
            return
        best = {}
        for p in pairs:  # keep the most liquid pair per coin
            m = (p.get("baseToken") or {}).get("address")
            if m in chunk and (p.get("liquidity") or {}).get("usd", 0) >= (best.get(m, {}).get("liquidity") or {}).get("usd", -1):
                best[m] = p
        for m in chunk:
            p = best.get(m) or {}
            info = p.get("info") or {}
            socials = {s.get("type"): s.get("url") for s in info.get("socials") or []}
            sites = info.get("websites") or []
            created = p.get("pairCreatedAt")
            conn.execute(
                "UPDATE token_research SET website=?, twitter=?, telegram=?, n_socials=?, has_image=?, boosts=?, "
                "mcap_now=?, pair_created=?, dex_url=?, info_at=? WHERE mint=?",
                (sites[0].get("url") if sites else None, socials.get("twitter"), socials.get("telegram"),
                 len(socials) + len(sites), 1 if info.get("imageUrl") else 0, (p.get("boosts") or {}).get("active", 0),
                 p.get("marketCap") or p.get("fdv"), created / 1000 if created else None, p.get("url"), time.time(), m))
        conn.commit()
    for m in mints[:20]:  # RugCheck is slower; spread the calls
        try:
            r = client.get(RUGCHECK.format(m), timeout=15)
            if r.status_code != 200:
                continue
            d = r.json()
        except Exception:
            continue
        dangers = [x.get("name") for x in d.get("risks") or [] if x.get("level") == "danger"]
        warns = [x.get("name") for x in d.get("risks") or [] if x.get("level") == "warn"]
        conn.execute("UPDATE token_research SET rug_score=?, rug_dangers=?, rug_warnings=? WHERE mint=?",
                     (d.get("score_normalised"), json.dumps(dangers), json.dumps(warns), m))
        conn.commit()
        time.sleep(0.5)
    conn.commit()


def follow(conn):
    """Update returns, extremes, liquidity, trades and the verdict for coins passed in the last 48 h."""
    now = time.time()
    for r in conn.execute("SELECT * FROM token_research WHERE passed_at > ?", (now - 48 * 3600,)).fetchall():
        p0, l0 = r["pass_price"], r["pass_liq"]
        if not p0:
            s = conn.execute("SELECT price_usd, liquidity_usd FROM snapshots WHERE mint=? AND ts>=? AND price_usd>0 "
                             "ORDER BY ts LIMIT 1", (r["mint"], r["passed_at"] - 60)).fetchone()
            if not s:
                continue
            p0, l0 = s["price_usd"], s["liquidity_usd"]
            conn.execute("UPDATE token_research SET pass_price=?, pass_liq=? WHERE mint=?", (p0, l0, r["mint"]))
        if (r["last_seen"] and r["verdict"] in ("rugged", "mooned", "dead") and all(r[c] is not None for c, _ in MILESTONES)
                and now - r["last_seen"] > 3600):  # settled: skip unless a new price arrived (one indexed lookup)
            newest = conn.execute("SELECT MAX(ts) FROM snapshots WHERE mint=?", (r["mint"],)).fetchone()[0]
            if not newest or newest <= r["last_seen"]:
                continue
        agg = conn.execute("SELECT MAX(price_usd) hi, MIN(price_usd) lo, MAX(ts) last FROM snapshots "
                           "WHERE mint=? AND ts>=? AND price_usd>0", (r["mint"], r["passed_at"])).fetchone()
        last = conn.execute("SELECT price_usd, liquidity_usd, ts FROM snapshots WHERE mint=? AND price_usd>0 "
                            "ORDER BY ts DESC LIMIT 1", (r["mint"],)).fetchone()
        if not last:
            continue
        vals = {"price_now": last["price_usd"], "liq_now": last["liquidity_usd"], "last_seen": last["ts"],
                "ret_now": last["price_usd"] / p0 - 1, "peak_ret": (agg["hi"] or p0) / p0 - 1,
                "low_ret": (agg["lo"] or p0) / p0 - 1}
        tok = conn.execute("SELECT status, tracking FROM tokens WHERE mint=?", (r["mint"],)).fetchone()
        gone = bool(tok) and (tok["status"] == "dead" or not tok["tracking"]) and now - (last["ts"] or 0) > 600
        for col, mins in MILESTONES:
            if r[col] is None and now - r["passed_at"] >= mins * 60:
                t1 = r["passed_at"] + mins * 60  # only a price within 10 min of the milestone counts (no data gaps)
                s = conn.execute("SELECT price_usd FROM snapshots WHERE mint=? AND ts>=? AND ts<? AND price_usd>0 "
                                 "ORDER BY ts LIMIT 1", (r["mint"], t1, t1 + 600)).fetchone()
                if s:
                    vals[col] = s["price_usd"] / p0 - 1
                elif gone:  # the collector dropped it before the milestone (dead pair): use its last price
                    vals[col] = last["price_usd"] / p0 - 1
        tr = conn.execute("SELECT strategy, COUNT(*) n, COALESCE(SUM(pnl_sol),0) pnl, SUM(status='open') open "
                          "FROM trades WHERE mint=? GROUP BY strategy", (r["mint"],)).fetchall()
        vals["traded_by"] = json.dumps([{"desk": t["strategy"], "n": t["n"], "pnl": t["pnl"], "open": t["open"]} for t in tr])
        vals["trade_pnl"] = sum(t["pnl"] for t in tr) if tr else None
        # a missing/zero liquidity reading alone is not proof of a rug (feeds glitch); a real pull also hits price
        liq_drop = (last["liquidity_usd"] / l0) if l0 and last["liquidity_usd"] else (0 if l0 and vals["ret_now"] <= -0.5 else 1)
        stale = gone or now - (last["ts"] or 0) > 1800
        if liq_drop < 0.3 or vals["ret_now"] <= -0.8:
            v, why = "rugged", (f"liquidity down {100 * (1 - liq_drop):.0f}% since it passed" if liq_drop < 0.3
                                else f"price down {100 * -vals['ret_now']:.0f}% since it passed")
        elif vals["peak_ret"] >= 1.0:
            v, why = "mooned", f"peaked at +{100 * vals['peak_ret']:.0f}% after passing"
        elif stale:
            v, why = "dead", "no trading data for 30+ minutes"
        elif vals["ret_now"] >= 0.3:
            v, why = "runner", f"up {100 * vals['ret_now']:.0f}% since it passed"
        elif vals["ret_now"] <= -0.4:
            v, why = "fading", f"down {100 * -vals['ret_now']:.0f}% since it passed"
        else:
            v, why = "steady", "within -40% / +30% of its pass price"
        if v != r["verdict"] and r["verdict"] is not None and v in ("rugged", "mooned"):
            db.log_event(conn, "tracker", v, f"{r['symbol']} {v}: {why}", r["mint"])
        vals["verdict"], vals["verdict_note"], vals["updated_at"] = v, why, now
        conn.execute(f"UPDATE token_research SET {', '.join(k + '=?' for k in vals)} WHERE mint=?",
                     (*vals.values(), r["mint"]))
        conn.commit()  # one coin at a time: the slow reads for the next coin run without the write lock
    conn.commit()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    conn = db.connect()
    stopped = []
    signal.signal(signal.SIGTERM, lambda *_: stopped.append(1))
    signal.signal(signal.SIGINT, lambda *_: stopped.append(1))
    log.info("Coin tracker running on %s. Ctrl+C to stop.", db.DB_PATH)
    nxt = 0.0
    with httpx.Client(headers={"User-Agent": config.USER_AGENT}, follow_redirects=True) as client:
        while not stopped:
            if time.time() >= nxt:
                try:
                    n = register(conn)
                    conn.commit()
                    enrich(conn, client)
                    follow(conn)
                    total = conn.execute("SELECT COUNT(*) FROM token_research").fetchone()[0]
                    db.beat(conn, "tracker", "ok", f"tracking {total} coins that passed ({n} new)")
                    conn.commit()
                except Exception:
                    log.exception("tracker round failed")
                    db.beat(conn, "tracker", "error", "round failed, will retry")
                    conn.commit()
                nxt = time.time() + EVERY
            time.sleep(1)


if __name__ == "__main__":
    main()
