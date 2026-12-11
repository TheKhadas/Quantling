"""Nightly trade journal: what happened today, why trades won or lost, and what to take from it.

Plain rules over the day's trades, not guesses. Each lesson needs a minimum sample and carries its money impact,
so the biggest ones come first:
  where the money went     take profits vs stop losses vs rugs vs time exits
  stops                    how fast they were hit, and how many trades were back in profit 30 min after the stop
  take profits             how much further price ran after we sold
  time exits               whether they earn anything at all
  coin age (memecoins)     returns by how old the pool was at entry
  rugs                     the launch signals of the coins that rugged on us (bot/rugsignals.py)
  blocked buys             which caps / brains saved money today and which cost it
  hours                    best and worst hours
Paper trading research only.

  python -m bot.journal            today so far (memecoins)       BOT_MARKET=crypto ... for crypto
"""
import bisect
import datetime as dt
import json
import statistics
import time

from . import config, db

AFTER_MIN = 30  # how long after an exit we look at the price


def _pct(x):
    return f"{100 * x:+.1f}%"


def _after(conn, mint, t0, minutes=AFTER_MIN):
    """Prices of a coin from t0 to t0 + minutes."""
    return [r[0] for r in conn.execute("SELECT price_usd FROM snapshots WHERE mint=? AND ts>? AND ts<=? AND price_usd>0 ORDER BY ts",
                                       (mint, t0, t0 + minutes * 60))]


