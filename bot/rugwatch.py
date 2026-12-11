"""Records rug signals (bot/rugsignals.py) and checks which of them actually predict rugs.

Live:     every coin that passes screening gets its launch profile + RugCheck holder profile, saved at that
          moment (before any buy) in bot.db rug_profile. Outcomes come later from the tracker and our trades.
History:  when idle, launch profiles for random history coins (data/history.db), whose outcome is already known.
Validate: python -m bot.rugwatch --validate   rug rate by signal level, live and history.

Paper trading research only.
"""
import argparse
import json
import logging
import random
import signal
import time

from . import backfill, config, db
from .rugsignals import Chain, launch_profile, rugcheck_profile

log = logging.getLogger("rugwatch")
SCHEMA = """CREATE TABLE IF NOT EXISTS rug_profile (mint TEXT PRIMARY KEY, ts REAL, age_min REAL, launch TEXT, holders TEXT)"""
HSCHEMA = """CREATE TABLE IF NOT EXISTS hprofile (mint TEXT PRIMARY KEY, ts REAL, launch TEXT)"""


def live_step(conn, chain):
    conn.execute(SCHEMA)
    row = conn.execute(
        "SELECT t.mint, t.symbol, t.pair_created_at FROM tokens t LEFT JOIN rug_profile r ON r.mint=t.mint "
        "WHERE r.mint IS NULL AND t.status IN ('passed','traded') AND t.checked_at > ? AND t.mint LIKE '%pump' "
        "ORDER BY t.checked_at DESC LIMIT 1", (time.time() - 3 * 3600,)).fetchone()
    if not row:
        return False
    lp = launch_profile(chain, row["mint"])
    hp = rugcheck_profile(chain.http, row["mint"])
    if lp is None and time.time() - (row["pair_created_at"] or 0) < 3600:
        time.sleep(10)
        return False  # RPC busy: try again next round instead of saving an empty profile
    age = (time.time() - row["pair_created_at"]) / 60 if row["pair_created_at"] else None
    conn.execute("INSERT OR REPLACE INTO rug_profile(mint, ts, age_min, launch, holders) VALUES (?,?,?,?,?)",
                 (row["mint"], time.time(), age, json.dumps(lp), json.dumps(hp)))
    conn.commit()
    if lp and "dev_pct" in lp:
        log.info("%s: dev %.1f%%, bundle %.1f%% (%d wallets), snipers %.1f%% | top10 %s", row["symbol"], lp["dev_pct"],
                 lp["bundle_pct"], lp["bundle_wallets"], lp["snipe_pct"], (hp or {}).get("top10"))
    return True


def hist_step(chain):
    if time.time() - getattr(hist_step, "last", 0) < 45:
        return False  # history profiles are background work: leave the shared RPC to live coins
    hist_step.last = time.time()
    h = backfill.connect()
    h.execute(HSCHEMA)
    rows = h.execute("SELECT l.mint FROM launches l LEFT JOIN hprofile p ON p.mint=l.mint WHERE l.status='done' "
                     "AND p.mint IS NULL AND l.mint LIKE '%pump' LIMIT 400").fetchall()
    if not rows:
        h.close()
        return False
    m = random.choice(rows)[0]
    lp = launch_profile(chain, m)
    h.execute("INSERT OR REPLACE INTO hprofile(mint, ts, launch) VALUES (?,?,?)", (m, time.time(), json.dumps(lp)))
    h.commit()
    h.close()
    return True


# ---------------- validation ----------------
LAUNCH_KEYS = ["dev_pct", "bundle_pct", "bundle_wallets", "snipe_pct", "early_pct", "curve_txs", "curve_minutes"]
HOLDER_KEYS = ["top1", "top10", "insiders", "insider_wallets", "creator_pct", "creator_launches", "holders", "score"]


