"""News brain (crypto): reads headlines, learns which kinds of news actually move prices, and tells the trader how
to act on them.

Read:   each headline gets a sentiment (-1 bearish .. +1 bullish) and an event type (hack, ETF flows, regulation...)
        from a crypto-specific word list. Denials ("denies hack") are flipped to neutral.
Learn:  for every headline that names a coin we trade, it records how that coin moved 15 min, 1 h and 4 h later,
        relative to BTC (so a market-wide move doesn't count as the news). Per event type it keeps the average move,
        blended with a starting guess that fades as real evidence builds up (8 headlines = half and half).
        For the economic calendar it measures how much BTC moves around high-impact USD events vs normal.
Act:    the trader asks state() every cycle:
        - coins with a recent hack or delisting, or whose news is expected to push them down, are not bought
        - coins with news expected to push them up get bigger positions (up to 1.5x), bad news shrinks them
        - a position is closed if its coin gets a hack or delisting headline after the buy
        - new entries pause from 30 min before to 30 min after high-impact USD events, unless the learning shows
          they don't move BTC more than usual
Score:  every action is checked an hour later (loss avoided vs gain missed) and shown on the News tab.
Doubt:  scores are skeptical (bot/skeptic.py): a story needs several independent outlets to count in full,
        promotional headlines count 10%, each outlet is weighted by its learned hit rate, and stale items stop
        corroborating. The per-coin confidence is in state()["coins"][coin]["confidence"].
"""
import json
import math
import re
import statistics
import time

from . import config, db, skeptic

PRIOR_N = 8                 # headlines' worth of weight given to the starting guess
PRIOR_MOVE = 0.004          # starting guess: a fully bullish headline = +0.4% vs BTC over the next hour
BLOCK_AT = -0.002           # don't buy a coin whose recent news is expected to cost more than 0.2%
DECAY_H = 2.0               # a headline's effect halves roughly every 1.4 h
MACRO_BEFORE, MACRO_AFTER = 30 * 60, 30 * 60
SEVERE_EXIT_MIN = 60        # only act on a hack/delisting headline this fresh

EVENTS = [  # (event type, sentiment, severe, pattern)
    ("hack", -1.0, True, r"\b(hack(s|ed|er|ers)?|exploit(s|ed)?|drain(s|ed)?|stolen|breach(ed)?|attacker)\b"),
    ("delisting", -1.0, True, r"\bdelist(s|ed|ing)?\b"),
    ("outage", -0.6, False, r"\b(outage|halt(s|ed)? (trading|withdrawals)|suspend(s|ed)? (withdrawals|deposits)|downtime)\b"),
    ("regulatory action", -0.7, False, r"\b(sues|sued|lawsuit|charges|charged|indict(ed|ment)|probe|crackdown|bans?|banned|fined|sanction(s|ed)?)\b"),
    ("regulatory win", 0.6, False, r"\b(approv(es|ed|al)|green[- ]light(s|ed)?|dismiss(es|ed)|wins? (case|lawsuit)|regulatory clarity|clears (the )?(regulatory )?(path|way))\b"),
    ("rate cut", 0.4, False, r"\brate cuts?\b"),
    ("rate hike", -0.4, False, r"\brate hikes?\b"),
    ("fund outflows", -0.5, False, r"\b(outflows?|redemptions)\b"),
    ("fund inflows", 0.5, False, r"\binflows?\b"),
    ("big seller", -0.5, False, r"\b(sells|sold|dumps|dumped|offload(s|ed)?|empties|exits (its )?(entire )?\w+ (position|holdings)|liquidat(ed|ions?))\b"),
    ("big buyer", 0.5, False, r"\b(buys|bought|accumulat(es|ed|ing)|adds? \S+ (\S+ )?to (its )?treasury|acquires)\b"),
    ("listing", 0.5, False, r"\b(lists|to list|listing|launches on|now available on)\b"),
    ("token unlock", -0.4, False, r"\bunlock(s|ed)?\b"),
    ("partnership", 0.4, False, r"\b(partners? with|partnership|integrat(es|ion)|adopts?|adoption)\b"),
    ("upgrade", 0.3, False, r"\b(upgrade|mainnet|hard fork)\b"),
    ("price drop", -0.4, False, r"\b(plunges?|plunged|tumbles?|tumbled|slumps?|slumped|crash(es|ed)?|sinks?|drops?|falls?|slides?|sell-?off)\b"),
    ("price rally", 0.4, False, r"\b(surges?|surged|soars?|soared|rall(y|ies|ied)|jumps?|jumped|record high|all-time high|rebounds?|climbs?)\b"),
    ("macro", 0.0, False, r"\b(fed|fomc|cpi|inflation|treasury yields?|jobs report|payrolls)\b"),
]
RX = [(name, w, sev, re.compile(p, re.I)) for name, w, sev, p in EVENTS]
DENIAL = re.compile(r"\b(denies|denied|deny|no evidence|false|fake|rumou?rs?|not)\b", re.I)