def build(conn, t0=None, t1=None):
    t1 = t1 or time.time()
    t0 = t0 or t1 - 86400
    U, dp = config.UNIT, (2 if config.CRYPTO else 3)
    m = lambda x: f"{x:+.{dp}f} {U}"
    amt = lambda x: f"{abs(x):.{dp}f} {U}"
    tr = [dict(r) for r in conn.execute(
        "SELECT * FROM trades WHERE status='closed' AND exit_ts>=? AND exit_ts<? AND size_sol>0", (t0, t1))]
    out = {"from": t0, "to": t1, "unit": U, "trades": len(tr), "pnl": sum(t["pnl_sol"] for t in tr), "lessons": [], "desks": []}
    if not tr:
        out["headline"] = "No closed trades in this period."
        return out
    for t in tr:
        t["ret"] = t["pnl_sol"] / t["size_sol"]
        t["hold"] = (t["exit_ts"] - t["entry_ts"]) / 60
        r = (t["exit_reason"] or "").lower()
        t["kind"] = ("rotated out" if r.startswith("rotated out") else "rug" if r.startswith("liquidity pulled") else "take profit" if "take profit" in r else
                     "stop loss" if r.startswith("stop loss") else "trailing stop" if "trailing" in r else
                     "break-even stop" if "break-even" in r else "time exit" if "time" in r else r or "other")
    wins = sum(t["pnl_sol"] > 0 for t in tr)
    gains = sum(t["pnl_sol"] for t in tr if t["pnl_sol"] > 0)
    out["headline"] = f"{m(out['pnl'])} on {len(tr)} trades, {100 * wins / len(tr):.0f}% won"
    L = out["lessons"]

    def lesson(text, impact, kind):
        L.append({"text": text, "impact": round(impact, 4), "kind": kind})

    # 1. where the money went
    by = {}
    for t in tr:
        b = by.setdefault(t["kind"], [0, 0.0])
        b[0] += 1
        b[1] += t["pnl_sol"]
    out["exits"] = {k: {"n": v[0], "pnl": v[1]} for k, v in by.items()}
    rug = by.get("rug")
    if rug and rug[1] < 0:
        share = -rug[1] / gains if gains > 0 else None
        lesson(f"Rugs cost {m(rug[1])} on {rug[0]} trades" + (f", wiping out {100 * share:.0f}% of the day's gains" if share else "")
               + ". This is what the launch-signal check (bundles, dev share) is for.", rug[1], "rugs")
    # 2. stops: too tight?
    stops = [t for t in tr if t["kind"] == "stop loss"]
    if len(stops) >= 4:
        fast = sum(t["hold"] <= 5 for t in stops)
        back = 0
        for t in stops:
            px = _after(conn, t["mint"], t["exit_ts"])
            if px and max(px) > t["entry_price"] * 1.02:
                back += 1
        loss = sum(t["pnl_sol"] for t in stops)
        txt = f"Stop losses: {len(stops)} trades, {m(loss)}, median hold {statistics.median(t['hold'] for t in stops):.0f} min"
        if fast:
            txt += f", {fast} hit within 5 min of buying"
        if back:
            txt += (f". {back} of them ({100 * back / len(stops):.0f}%) were back above our entry within {AFTER_MIN} min, "
                    + ("so the stop may be too tight for these coins" if back / len(stops) >= 0.4 else "a normal share"))
        lesson(txt + ".", loss, "stops")
    # 3. take profits: did we sell too early?
    tps = [t for t in tr if t["kind"] == "take profit"]
    if len(tps) >= 4:
        more = []
        for t in tps:
            px = _after(conn, t["mint"], t["exit_ts"])
            if px:
                more.append(max(px) / t["exit_price"] - 1)
        if more:
            ran = sum(x >= 0.2 for x in more)
            med = statistics.median(more)
            lesson(f"Take profits: {len(tps)} trades, {m(by['take profit'][1])}. After we sold, the median coin went another "
                   f"{_pct(med)} within {AFTER_MIN} min" + (f", and {ran} ran 20%+ further: a trailing exit could keep more of those"
                                                            if ran >= max(2, len(more) // 3) else ""), by["take profit"][1], "tp")
    # 4. time exits
    te = [t for t in tr if t["kind"] == "time exit"]
    if len(te) >= 5:
        avg = statistics.fmean(t["ret"] for t in te)
        lesson(f"Time exits: {len(te)} trades averaged {_pct(avg)}" +
               (": they tie up money for nothing, a shorter max hold would free it" if abs(avg) < 0.01 else
                ": positions held to the limit lose, cut them sooner" if avg < 0 else ": still worth holding"),
               sum(t["pnl_sol"] for t in te), "time")
    # 5. coin age at entry (memecoins)
    if not config.CRYPTO:
        ages = {}
        for t in tr:
            r = conn.execute("SELECT pair_created_at FROM tokens WHERE mint=?", (t["mint"],)).fetchone()
            if r and r[0]:
                a = (t["entry_ts"] - r[0]) / 60
                k = "under 10 min" if a < 10 else "10-60 min" if a < 60 else "over 1 hour"
                ages.setdefault(k, []).append(t)
        good = {k: v for k, v in ages.items() if len(v) >= 5}
        if len(good) >= 2:
            parts = sorted(good.items(), key=lambda kv: statistics.fmean(t["ret"] for t in kv[1]))
            worst, best = parts[0], parts[-1]
            gap = statistics.fmean(t["ret"] for t in best[1]) - statistics.fmean(t["ret"] for t in worst[1])
            if gap > 0.03:
                lesson(f"Coin age: buys on pools {best[0]} old averaged {_pct(statistics.fmean(t['ret'] for t in best[1]))} "
                       f"({len(best[1])} trades), buys on pools {worst[0]} old averaged {_pct(statistics.fmean(t['ret'] for t in worst[1]))} "
                       f"({len(worst[1])} trades)", sum(t["pnl_sol"] for t in worst[1]), "age")
    # 5b. market mood (memecoins: pump.fun hot vs cold)
    if not config.CRYPTO:
        try:
            from .learning import Mood
            mood = Mood(t0)
            mm = {}
            for t in tr:
                mm.setdefault(mood.at(t["entry_ts"]), []).append(t)
            hot, cold = mm.get("hot", []), mm.get("cold", [])
            if len(hot) >= 8 and len(cold) >= 8:
                ah, ac = statistics.fmean(t["ret"] for t in hot), statistics.fmean(t["ret"] for t in cold)
                worse = hot if ah < ac else cold
                lesson(f"Market mood: buys in hot markets (more graduations than usual) averaged {_pct(ah)} on {len(hot)} trades, "
                       f"in cold markets {_pct(ac)} on {len(cold)}", min(0.0, sum(t["pnl_sol"] for t in worse)), "mood")
        except Exception:
            pass
    # 6. rug signals of the coins that rugged on us
    try:
        prof = {r[0]: json.loads(r[1] or "null") for r in conn.execute("SELECT mint, launch FROM rug_profile")}
    except Exception:
        prof = {}
    got = [(t, prof.get(t["mint"])) for t in tr if prof.get(t["mint"]) and "early_pct" in (prof.get(t["mint"]) or {})]
    rugged = [p for t, p in got if t["kind"] == "rug"]
    clean = [p for t, p in got if t["kind"] != "rug"]
    if len(rugged) >= 3 and len(clean) >= 5:
        e1, e0 = statistics.median(p["early_pct"] for p in rugged), statistics.median(p["early_pct"] for p in clean)
        d1, d0 = statistics.median(p["dev_pct"] for p in rugged), statistics.median(p["dev_pct"] for p in clean)
        lesson(f"Rugged coins had {e1:.0f}% of supply grabbed at launch (dev {d1:.0f}%) vs {e0:.0f}% (dev {d0:.0f}%) on coins that "
               f"didn't rug ({len(rugged)} vs {len(clean)} profiled)", 0, "rugsignal")
    # 7. blocked buys (shadow trades)
    try:
        sh = conn.execute("SELECT blocked_by, COUNT(*) n, AVG(ret) a, SUM(ret * size) p FROM shadow_trades WHERE status='closed' "
                          "AND exit_ts>=? AND exit_ts<? GROUP BY blocked_by", (t0, t1)).fetchall()
    except Exception:
        sh = []
    real_avg = statistics.fmean(t["ret"] for t in tr)
    for b in sh:
        if b["n"] >= 8:
            if b["a"] < real_avg:
                lesson(f"'{b['blocked_by']}' blocked {b['n']} buys that would have averaged {_pct(b['a'])} "
                       f"(vs {_pct(real_avg)} on real trades): it saved {amt(b['p'])}", -b["p"] if b["p"] < 0 else 0, "block")
            else:
                lesson(f"'{b['blocked_by']}' blocked {b['n']} buys that would have averaged {_pct(b['a'])}, better than real trades "
                       f"({_pct(real_avg)}): it cost about {amt(b['p'])} today", -b["p"], "block")
    # 8. hours
    hrs = {}
    for t in tr:
        hrs.setdefault(dt.datetime.fromtimestamp(t["entry_ts"]).hour, []).append(t)
    hh = {h: v for h, v in hrs.items() if len(v) >= 4}
    if len(hh) >= 4:
        hb = max(hh, key=lambda h: sum(t["pnl_sol"] for t in hh[h]))
        hw = min(hh, key=lambda h: sum(t["pnl_sol"] for t in hh[h]))
        pw = sum(t["pnl_sol"] for t in hh[hw])
        if pw < 0 and sum(t["pnl_sol"] for t in hh[hb]) > 0:
            lesson(f"Hours: best was {hb:02d}:00 ({m(sum(t['pnl_sol'] for t in hh[hb]))}, {len(hh[hb])} trades), worst "
                   f"{hw:02d}:00 ({m(pw)}, {len(hh[hw])} trades)", pw, "hours")
    # desks
    dk = {}
    for t in tr:
        dk.setdefault(t["strategy"], []).append(t)
    out["desks"] = sorted(({"name": k, "n": len(v), "pnl": sum(t["pnl_sol"] for t in v),
                            "win": sum(t["pnl_sol"] > 0 for t in v) / len(v)} for k, v in dk.items()), key=lambda d: -d["pnl"])
    # what the system changed about itself
    out["changes"] = [r[0] for r in conn.execute(
        "SELECT message FROM events WHERE ts>=? AND ts<? AND ((stage='optimizer' AND kind IN ('promote','rollback')) OR "
        "(stage='research' AND kind='graduate') OR (stage='strategy' AND kind IN ('bench','unbench')) OR "
        "(stage='research' AND kind='lab' AND (message LIKE '%retired%' OR message LIKE 'New lab desk%'))) ORDER BY ts", (t0, t1))][:12]
    L.sort(key=lambda x: x["impact"])  # biggest losses first: those are the lessons worth acting on
    return out


def text(j, label):
    U = j["unit"]
    lines = [f"{label}: {j['headline']}"]
    for x in j["lessons"][:5]:
        lines.append("• " + x["text"])
    if j.get("desks"):
        dp = 2 if U == "USDT" else 3
        lines.append("Desks: " + ", ".join(f"{d['name']} {d['pnl']:+.{dp}f}" for d in j["desks"][:6]))
    if j.get("changes"):
        lines.append(f"System changed itself {len(j['changes'])}x (see Brain tab)")
    return "\n".join(lines)


if __name__ == "__main__":
    import sys
    c = db.connect()
    j = build(c)
    print(text(j, "Crypto" if config.CRYPTO else "Memecoins"))
    if "--json" in sys.argv:
        print(json.dumps(j, indent=1, default=str))