def buckets(points, key, n=3):
    """points: [(features, rugged)]. Rug rate in the low / middle / high third of one signal."""
    xs = sorted((f[key], y) for f, y in points if isinstance(f.get(key), (int, float)))
    if len(xs) < 3 * 8:
        return None
    out = []
    for i in range(n):
        part = xs[i * len(xs) // n:(i + 1) * len(xs) // n]
        out.append({"from": part[0][0], "to": part[-1][0], "n": len(part), "rug_rate": sum(y for _, y in part) / len(part)})
    base = sum(y for _, y in xs) / len(xs)
    # AUC: chance a random rug scores higher on this signal than a random non-rug (0.5 = useless)
    pos = [x for x, y in xs if y]
    neg = [x for x, y in xs if not y]
    if not pos or not neg:
        return {"buckets": out, "base": base, "auc": None, "n": len(xs)}
    rank = {}
    allv = sorted(x for x, _ in xs)
    for i, v in enumerate(allv):
        rank.setdefault(v, []).append(i + 1)
    r = {v: sum(ix) / len(ix) for v, ix in rank.items()}
    auc = (sum(r[x] for x in pos) - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg))
    return {"buckets": out, "base": base, "auc": round(auc, 3), "n": len(xs)}


def validate(conn):
    report = {"ts": time.time()}
    # history: outcome known from the first 6 hours of candles
    h = backfill.connect()
    h.execute(HSCHEMA)
    pts = []
    for r in h.execute("SELECT p.launch, l.rug, l.peak, l.last FROM hprofile p JOIN launches l ON l.mint=p.mint "
                       "WHERE l.status='done'"):
        lp = json.loads(r[0]) if r[0] else None
        if lp and "dev_pct" in lp:
            pts.append((lp, int(r[1] or 0)))
    report["history"] = {"n": len(pts), "outcome": "gave back 90%+ of its peak inside its first 6 hours",
                         "signals": {k: buckets(pts, k) for k in LAUNCH_KEYS}}
    h.close()
    # live: profile taken at screening time, outcome from the tracker (liquidity pulled) or our own trades
    conn.execute(SCHEMA)
    rugged = {r[0] for r in conn.execute("SELECT mint FROM events WHERE stage='tracker' AND kind='rugged'")}
    rugged |= {r[0] for r in conn.execute("SELECT mint FROM trades WHERE status='closed' AND (exit_reason LIKE '%liquidity%' "
                                          "OR pnl_sol / size_sol <= -0.6)")}
    lpts, hpts = [], []
    for r in conn.execute("SELECT mint, launch, holders, ts FROM rug_profile WHERE ts < ?", (time.time() - 3600,)):
        y = int(r[0] in rugged)
        lp, hp = json.loads(r[1] or "null"), json.loads(r[2] or "null")
        if lp and "dev_pct" in lp:
            lpts.append((lp, y))
        if hp:
            hpts.append((hp, y))
    report["live"] = {"n": len(lpts), "n_holders": len(hpts), "outcome": "liquidity pulled (tracker) or a -60% loss on our trade",
                      "signals": {**{k: buckets(lpts, k) for k in LAUNCH_KEYS}, **{k: buckets(hpts, k) for k in HOLDER_KEYS}}}
    conn.execute("INSERT INTO kv(key, value) VALUES ('rug_validation', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (json.dumps(report),))
    conn.commit()
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--validate", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    conn = db.connect()
    if a.validate:
        print(json.dumps(validate(conn), indent=1, default=str))
        return
    stop = {"now": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(now=True))
    chain = Chain()
    last_val = 0
    log.info("rug watch running")
    while not stop["now"]:
        try:
            busy = live_step(conn, chain)
            if not busy:
                busy = hist_step(chain)
            if time.time() - last_val > 1800:
                last_val = time.time()
                validate(conn)
            if not busy:
                time.sleep(15)
        except Exception:
            log.exception("rug watch step failed")
            time.sleep(30)


if __name__ == "__main__":
    main()