# ---------------- read ----------------
def read(title, summary=""):
    hits = []
    for part, weight in ((title or "", 1.0), (summary or "", 0.5)):
        for name, w, sev, rx in RX:
            m = rx.search(part)
            if not m:
                continue
            denied = bool(DENIAL.search(part[max(0, m.start() - 30):m.start()]))
            hits.append((name, 0.0 if denied else w * weight, sev and not denied and weight == 1.0))
    if not hits:
        return {"sentiment": 0.0, "event": "other", "severe": False}
    s = max(-1.0, min(1.0, sum(h[1] for h in hits)))
    main = max(hits, key=lambda h: (abs(h[1]), h[0] != "macro"))
    return {"sentiment": round(s, 2), "event": main[0], "severe": any(h[2] for h in hits)}


def score_new(conn):
    rows = conn.execute("SELECT id, title, summary FROM news WHERE event IS NULL").fetchall()
    for r in rows:
        x = read(r["title"], r["summary"])
        conn.execute("UPDATE news SET sentiment=?, event=?, severe=? WHERE id=?",
                     (x["sentiment"], x["event"], int(x["severe"]), r["id"]))
    return len(rows)


# ---------------- learn ----------------
def _price_at(conn, mint, t0, window=600):
    r = conn.execute("SELECT price_usd FROM snapshots WHERE mint=? AND ts>=? AND ts<? AND price_usd>0 ORDER BY ts LIMIT 1",
                     (mint, t0, t0 + window)).fetchone()
    return r[0] if r else None


HORIZONS = (("15", 900), ("1h", 3600), ("4h", 14400))


def measure(conn):
    """Record how each coin named in a headline moved afterwards, relative to BTC."""
    now = time.time()
    for n in conn.execute("SELECT id, ts, coins FROM news WHERE ts > ? AND coins != '[]'", (now - 4 * 86400,)).fetchall():
        for coin in json.loads(n["coins"]):
            if not conn.execute("SELECT 1 FROM news_impact WHERE news_id=? AND coin=?", (n["id"], coin)).fetchone():
                p0, b0 = _price_at(conn, coin + "USDT", n["ts"]), _price_at(conn, "BTCUSDT", n["ts"])
                if p0 is None or b0 is None:
                    continue
                conn.execute("INSERT INTO news_impact(news_id, coin, ts, p0, b0) VALUES (?,?,?,?,?)",
                             (n["id"], coin, n["ts"], p0, b0))
    for r in conn.execute("SELECT * FROM news_impact WHERE x4h IS NULL AND ts > ?", (now - 2 * 86400,)).fetchall():
        upd = {}
        for k, h in HORIZONS:
            if r["x" + k] is None and now >= r["ts"] + h:
                p, b = _price_at(conn, r["coin"] + "USDT", r["ts"] + h), _price_at(conn, "BTCUSDT", r["ts"] + h)
                if p is not None and b is not None:
                    raw = p / r["p0"] - 1
                    upd["r" + k] = raw
                    upd["x" + k] = raw if r["coin"] == "BTC" else raw - (b / r["b0"] - 1)
        if upd:
            conn.execute(f"UPDATE news_impact SET {', '.join(k + '=?' for k in upd)} WHERE news_id=? AND coin=?",
                         (*upd.values(), r["news_id"], r["coin"]))


