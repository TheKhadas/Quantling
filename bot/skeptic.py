"""Skepticism for the news brain (crypto) and the smart-money brain (memecoins): discount hype before it moves money.

Four checks, combined into one confidence number per coin (0 = ignore the story, 1 = take it at face value):
  corroboration  how many independent sources say it (news outlets; for memecoins, distinct wallets / signal kinds).
                 One source counts 40%, two 75%, three or more 100%.
  promotion      headlines that read like paid or shill content ("sponsored", "price prediction", "100x", "presale",
                 "could soar"...) and paid attention (DexScreener boosts and paid profiles) count 10%
  source record  every source's hit rate, learned from outcomes: did the coin move the way its headline (or signal)
                 pointed over the next hour? Shrunk toward a coin flip by SKEPTIC_PRIOR_N items, so an unproven
                 source starts at half weight; a source that is right 75% of the time gets full weight, one that is
                 wrong more often than not drops toward 10%.
  staleness      items older than SKEPTIC_STALE_H don't count as corroboration (their score already fades with age)

Bullish stories get the full discount. Bearish ones get the square root of it, and keep at least half their
weight: being skeptical about a warning is cheaper than being skeptical about a pitch. The skeptical score feeds the brains' block/size decisions and the
EV of every buy (bot/ev.py). Source records are stored in source_skill and shown on the dashboard.
"""
import math
import re
import time

from . import config

PRIOR_N = config._f("SKEPTIC_PRIOR_N", 10.0)
STALE_H = config._f("SKEPTIC_STALE_H", 4.0)
CORROB = {0: 0.0, 1: 0.4, 2: 0.75}  # 3+ sources: 1.0
PROMO_W = 0.1
PROMO = re.compile(
    r"\b(sponsored|press release|partner(ed)? content|paid (post|content|promotion)|advertorial|presale|pre-sale|ico\b|"
    r"airdrop|giveaway|\d{2,5}x\b|to the moon|moonshot|next (big|\d+x)|don'?t miss|last chance|guaranteed|"
    r"price predictions?|could (soar|explode|skyrocket|hit|reach|surge)|set to (soar|explode|surge)|massive (gains|rally)|"
    r"hidden gem|gems?\b|best (crypto|coins?|altcoins?) to buy|top \d+ (coins|altcoins|cryptos?|tokens) to|"
    r"millionaire|get rich|parabolic|insane (gains|pump)|explodes?)\b", re.I)
PAID_KINDS = {"boost": 1.0, "new profile": 1.0, "trending": 0.5}  # memecoin attention signals: paid / hype


def ensure(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS source_skill (source TEXT, kind TEXT, n INTEGER, hits REAL, rate REAL, "
                 "weight REAL, ts REAL, PRIMARY KEY (source, kind))")


def promo(*texts):
    """1.0 when the text reads like promotion or hype, else 0.0."""
    return 1.0 if any(t and PROMO.search(t) for t in texts) else 0.0


def reliability(hits, n, prior_n=PRIOR_N):
    """Hit rate shrunk toward 0.5."""
    return (hits + 0.5 * prior_n) / (n + prior_n)


def weight(rate):
    """0.5 for a coin flip, 1.0 at a 75% hit rate, 1.5 cap; never below 0.1."""
    return max(0.1, min(1.5, 0.5 + 2 * (rate - 0.5)))


def corroboration(n):
    return CORROB.get(n, 1.0)


def confidence(items, now=None):
    """items: [{source, weight, promo, ts}] about one coin -> (confidence, independent sources, promo share)."""
    now = now or time.time()
    if not items:
        return 0.0, 0, 0.0
    fresh = [i for i in items if now - i["ts"] <= STALE_H * 3600]
    best = {}
    for i in fresh:
        if i["promo"] < 1:  # promotion is not corroboration
            best[i["source"]] = max(best.get(i["source"], 0.0), i["weight"])
    n = len(best)
    rel = min(1.0, sum(best.values()) / n) if n else 0.0
    share = sum(i["promo"] for i in items) / len(items)
    return round(corroboration(n) * rel * (1 - 0.5 * share), 3), n, round(share, 2)


def apply(score, conf):
    """Skeptical score: full discount for good news; bad news keeps at least half its weight."""
    return score * (conf if score > 0 else max(0.5, math.sqrt(conf)))


def item_factor(w, pr):
    return w * (PROMO_W if pr >= 1 else 1 - (1 - PROMO_W) * pr)


def save(conn, kind, stats, now=None):
    """stats: {source: (hits, n)} -> source_skill rows; returns {source: weight}."""
    ensure(conn)
    now = now or time.time()
    out = {}
    for src, (hits, n) in stats.items():
        r = reliability(hits, n)
        w = weight(r)
        out[src] = w
        conn.execute("INSERT INTO source_skill(source, kind, n, hits, rate, weight, ts) VALUES (?,?,?,?,?,?,?) "
                     "ON CONFLICT(source, kind) DO UPDATE SET n=excluded.n, hits=excluded.hits, rate=excluded.rate, "
                     "weight=excluded.weight, ts=excluded.ts", (src, kind, n, hits, r, w, now))
    return out


def weights(conn, kind):
    try:
        return {r[0]: r[1] for r in conn.execute("SELECT source, weight FROM source_skill WHERE kind=?", (kind,))}
    except Exception:
        return {}


def learn_news(conn):
    """News outlets: did the coin move (vs BTC, 1 h) the way the headline's sentiment pointed?"""
    stats = {}
    for r in conn.execute("SELECT n.source, n.sentiment, n.title, n.summary, i.x1h FROM news_impact i JOIN news n "
                          "ON n.id=i.news_id WHERE i.x1h IS NOT NULL AND n.sentiment IS NOT NULL AND n.sentiment != 0"):
        h, k = stats.get(r["source"], (0.0, 0))
        stats[r["source"]] = (h + (1.0 if (r["sentiment"] > 0) == (r["x1h"] > 0) else 0.0), k + 1)
    return save(conn, "news", stats)


def learn_signals(conn, kinds):
    """Memecoin signals: per signal kind and per wallet, did the price move the way the signal pointed (1 h)?
    kinds: {kind: (starting guess, severe)} from the smart-money brain."""
    by_kind, by_wallet = {}, {}
    for r in conn.execute("SELECT kind, wallet, r1h FROM signals WHERE r1h IS NOT NULL"):
        guess = kinds.get(r["kind"], (0, False))[0]
        if not guess:
            continue
        hit = 1.0 if (guess > 0) == (r["r1h"] > 0) else 0.0
        h, k = by_kind.get(r["kind"], (0.0, 0))
        by_kind[r["kind"]] = (h + hit, k + 1)
        if r["wallet"]:
            h, k = by_wallet.get(r["wallet"], (0.0, 0))
            by_wallet[r["wallet"]] = (h + hit, k + 1)
    return save(conn, "signal", by_kind), save(conn, "wallet", by_wallet)
