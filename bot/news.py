"""Crypto news and economic calendar (crypto mode). Read-only, free, no keys.

- News: RSS feeds from major crypto outlets, every NEWS_EVERY seconds. Headlines are tagged with the coins
  we trade when they mention them.
- Economic calendar: this week's forex events (CPI, jobs reports, rate decisions...) with impact levels,
  from the Forex Factory weekly export, refreshed hourly.

Run:  BOT_MARKET=crypto python -m bot.news
"""
import html
import json
import logging
import re
import signal
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime

import httpx

from . import config, db, newsbrain

log = logging.getLogger("news")

FEEDS = {
    "CoinDesk": "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "Cointelegraph": "https://cointelegraph.com/rss",
    "Decrypt": "https://decrypt.co/feed",
    "The Block": "https://www.theblock.co/rss.xml",
    "CryptoSlate": "https://cryptoslate.com/feed/",
}
CALENDARS = ["https://nfs.faireconomy.media/ff_calendar_thisweek.json",
             "https://nfs.faireconomy.media/ff_calendar_nextweek.json"]
NEWS_EVERY = config._f("NEWS_EVERY", 300)
CAL_EVERY = config._f("CAL_EVERY", 3600)
NAMES = {  # common names, so "Ethereum" tags ETH as well as "ETH"
    "BTC": ["bitcoin"], "ETH": ["ethereum", "ether"], "SOL": ["solana"], "XRP": ["xrp", "ripple"],
    "BNB": ["bnb", "binance coin"], "DOGE": ["dogecoin"], "ADA": ["cardano"], "TRX": ["tron"],
    "AVAX": ["avalanche"], "LINK": ["chainlink"], "DOT": ["polkadot"], "LTC": ["litecoin"], "SUI": ["sui"],
    "PEPE": ["pepe"], "SHIB": ["shiba inu"], "TON": ["toncoin"], "NEAR": ["near protocol"], "APT": ["aptos"],
    "ARB": ["arbitrum"], "OP": ["optimism"], "UNI": ["uniswap"], "AAVE": ["aave"], "ENA": ["ethena"],
    "WLD": ["worldcoin"], "HBAR": ["hedera"], "BCH": ["bitcoin cash"], "FET": ["fetch.ai"], "TAO": ["bittensor"],
}
TAG_RE = re.compile(r"<[^>]+>")


def clean(s, n=None):
    s = html.unescape(TAG_RE.sub(" ", s or "")).strip()
    s = re.sub(r"\s+", " ", s)
    return s[:n].rsplit(" ", 1)[0] + "…" if n and len(s) > n else s


def coin_patterns(conn):
    """{base symbol: regex} for the coins we trade."""
    out = {}
    for (sym,) in conn.execute("SELECT symbol FROM tokens WHERE status IN ('passed','traded')"):
        base = (sym or "").upper().removesuffix("USDT")
        if not base:
            continue
        words = [re.escape(base)] if len(base) >= 3 or base in ("OP",) else []
        words += [re.escape(n) for n in NAMES.get(base, [])]
        if words:
            out[base] = re.compile(r"(?<![A-Za-z0-9$])\$?(" + "|".join(words) + r")(?![A-Za-z0-9])",
                                   0 if not NAMES.get(base) else re.I)
    return out


def tag(text, pats):
    # tickers must match in capitals (avoid "near", "op"); names match in any case
    hits = []
    for base, rx in pats.items():
        for m in rx.finditer(text):
            w = m.group(1)
            if w.lower() in NAMES.get(base, []) or w == base:
                hits.append(base)
                break
    return hits


def fetch_news(conn, client):
    pats = coin_patterns(conn)
    new = 0
    for source, url in FEEDS.items():
        try:
            r = client.get(url, timeout=20)
            r.raise_for_status()
            root = ET.fromstring(r.content)
        except Exception as e:
            log.warning("%s feed failed: %s", source, e)
            continue
        for it in root.iter("item"):
            link = (it.findtext("link") or "").strip()
            title = clean(it.findtext("title"))
            if not link or not title:
                continue
            try:
                ts = parsedate_to_datetime(it.findtext("pubDate")).timestamp()
            except Exception:
                ts = time.time()
            summary = clean(it.findtext("description"), 260)
            coins = tag(title + " " + summary, pats)
            cur = conn.execute("INSERT OR IGNORE INTO news(url, ts, source, title, summary, coins) VALUES (?,?,?,?,?,?)",
                               (link, ts, source, title, summary, json.dumps(coins)))
            if cur.rowcount:
                new += 1
                if coins and time.time() - ts < 3600:
                    db.log_event(conn, "news", "headline", f"{source}: {title} [{', '.join(coins)}]")
    conn.execute("DELETE FROM news WHERE ts < ?", (time.time() - 4 * 86400,))
    conn.commit()
    return new


def fetch_calendar(conn, client):
    n = 0
    for url in CALENDARS:
        try:
            r = client.get(url, timeout=20)
            if r.status_code == 404:  # next week's file only appears later in the week
                continue
            r.raise_for_status()
            events = r.json()
        except Exception as e:
            log.warning("calendar fetch failed: %s", e)
            continue
        for e in events:
            try:
                ts = datetime.fromisoformat(e["date"]).timestamp()
            except Exception:
                continue
            key = f"{e.get('country')}|{e.get('title')}|{e.get('date')}"
            conn.execute(
                "INSERT INTO calendar(key, ts, country, title, impact, forecast, previous) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET impact=excluded.impact, forecast=excluded.forecast, "
                "previous=excluded.previous",
                (key, ts, e.get("country"), e.get("title"), e.get("impact"), e.get("forecast"), e.get("previous")))
            n += 1
    conn.execute("DELETE FROM calendar WHERE ts < ?", (time.time() - 14 * 86400,))
    conn.commit()
    return n


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    conn = db.connect()
    stopped = []
    signal.signal(signal.SIGTERM, lambda *_: stopped.append(1))
    signal.signal(signal.SIGINT, lambda *_: stopped.append(1))
    log.info("News + calendar running on %s. Ctrl+C to stop.", db.DB_PATH)
    next_news = next_cal = 0.0
    with httpx.Client(headers={"User-Agent": config.USER_AGENT}, follow_redirects=True) as client:
        while not stopped:
            now = time.time()
            try:
                if now >= next_cal:
                    n = fetch_calendar(conn, client)
                    log.info("calendar: %d events", n)
                    next_cal = now + CAL_EVERY
                if now >= next_news:
                    db.beat(conn, "news", "running", "fetching headlines")
                    conn.commit()
                    n = fetch_news(conn, client)
                    newsbrain.run(conn)  # read new headlines, measure reactions, update what it has learned
                    log.info("news: %d new headlines", n)
                    next_news = now + NEWS_EVERY
                    db.beat(conn, "news", "ok", f"{n} new headlines, next check in {NEWS_EVERY // 60:.0f} min")
                    conn.commit()
            except Exception:
                log.exception("news round failed")
                db.beat(conn, "news", "error", "fetch failed, will retry")
                conn.commit()
                next_news = now + 60
            if int(time.time()) % 60 == 0:
                db.beat(conn, "news", "ok", "watching headlines and the economic calendar")
                conn.commit()
            time.sleep(1)


if __name__ == "__main__":
    main()