def learn(conn):
    """Per event type: average move after the news (vs BTC), blended with the starting guess."""
    rows = conn.execute("SELECT n.event, n.sentiment, i.x15, i.x1h, i.x4h FROM news_impact i JOIN news n ON n.id=i.news_id "
                        "WHERE i.x1h IS NOT NULL").fetchall()
    by = {}
    for r in rows:
        by.setdefault(r["event"] or "other", []).append(r)
    conn.execute("DELETE FROM news_learning")
    base = {name: w for name, w, _, _ in EVENTS}
    base["other"] = 0.0
    for ev in set(by) | set(base):
        sub = by.get(ev, [])
        n = len(sub)
        prior = base.get(ev, 0.0) * PRIOR_MOVE
        m = lambda k: statistics.fmean(x[k] for x in sub if x[k] is not None) if any(x[k] is not None for x in sub) else None
        s1h = sum(x["x1h"] for x in sub)
        post = (s1h + PRIOR_N * prior) / (n + PRIOR_N)
        conn.execute("INSERT INTO news_learning(event, n, mean15, mean1h, mean4h, prior, expect, ts) VALUES (?,?,?,?,?,?,?,?)",
                     (ev, n, m("x15"), m("x1h"), m("x4h"), prior, post, time.time()))
    # does the sentiment score itself predict the move? (correlation, once there is enough data)
    pts = [(r["sentiment"], r["x1h"]) for r in rows if r["sentiment"] is not None]
    corr = None
    if len(pts) >= 20 and len({p[0] for p in pts}) > 1:
        corr = statistics.correlation([p[0] for p in pts], [p[1] for p in pts])
    macro = learn_macro(conn)
    conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES ('news_brain', ?)",
                 (json.dumps({"headlines_measured": len(rows), "sentiment_corr": corr, "macro": macro}),))


def learn_macro(conn):
    """How much does BTC move in the hour around high-impact USD events, compared with a normal hour?"""
    now = time.time()
    px = conn.execute("SELECT ts, price_usd FROM snapshots WHERE mint='BTCUSDT' AND price_usd>0 ORDER BY ts").fetchall()
    if len(px) < 300:
        return {"events": 0, "ratio": None}
    ts = [r[0] for r in px]
    import bisect

    def move(t0, t1):
        i, j = bisect.bisect_left(ts, t0), bisect.bisect_left(ts, t1)
        if i >= len(ts) or j >= len(ts) or ts[i] - t0 > 300 or ts[j] - t1 > 300:
            return None
        return abs(px[j][1] / px[i][1] - 1)

    normal = [m for k in range(0, len(ts), 30) if (m := move(ts[k], ts[k] + 3600)) is not None]
    evs = conn.execute("SELECT ts, title FROM calendar WHERE impact='High' AND country='USD' AND ts < ?",
                       (now - MACRO_AFTER,)).fetchall()
    moves = [m for e in evs if (m := move(e["ts"] - MACRO_BEFORE, e["ts"] + MACRO_AFTER)) is not None]
    base = statistics.median(normal) if normal else None
    ratio = (statistics.fmean(moves) / base) if moves and base else None
    return {"events": len(moves), "ratio": ratio, "normal_move": base}


# ---------------- act ----------------
def state(conn, now=None):
    """What the trader should do right now: macro pause, and per-coin block / size multiplier / severe news."""
    now = now or time.time()
    expect = {r["event"]: (r["expect"], r["n"]) for r in conn.execute("SELECT event, expect, n FROM news_learning")}
    kv = conn.execute("SELECT value FROM kv WHERE key='news_brain'").fetchone()
    brain = json.loads(kv[0]) if kv else {}
    coins = {}
    src_w = skeptic.weights(conn, "news")  # each outlet's learned hit rate (unproven = half weight)
    items = {}
    for n in conn.execute("SELECT id, ts, source, title, summary, coins, sentiment, event, severe FROM news WHERE ts > ? "
                          "AND coins != '[]' AND event IS NOT NULL ORDER BY ts", (now - 6 * 3600,)).fetchall():
        age_h = max(0.0, (now - n["ts"]) / 3600)
        e = expect.get(n["event"], ((n["sentiment"] or 0) * PRIOR_MOVE, 0))[0]
        w = src_w.get(n["source"], 0.5)
        pr = skeptic.promo(n["title"], n["summary"])
        for c in json.loads(n["coins"]):
            st = coins.setdefault(c, {"score": 0.0, "raw": 0.0, "headlines": 0, "severe": None, "top": None})
            st["raw"] += e * math.exp(-age_h / DECAY_H)
            st["score"] += e * math.exp(-age_h / DECAY_H) * skeptic.item_factor(1.0, pr)  # outlet record enters via confidence
            st["headlines"] += 1
            if e:  # only headlines that point somewhere can corroborate
                items.setdefault(c, []).append({"source": n["source"], "weight": w, "promo": pr, "ts": n["ts"]})
            if n["severe"] and now - n["ts"] < SEVERE_EXIT_MIN * 60 and (n["sentiment"] or 0) < 0:
                st["severe"] = {"ts": n["ts"], "title": n["title"], "id": n["id"]}
            if st["top"] is None or abs(e) >= abs(st["top"]["expect"]):
                st["top"] = {"title": n["title"], "event": n["event"], "expect": e, "id": n["id"]}
    for c, st in coins.items():
        st["confidence"], st["sources"], st["promo"] = skeptic.confidence(items.get(c, []), now)
        st["score"] = skeptic.apply(st["score"], st["confidence"])  # hype from one outlet counts for little
        recent_severe = st["severe"] is not None
        st["block"] = recent_severe or st["score"] <= BLOCK_AT
        st["mult"] = round(max(0.5, min(1.5, 1 + 0.5 * st["score"] / PRIOR_MOVE)), 2)
        st["why"] = ("hack/delisting headline" if recent_severe else
                     f"news expected to move it {100 * st['score']:+.2f}%{'' if c == 'BTC' else ' vs BTC'} "
                     f"(confidence {100 * st['confidence']:.0f}%, {st['sources']} source{'' if st['sources'] == 1 else 's'})")
    # macro pause
    pause = None
    macro = brain.get("macro") or {}
    learned_quiet = macro.get("events", 0) >= 3 and (macro.get("ratio") or 0) < 1.2
    ev = conn.execute("SELECT ts, title FROM calendar WHERE impact='High' AND country='USD' AND ts BETWEEN ? AND ? "
                      "ORDER BY ts LIMIT 1", (now - MACRO_AFTER, now + MACRO_BEFORE)).fetchone()
    if ev and not learned_quiet:
        pause = {"title": ev["title"], "ts": ev["ts"],
                 "until": ev["ts"] + MACRO_AFTER, "why": f"USD {ev['title']} {'in' if ev['ts'] > now else 'was'} "
                                                        f"{abs(ev['ts'] - now) / 60:.0f} min {'' if ev['ts'] > now else 'ago'}".strip()}
    return {"coins": coins, "pause": pause, "brain": brain, "learned_quiet": learned_quiet}


def record(conn, kind, coin, mint, price, detail, news_id=None):
    conn.execute("INSERT INTO news_actions(ts, kind, coin, mint, price, detail, news_id) VALUES (?,?,?,?,?,?,?)",
                 (time.time(), kind, coin, mint, price, detail, news_id))


def score_actions(conn):
    """An hour after each action: did it help? (blocked/paused buys that then fell = loss avoided)."""
    now = time.time()
    for a in conn.execute("SELECT * FROM news_actions WHERE outcome IS NULL AND ts < ?", (now - 3600,)).fetchall():
        p = _price_at(conn, a["mint"], a["ts"] + 3600)
        if p is None or not a["price"]:
            if now - a["ts"] > 3 * 3600:
                conn.execute("UPDATE news_actions SET outcome='no data' WHERE id=?", (a["id"],))
            continue
        r = p / a["price"] - 1
        if a["kind"] in ("blocked", "paused"):
            out = "loss avoided" if r < 0 else "gain missed"
        elif a["kind"] == "news exit":
            out = "loss avoided" if r < 0 else "sold too early"
        elif a["kind"] == "sized up":
            out = "helped" if r > 0 else "hurt"
        elif a["kind"] == "sized down":
            out = "helped" if r < 0 else "hurt"
        else:
            out = "up" if r > 0 else "down"
        conn.execute("UPDATE news_actions SET r1h=?, outcome=? WHERE id=?", (r, out, a["id"]))


def run(conn):
    """Called by the news worker after each fetch."""
    score_new(conn)
    measure(conn)
    learn(conn)
    skeptic.learn_news(conn)  # each outlet's hit rate, for the skeptical score
    score_actions(conn)
    conn.commit()
