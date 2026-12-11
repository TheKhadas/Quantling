"""Local dashboard. Run:  python -m dashboard.app   then open http://127.0.0.1:8050"""
import json
import time
from pathlib import Path

from fastapi.responses import JSONResponse
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

import os

from bot import config, db, leaderboard, metabrain, newsbrain, risk, smartmoney, timemachine

STATIC = Path(__file__).resolve().parent / "static"
STAGES = ["sources", "collector", "filter", "rescreen", "strategy", "wallet", "optimizer", "research"]

TITLE = "Quantling Crypto" if config.CRYPTO else "Quantling Memecoins"
PORT = int(os.environ.get("BOT_PORT", 8051 if config.CRYPTO else 8050))
OTHER = ({"label": "Memecoins", "url": "http://127.0.0.1:8050/"} if config.CRYPTO
         else {"label": "Crypto", "url": "http://127.0.0.1:8051/"})
app = FastAPI(title=TITLE + " Dashboard")
app.mount("/static", StaticFiles(directory=STATIC), name="static")
db.connect().close()  # create / migrate the schema once


class _ThreadConn:
    """One sqlite connection per request thread. A single connection shared by FastAPI's worker threads
    interleaves cursors (aggregates came back None / empty rows: the /api/summary TypeError and the equity
    IndexError) and, with a Python trace callback on it, could deadlock the whole dashboard."""

    def __init__(self):
        import threading
        self._local = threading.local()

    def _c(self):
        c = getattr(self._local, "c", None)
        if c is None:
            import sqlite3
            c = sqlite3.connect(db.DB_PATH, timeout=30, check_same_thread=False)
            c.row_factory = sqlite3.Row
            self._local.c = c
        return c

    def __getattr__(self, name):
        return getattr(self._c(), name)


conn = _ThreadConn()


_sol = {"ts": 0, "v": None}


def sol_usd():
    """SOL price in USD (memecoin mode): from the crypto collector's 1-minute Binance data, else Binance directly."""
    if config.CRYPTO:
        return None
    if config.refresh_unit_usd(60) and config.UNIT_USD != 150.0:
        return config.UNIT_USD
    if time.time() - _sol["ts"] < 60:
        return _sol["v"]
    v = None
    try:
        import sqlite3
        c = sqlite3.connect(f"file:{db.DB_PATH.parent / 'crypto.db'}?mode=ro", uri=True, timeout=5)
        r = c.execute("SELECT price, last_update FROM tokens WHERE mint='SOLUSDT'").fetchone()
        c.close()
        if r and r[0] and time.time() - (r[1] or 0) < 900:
            v = float(r[0])
    except Exception:
        pass
    if v is None:
        try:
            import httpx
            r = httpx.get("https://api.binance.com/api/v3/ticker/price", params={"symbol": "SOLUSDT"}, timeout=5,
                          headers={"user-agent": "quantling/0.1"})
            v = float(r.json()["price"])
        except Exception:
            v = _sol["v"]
    _sol.update(ts=time.time(), v=v)
    return v


def rows(sql, args=()):
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


@app.get("/")
def index():
    """index.html with app.js/style.css versioned by their file time, so a browser never keeps a stale copy."""
    from fastapi.responses import HTMLResponse
    html = (STATIC / "index.html").read_text()
    for f in ("app.js", "style.css", "theme-future.css"):
        html = html.replace(f'/static/{f}"', f'/static/{f}?v={int((STATIC / f).stat().st_mtime)}"')
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


# Over Tailscale (phone): `tailscale serve` publishes memecoins at https://<mac>.ts.net/ and crypto at
# https://<mac>.ts.net:8443/, so the mode switch must point at the same host, not at 127.0.0.1.
TS_PORT = {"memecoin": 443, "crypto": 8443}


@app.get("/api/meta")
def meta(request: Request):
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    name = host.split(":")[0]
    other = dict(OTHER)
    if name not in ("127.0.0.1", "localhost", ""):
        port = TS_PORT["memecoin" if config.CRYPTO else "crypto"]
        other["url"] = f"https://{name}/" if port == 443 else f"https://{name}:{port}/"
    return {"market": config.MARKET, "unit": config.UNIT, "title": TITLE, "other": other}


@app.get("/api/summary")
def summary():
    strategies = []
    latest = rows(
        "SELECT e.strategy, e.equity_sol FROM equity e "
        "JOIN (SELECT strategy, MAX(ts) m FROM equity GROUP BY strategy) x ON e.strategy=x.strategy AND e.ts=x.m"
    )
    for r in latest:
        s = r["strategy"]
        st = conn.execute(
            "SELECT COUNT(*) n, SUM(pnl_sol>0) wins, COALESCE(SUM(pnl_sol),0) pnl FROM trades "
            "WHERE strategy=? AND status='closed'", (s,)
        ).fetchone()
        open_n = conn.execute("SELECT COUNT(*) FROM trades WHERE strategy=? AND status='open'", (s,)).fetchone()[0]
        first = conn.execute("SELECT equity_sol FROM equity WHERE strategy=? ORDER BY ts LIMIT 1", (s,)).fetchone()
        strategies.append({
            "strategy": s,
            "equity": r["equity_sol"],
            "start": first[0] if first else r["equity_sol"],
            "closed": st["n"],
            "win_rate": (st["wins"] or 0) / st["n"] if st["n"] else None,
            "pnl": st["pnl"],
            "open": open_n,
        })
    tok = conn.execute(
        "SELECT COUNT(*) n, SUM(status IN ('rejected','dead')) rej, SUM(status IN ('passed','traded')) ok FROM tokens"
    ).fetchone()
    # trading metrics over all closed trades
    closed = [r[0] for r in conn.execute("SELECT pnl_sol FROM trades WHERE status='closed' ORDER BY exit_ts")]
    wins = [p for p in closed if p > 0]
    losses = [p for p in closed if p <= 0]
    eq = peak = dd = 0.0
    for p in closed:
        eq += p; peak = max(peak, eq); dd = max(dd, peak - eq)
    open_rows = conn.execute("SELECT COUNT(*) n, COALESCE(SUM(size_sol),0) s FROM trades WHERE status='open'").fetchone()
    metrics = {
        "closed": len(closed),
        "win_rate": len(wins) / len(closed) if closed else None,
        "profit_factor": sum(wins) / -sum(losses) if sum(losses) < 0 else None,
        "avg_trade": sum(closed) / len(closed) if closed else None,
        "avg_win": sum(wins) / len(wins) if wins else None,
        "avg_loss": sum(losses) / len(losses) if losses else None,
        "max_drawdown": dd,
        "exposure": open_rows["s"],
    }
    market = rows("SELECT symbol, price, change_24h FROM tokens WHERE mint IN ('BTCUSDT','ETHUSDT')") if config.CRYPTO else []
    realized = conn.execute("SELECT COALESCE(SUM(pnl_sol), 0) FROM trades WHERE status='closed'").fetchone()[0]
    unrealized = sum(r["size_sol"] * ((r["last_price"] or r["entry_price"]) / r["entry_price"] - 1) * (-1 if r["side"] == "short" else 1)
                     for r in conn.execute("SELECT size_sol, entry_price, last_price, side FROM trades WHERE status='open'").fetchall())
    return {
        "realized": realized, "unrealized": unrealized, "sol_usd": sol_usd(),
        "metrics": metrics,
        "market": market,
        "strategies": strategies,
        "total_equity": sum(s["equity"] for s in strategies),
        "total_start": sum(s["start"] for s in strategies),
        "tokens_seen": tok["n"],
        "tokens_rejected": tok["rej"] or 0,
        "tokens_passed": tok["ok"] or 0,
        "open_positions": sum(s["open"] for s in strategies),
        "server_time": time.time(),
    }


@app.get("/api/equity")
def equity(minutes: int = 120):
    """P/L per desk over the window, rebuilt from the trades themselves (so voided trades and fixes are reflected):
    a step at every closed trade, then a last point 'now' that adds the open positions marked to market."""
    now = time.time()
    since = now - minutes * 60
    closed = rows("SELECT strategy, exit_ts, pnl_sol FROM trades WHERE status='closed' ORDER BY exit_ts")
    opens = rows("SELECT strategy, size_sol, entry_price, last_price, side FROM trades WHERE status='open'")
    unreal = {}
    for t in opens:
        unreal[t["strategy"]] = unreal.get(t["strategy"], 0.0) + \
            t["size_sol"] * ((t["last_price"] or t["entry_price"]) / t["entry_price"] - 1) * (-1 if t["side"] == "short" else 1)
    desks = {}
    for t in closed:
        d = desks.setdefault(t["strategy"], {"base": 0.0, "pts": [], "n": 0})
        if t["exit_ts"] < since:
            d["base"] += t["pnl_sol"]
        else:
            d["n"] += 1
            prev = d["pts"][-1][1] if d["pts"] else d["base"]
            d["pts"].append([t["exit_ts"], prev + t["pnl_sol"]])
    for k in unreal:
        desks.setdefault(k, {"base": 0.0, "pts": [], "n": 0})
    series = {}
    for k, d in desks.items():
        if not d["n"] and k not in unreal:
            continue  # nothing happened on this desk in the window
        last = d["pts"][-1][1] if d["pts"] else d["base"]
        series[k] = {"pts": [[since, d["base"]]] + d["pts"] + [[now, last + unreal.get(k, 0.0)]],
                     "realized": last, "open": unreal.get(k, 0.0), "trades": d["n"]}
    # all desks together
    ev = sorted([(p[0], k, p[1]) for k, s in series.items() for p in s["pts"][1:-1]])
    cur = {k: s["pts"][0][1] for k, s in series.items()}
    total = [[since, sum(cur.values())]]
    for ts, k, v in ev:
        cur[k] = v
        total.append([ts, sum(cur.values())])
    total.append([now, sum(s["pts"][-1][1] for s in series.values())])
    # start the x axis where the action starts (no long flat line before the first trade of the window)
    first = conn.execute("SELECT MIN(entry_ts) FROM trades WHERE status IN ('open','closed') AND "
                         "(status='open' OR exit_ts >= ?)", (since,)).fetchone()[0]
    start = max(since, (first or since) - max(300, 0.04 * (now - (first or since))))
    for s_ in series.values():
        s_["pts"][0][0] = start
    total[0][0] = start
    return {"since": start, "now": now, "series": series, "total": total, "unit": config.UNIT}


@app.get("/api/trades")
def trades(limit: int = 100, status: str = "all", desks: str = "all"):
    """Paper trades of every desk: main / lab / copy (trades) and, for memecoins, the newbie nb-* and candidate pc-*
    desks (pipeline_trades). Closed rows carry honest_sol: P/L minus the measured real-fill cost (as /api/honest)."""
    where = "" if status == "all" else "WHERE status=?"
    args = () if status == "all" else (status,)
    out = []
    if desks in ("all", "main"):
        out = rows(f"SELECT * FROM trades {where} ORDER BY COALESCE(exit_ts, entry_ts) DESC LIMIT ?", args + (limit,))
    if not config.CRYPTO and desks in ("all", "newbie"):
        try:
            pipe = rows(f"SELECT id, desk AS strategy, mint, symbol, status, entry_ts, entry_price, exit_ts, exit_price, "
                        f"last_price, size_sol, pnl_sol, exit_reason FROM pipeline_trades {where} "
                        f"ORDER BY COALESCE(exit_ts, entry_ts) DESC LIMIT ?", args + (limit,))
        except Exception:
            pipe = []
        out = sorted(out + pipe, key=lambda r: -(r.get("exit_ts") or r.get("entry_ts") or 0))[:limit]
    if not config.CRYPTO:
        now = time.time()
        try:
            if now - _HCOST["ts"] > 30 or _HCOST["v"] is None:
                from bot import honest
                _HCOST["v"], _HCOST["ts"] = honest.measured_cost(), now
            rate = _HCOST["v"]["rate"]
        except Exception:
            rate = None
        for r in out:
            r["honest_sol"] = (r["pnl_sol"] - rate * (r["size_sol"] or 0)) if rate is not None and r.get("pnl_sol") is not None \
                and r.get("status") == "closed" else None
    return out


@app.get("/api/params")
def params(limit: int = 200):
    data = rows("SELECT * FROM params_history ORDER BY ts DESC LIMIT ?", (limit,))
    for r in data:
        r["params"] = json.loads(r["params"])
        r["detail"] = json.loads(r["detail"]) if r.get("detail") else None
    return data


@app.get("/api/learning")
def learning_view():
    """Capital weights, market regime, and the ledger of settings that went live with how they did."""
    from bot import learning
    from bot.backtest import current_versions
    regimes = [None, "trend", "range"] if config.CRYPTO else [None, "hot", "cold"]
    live_ids = {vid for rg in regimes for vid, _ in current_versions(conn, rg).values()}
    ledger = rows("SELECT id, ts, strategy, regime, kind, params, detail, test_score FROM params_history "
                  "WHERE promoted=1 ORDER BY ts DESC LIMIT 60")
    rolled = set()
    for r in ledger:
        r["params"] = json.loads(r["params"])
        r["detail"] = json.loads(r["detail"]) if r["detail"] else None
        if r["kind"] == "rollback" and r["detail"]:
            rolled.add(r["detail"].get("rolled_back"))
    for r in ledger:
        r["live"] = learning.live_stats(conn, r["id"])
        r["status"] = "live" if r["id"] in live_ids else "rolled back" if r["id"] in rolled else "replaced"
    return {"weights": learning.desk_weights(conn), "regime": learning.regime_detail(conn), "ledger": ledger,
            "config": {"segments": config.OPT_SEGMENTS, "holdout": config.OPT_HOLDOUT,
                       "rollback_min": config.ROLLBACK_MIN_TRADES, "memory": config.OPT_MEMORY}}


@app.get("/api/research")
def research_view():
    """Research brain: what it noticed in past trades, the ideas it is testing, and the lab desks trading live."""
    from bot.research import describe, lab_live_stats, side_in
    order = "CASE status WHEN 'graduated' THEN -1 WHEN 'live' THEN 0 WHEN 'ready' THEN 1 WHEN 'forward' THEN 2 ELSE 3 END"
    ideas = rows(f"SELECT * FROM hypotheses WHERE status != 'rejected' ORDER BY {order}, ts DESC LIMIT 40")
    recent = rows("SELECT * FROM hypotheses WHERE status='rejected' AND COALESCE(note,'') NOT LIKE 'passed backtest%' "
                  "ORDER BY ts DESC LIMIT 60")
    misses, seen = [], set()
    for h in sorted(recent, key=lambda r: -(r["robust"] or -1e9)):
        key = (h["base"], h["rules"])
        if key not in seen and len(misses) < 8:
            seen.add(key)
            misses.append(h)
    for h in ideas + misses:
        h["rules"] = json.loads(h["rules"])
        h["idea"] = describe(h["base"], h["rules"], h.get("params"))
        h["side"] = side_in(h.get("params"))
        p = json.loads(h.pop("params"))
        h["exits"] = {k: p.get(k) for k in ("take_profit", "stop_loss", "max_hold_min")}
        h["live"] = lab_live_stats(conn, h["id"]) if h["status"] in ("live", "retired", "graduated") else None
    tot = conn.execute("SELECT COUNT(*), COALESCE(SUM(tested),0), COALESCE(SUM(passed),0) FROM research_runs").fetchone()
    by_status = {r["status"]: r["n"] for r in rows("SELECT status, COUNT(*) n FROM hypotheses GROUP BY status")}
    last = rows("SELECT * FROM research_runs ORDER BY ts DESC LIMIT 1")
    beat = rows("SELECT * FROM heartbeat WHERE stage='research'")
    return {"findings": rows("SELECT * FROM findings ORDER BY ABS(t) DESC"), "ideas": ideas, "misses": misses,
            "totals": {"runs": tot[0], "tested": tot[1], "passed": tot[2], **by_status},
            "last_run": last[0] if last else None, "heartbeat": beat[0] if beat else None,
            "config": {"slots": config.LAB_SLOTS, "lab_size": config.LAB_SIZE, "fwd_trades": config.RESEARCH_FWD_TRADES,
                       "fwd_max_h": config.RESEARCH_FWD_MAX_H, "retire": config.LAB_RETIRE_TRADES,
                       "every": config.RESEARCH_EVERY_MIN, "ideas": config.RESEARCH_IDEAS}}


@app.get("/api/news")
def news_view(limit: int = 120):
    """Crypto headlines (tagged with the coins we trade) and this week's economic calendar."""
    now = time.time()
    items = rows("SELECT * FROM news ORDER BY ts DESC LIMIT ?", (limit,))
    for n in items:
        n["coins"] = json.loads(n["coins"] or "[]")
    held = sorted({(r["symbol"] or "").upper().removesuffix("USDT") for r in
                   rows("SELECT symbol FROM trades WHERE status='open'")})
    counts = {}
    for n in items:
        if now - n["ts"] < 86400:
            for c in n["coins"]:
                counts[c] = counts.get(c, 0) + 1
    cal = rows("SELECT * FROM calendar WHERE ts >= ? ORDER BY ts", (now - 3 * 86400,))
    nxt = next((c for c in cal if c["impact"] == "High" and c["ts"] > now), None)
    beat = rows("SELECT * FROM heartbeat WHERE stage='news'")
    return {"news": items, "held": held, "coin_counts": counts, "calendar": cal, "next_high": nxt,
            "server_time": now, "heartbeat": beat[0] if beat else None}


@app.get("/api/newsbrain")
def newsbrain_view():
    """What the news brain has learned, what it is doing right now, and how its actions turned out."""
    if not config.CRYPTO:
        return {"enabled": False}
    st = newsbrain.state(conn)
    learned = rows("SELECT * FROM news_learning ORDER BY n DESC, ABS(expect) DESC")
    acts = rows("SELECT * FROM news_actions ORDER BY ts DESC LIMIT 400")
    # collapse repeats: the same action on the same coin for the same headline is one decision
    seen, decisions = set(), []
    for a in acts:
        k = (a["kind"], a["coin"], a["news_id"] if a["news_id"] else a["detail"].split(": ", 1)[-1])
        if k in seen:
            continue
        seen.add(k)
        decisions.append(a)
    tally = {}
    for a in rows("SELECT outcome, COUNT(*) n FROM news_actions WHERE outcome IS NOT NULL AND outcome!='no data' GROUP BY outcome"):
        tally[a["outcome"]] = a["n"]
    return {"enabled": True, "state": st, "learned": learned, "actions": decisions[:40], "tally": tally,
            "server_time": time.time()}


@app.get("/api/smart")
def smart_view():
    """Smart-money brain (memecoins): followed leaderboard traders, their live trades, signals, learning, actions."""
    if config.CRYPTO:
        return {"enabled": False}
    now = time.time()
    st = smartmoney.state(conn)
    for c in st["coins"].values():
        c.pop("buyers", None), c.pop("sellers", None)
    fol = {r["wallet"] for r in smartmoney.followed(conn)}
    traders = rows("SELECT * FROM traders WHERE last_seen > ? ORDER BY last_seen DESC, last_rank ASC LIMIT 80",
                   (now - 3 * 86400,))
    for t in traders:
        t["followed"] = t["wallet"] in fol
        t["buys_24h"] = conn.execute("SELECT COUNT(*) FROM smart_trades WHERE wallet=? AND side='buy' AND ts>?",
                                     (t["wallet"], now - 86400)).fetchone()[0]
    feed = rows("SELECT st.*, tr.name, COALESCE(tk.symbol, (SELECT symbol FROM signals WHERE mint=st.mint AND symbol IS NOT NULL "
                "LIMIT 1)) symbol, tk.status FROM smart_trades st LEFT JOIN traders tr ON tr.wallet=st.wallet "
                "LEFT JOIN tokens tk ON tk.mint=st.mint ORDER BY st.ts DESC LIMIT 60")
    sig = rows("SELECT kind, COUNT(*) n FROM signals WHERE ts > ? GROUP BY kind", (now - 3600,))
    learned = rows("SELECT * FROM signal_learning ORDER BY n DESC")
    acts = rows("SELECT * FROM news_actions ORDER BY ts DESC LIMIT 300")
    seen, decisions = set(), []
    for a in acts:
        k = (a["kind"], a["coin"], a["news_id"] or a["detail"])
        if k not in seen:
            seen.add(k)
            decisions.append(a)
    tally = {r["outcome"]: r["n"] for r in rows(
        "SELECT outcome, COUNT(*) n FROM news_actions WHERE outcome IS NOT NULL AND outcome!='no data' GROUP BY outcome")}
    copy_open = rows("SELECT symbol, entry_ts, entry_price, last_price FROM trades WHERE strategy='copy' AND status='open'")
    beat = rows("SELECT * FROM heartbeat WHERE stage='smart'")
    return {"enabled": True, "state": st, "traders": traders, "feed": feed, "signals_1h": {r["kind"]: r["n"] for r in sig},
            "learned": learned, "actions": decisions[:40], "tally": tally, "copy_open": copy_open,
            "heartbeat": beat[0] if beat else None, "server_time": now}


@app.get("/api/timemachine")
def timemachine_view():
    """Time machine: odds for open positions, recent entry checks, and how well its odds have matched reality."""
    now = time.time()
    checks = rows("SELECT id, ts, strategy, mint, symbol, price, ok, p_target, p_stop, p_trail, p_neither, avg_r, avg_r_gross, "
                  "breakeven, verdict, action, hist, why, trade_id, outcome, actual_ret FROM tm_checks ORDER BY ts DESC LIMIT 60")
    for c in checks:
        c["hist"] = json.loads(c["hist"]) if c["hist"] else None
    live = []
    for r in rows("SELECT l.result, l.ts lts, t.* FROM tm_live l JOIN trades t ON t.id=l.trade_id WHERE t.status='open' "
                  "ORDER BY t.entry_ts DESC"):
        res = json.loads(r.pop("result"))
        res.pop("fan", None)
        r["odds"] = res
        r["ret"] = (r["last_price"] / r["entry_price"] - 1) if r["last_price"] and r["entry_price"] else None
        live.append(r)
    hour = rows("SELECT action, COUNT(*) n FROM tm_checks WHERE ts > ? GROUP BY action", (now - 3600,))
    if config.CRYPTO:
        data = conn.execute("SELECT COUNT(DISTINCT mint), COUNT(*), MIN(ts) FROM bars").fetchone()
        data = {"coins": data[0], "candles": data[1], "since": data[2]}
    else:
        data = {"coins": conn.execute("SELECT COUNT(DISTINCT mint) FROM snapshots WHERE ts > ?", (now - 2 * 86400,)).fetchone()[0]}
    beat = rows("SELECT * FROM heartbeat WHERE stage='timemachine'")
    return {"checks": checks, "live": live, "hour": {r["action"]: r["n"] for r in hour}, "data": data,
            "calibration": timemachine.calibration(conn), "block_r": timemachine.BLOCK_R, "crypto": config.CRYPTO,
            "unit": config.UNIT, "heartbeat": beat[0] if beat else None, "server_time": now}


@app.get("/api/timemachine/run")
def timemachine_run(check_id: int = 0, trade_id: int = 0):
    """A deep 10,000-replay run with sample paths, for the fan chart."""
    if trade_id:
        t = conn.execute("SELECT * FROM trades WHERE id=?", (trade_id,)).fetchone()
        p, mint, sym = json.loads(t["params"]), t["mint"], t["symbol"]
        age = None
        if not config.CRYPTO:
            row = conn.execute("SELECT pair_created_at FROM tokens WHERE mint=?", (mint,)).fetchone()
            age = (time.time() - row[0]) / 60 if row and row[0] else 0
        res = timemachine.plan_for(conn, mint, p, age_min=age, elapsed_min=(time.time() - t["entry_ts"]) / 60,
                                   entry=t["entry_price"] / (t["last_price"] or t["entry_price"]), n=10000, keep_paths=60)
        res.update(label=f"{sym} · {t['strategy']} · open position, from now", strategy=t["strategy"], p=p,
                   entry_rel=t["entry_price"] / (t["last_price"] or t["entry_price"]))
    else:
        c = conn.execute("SELECT * FROM tm_checks WHERE id=?", (check_id,)).fetchone()
        p = json.loads(c["params"])
        age = None
        if not config.CRYPTO:
            row = conn.execute("SELECT pair_created_at FROM tokens WHERE mint=?", (c["mint"],)).fetchone()
            age = (c["ts"] - row[0]) / 60 if row and row[0] else 0
        res = timemachine.plan_for(conn, c["mint"], p, t=c["ts"], age_min=age, n=10000, keep_paths=60)
        res.update(label=f"{c['symbol']} · {c['strategy']} · plan at {time.strftime('%H:%M', time.localtime(c['ts']))}",
                   strategy=c["strategy"], p=p, entry_rel=1.0)
    return res


@app.get("/api/tracker")
def tracker_view():
    """Every coin that passed the safety filters: its profile and what happened after it passed."""
    import statistics
    coins = rows("SELECT * FROM token_research ORDER BY passed_at DESC LIMIT 300")
    for c in coins:
        c["traded_by"] = json.loads(c["traded_by"] or "[]")
        c["rug_dangers"] = json.loads(c["rug_dangers"] or "[]")
        c["rug_warnings"] = json.loads(c["rug_warnings"] or "[]")
        c["age_at_pass_min"] = (c["passed_at"] - c["pair_created"]) / 60 if c["pair_created"] else None
    judged = [c for c in coins if c["ret_1h"] is not None]

    def group(label, pred, yes, no):
        out = []
        for name, sub in ((yes, [c for c in judged if pred(c)]), (no, [c for c in judged if not pred(c)])):
            out.append({"name": name, "n": len(sub),
                        "median_1h": statistics.median(c["ret_1h"] for c in sub) if sub else None,
                        "rugged": sum(c["verdict"] == "rugged" for c in sub) / len(sub) if sub else None,
                        "good": sum(c["verdict"] in ("runner", "mooned") for c in sub) / len(sub) if sub else None})
        return {"label": label, "groups": out}

    compare = [
        group("Website", lambda c: bool(c["website"]), "has a website", "no website"),
        group("Socials", lambda c: (c["n_socials"] or 0) >= 2, "2+ links (site, X, Telegram)", "0-1 links"),
        group("RugCheck dangers", lambda c: bool(c["rug_dangers"]), "has danger flags", "no danger flags"),
        group("RugCheck score", lambda c: (c["rug_score"] or 0) > 30, "score above 30 (riskier)", "score 30 or below"),
        group("Paid boost", lambda c: (c["boosts"] or 0) > 0, "boosted on DexScreener", "not boosted"),
        group("Route in", lambda c: bool(c["revived"]), "revived by re-screen", "passed first time"),
    ]
    verdicts = {}
    for c in coins:
        verdicts[c["verdict"] or "new"] = verdicts.get(c["verdict"] or "new", 0) + 1
    return {"coins": coins, "compare": compare, "verdicts": verdicts, "judged": len(judged),
            "median_1h": statistics.median(c["ret_1h"] for c in judged) if judged else None,
            "server_time": time.time()}


@app.get("/api/tokens")
def tokens(limit: int = 50):
    order = "CASE WHEN rank IS NULL THEN 9999 ELSE rank END, first_seen DESC" if config.CRYPTO else "first_seen DESC"
    data = rows(f"SELECT * FROM tokens ORDER BY {order} LIMIT ?", (limit,))
    for r in data:
        r["rug_flags"] = json.loads(r["rug_flags"] or "[]")
    return data


@app.get("/api/pipeline")
def pipeline(window: int = 300):
    since = time.time() - window
    counts = {s: {} for s in STAGES}
    for r in rows("SELECT stage, kind, COUNT(*) n FROM events WHERE ts>=? GROUP BY stage, kind", (since,)):
        counts.setdefault(r["stage"], {})[r["kind"]] = r["n"]
    beats = {r["stage"]: r for r in rows("SELECT * FROM heartbeat")}
    now = time.time()
    stages = {}
    for s in STAGES:
        b = beats.get(s)
        age = now - b["ts"] if b else None
        state = "offline" if age is None or age > 120 else ("running" if b["status"] == "running" else "ok")
        stages[s] = {"counts": counts.get(s, {}), "state": state, "detail": b["detail"] if b else "", "age": age}
    return {"stages": stages, "window": window}


@app.get("/api/metabrain")
def api_metabrain():
    v = dict(metabrain.learn(conn, persist=False))
    v = {k: x for k, x in v.items() if k not in ("model",)}
    v["recent"] = rows("SELECT m.trade_id, m.strategy, m.pred, m.mult, m.active, t.symbol, t.status, t.pnl_sol, t.size_sol "
                       "FROM meta_inputs m JOIN trades t ON t.id = m.trade_id WHERE m.pred IS NOT NULL "
                       "ORDER BY m.trade_id DESC LIMIT 12")
    return v


@app.get("/api/risk")
def api_risk():
    r = risk.state(conn)
    r.pop("held", None)
    f = conn.execute("SELECT COUNT(*), AVG(entry_slip), AVG(model_slip), "
                     "SUM(exit_slip IS NOT NULL), AVG(exit_slip) FROM trades WHERE fill_src='jupiter' AND status!='void'").fetchone()
    r["fills"] = {"on": bool(config.JUPITER_FILLS) and not config.CRYPTO, "n": f[0], "buy_slip": f[1],
                  "model_slip": f[2], "sells": f[3] or 0, "sell_slip": f[4]}
    return r


@app.get("/api/floor")
def floor():
    """Everything the trading floor needs: desks per strategy, open positions with a price trail, recent fills."""
    from bot import learning
    from bot.backtest import current_params
    params = current_params(conn)
    params.update({n: p for n, (_, p) in learning.lab_desks(conn).items()})
    if not config.CRYPTO and config.SMART_TRADE:
        params["copy"] = smartmoney.COPY_PARAMS
    now = time.time()
    day = now - 86400
    desks = []
    for name, p in params.items():
        eq = conn.execute("SELECT equity_sol FROM equity WHERE strategy=? ORDER BY ts DESC LIMIT 1", (name,)).fetchone()
        st = conn.execute(
            "SELECT COUNT(*) n, SUM(pnl_sol>0) w, COALESCE(SUM(pnl_sol),0) pnl FROM trades "
            "WHERE strategy=? AND status='closed' AND exit_ts>=?", (name, day)).fetchone()
        desks.append({"strategy": name, "equity": eq[0] if eq else None, "trades_24h": st["n"],
                      "wins_24h": st["w"] or 0, "pnl_24h": st["pnl"],
                      "take_profit": p.get("take_profit"), "stop_loss": p.get("stop_loss"),
                      "max_hold_min": p.get("max_hold_min")})
    positions = rows("SELECT * FROM trades WHERE status='open' ORDER BY entry_ts DESC")
    for t in positions:
        trail = conn.execute(
            "SELECT price_usd FROM snapshots WHERE mint=? AND ts>=? ORDER BY ts DESC LIMIT 60",
            (t["mint"], t["entry_ts"] - 120)).fetchall()
        t["trail"] = [r[0] for r in reversed(trail) if r[0]]
        p = json.loads(t["params"]) if t.get("params") else params.get(t["strategy"], {})
        t["take_profit"], t["stop_loss"], t["max_hold_min"] = p.get("take_profit"), p.get("stop_loss"), p.get("max_hold_min")
        t["ret"] = ((t["last_price"] / t["entry_price"] - 1) * (-1 if t.get("side") == "short" else 1)
                    if t["last_price"] and t["entry_price"] else 0.0)
        t["age_min"] = (now - t["entry_ts"]) / 60
    fills = rows("SELECT strategy, symbol, pnl_sol, exit_reason, exit_ts, entry_price, exit_price, side FROM trades "
                 "WHERE status='closed' ORDER BY exit_ts DESC LIMIT 25")
    out = {"desks": desks, "positions": positions, "fills": fills, "server_time": now}
    if config.CRYPTO:  # market heatmap: every coin we trade, with a 60-minute price trail
        coins = rows("SELECT mint, symbol, rank, price, change_24h, change_h1, vol_24h, high_24h, low_24h FROM tokens "
                     "WHERE status IN ('passed','traded') ORDER BY CASE WHEN rank IS NULL THEN 9999 ELSE rank END")
        trails = {}
        for r in conn.execute("SELECT mint, price_usd, change_m5 FROM snapshots WHERE ts>=? ORDER BY ts", (now - 3660,)):
            trails.setdefault(r[0], []).append((r[1], r[2]))
        held = {}
        for t in positions:
            held.setdefault(t["mint"], []).append(t["strategy"])
        for c in coins:
            tr = trails.get(c["mint"], [])
            c["trail"] = [p for p, _ in tr if p]
            c["change_m5"] = tr[-1][1] if tr else None
            c["held_by"] = held.get(c["mint"], [])
        out["market"] = coins
    return out


# the busy, repetitive events: every scan, reject, signal and blocked buy. "Key" leaves them out.
FEED_NOISE = ("stage IN ('sources','collector','tracker') OR stage||':'||kind IN ('rescreen:check','rescreen:bury',"
              "'filter:reject','filter:pass','strategy:signal','strategy:skip','optimizer:keep','optimizer:start')")


@app.get("/api/events")
def events(after: int = 0, limit: int = 100, view: str = "all"):
    key = f" AND NOT ({FEED_NOISE})" if view == "key" else ""
    if after:
        return rows(f"SELECT * FROM events WHERE id>?{key} ORDER BY id LIMIT ?", (after, limit))
    return list(reversed(rows(f"SELECT * FROM events WHERE 1{key} ORDER BY id DESC LIMIT ?", (min(limit, 500),))))


@app.get("/api/feedstats")
def feedstats(mins: int = 10):
    c = {f"{r['stage']}:{r['kind']}": r["n"] for r in rows(
        "SELECT stage, kind, COUNT(*) n FROM events WHERE ts>? GROUP BY 1, 2", (time.time() - mins * 60,))}
    g = lambda *k: sum(c.get(x, 0) for x in k)
    return {"mins": mins, "screened": g("filter:pass", "filter:reject"), "passed": g("filter:pass"),
            "signals": g("strategy:signal"), "blocked": g("strategy:skip"),
            "bought": g("wallet:open"), "sold": g("wallet:close")}



@app.get("/api/journal")
def journal_view(hours: float = 24):
    """The trade journal for the last `hours`: lessons from today's trades (bot/journal.py)."""
    from bot import journal
    return journal.build(conn, time.time() - hours * 3600)


_lb = {}


@app.get("/api/leaderboard")
def leaderboard_view(period: str = "all"):
    """Every desk ranked, with its live-readiness score (an indicator only: nothing switches on from it)."""
    period = period if period in leaderboard.PERIODS else "all"
    hit = _lb.get(period)
    if hit and time.time() - hit[0] < 30:
        return hit[1]
    import sqlite3
    own = sqlite3.connect(f"file:{db.DB_PATH}?mode=ro", uri=True, timeout=30)  # its own connection: the shared one isn't thread-safe
    own.row_factory = sqlite3.Row
    try:
        board = leaderboard.build(own, period)
        prio = leaderboard.load_promising(own)
        for r in board:
            r["promising"] = r["name"] in prio
    finally:
        own.close()
    out = {"period": period, "rows": board, "min_trades": leaderboard.MIN_TRADES,
           "min_days": leaderboard.MIN_DAYS, "unit": config.UNIT, "paper_only": True,
           "reserve": config.PRIORITY_RESERVE if config.PRIORITY else 0, "focus": config.RESEARCH_FOCUS if config.PRIORITY else 0}
    _lb[period] = (time.time(), out)
    return out


@app.get("/api/desk")
def desk_view(name: str = "lab-4"):
    """One desk in full (Strategy tab). Its own read-only connection: the shared one isn't thread-safe."""
    import sqlite3
    from bot import deskview
    own = sqlite3.connect(f"file:{db.DB_PATH}?mode=ro", uri=True, timeout=30)
    own.row_factory = sqlite3.Row
    try:
        out = deskview.detail(own, name)
        out["desks"] = deskview.desks(own)
        return out
    finally:
        own.close()


@app.get("/api/brain")
def brain_view():
    """One page for the whole learning pipeline: what every desk is doing, whether each brain helps, what the
    blocked buys would have made, and what the system changed about itself."""
    from bot import learning
    from bot.backtest import current_versions
    from bot.research import describe
    from bot.strategies import DEFAULTS
    now = time.time()
    day = now - 86400

    def stats(where, args=()):
        r = conn.execute(f"SELECT COUNT(*) n, SUM(pnl_sol>0) w, AVG(pnl_sol/size_sol) a, COALESCE(SUM(pnl_sol),0) p "
                         f"FROM trades WHERE status='closed' AND size_sol>0 AND {where}", args).fetchone()
        return {"n": r["n"], "win": (r["w"] or 0) / r["n"] if r["n"] else None, "avg": r["a"], "pnl": r["p"]}

    def shadow_stats(where, args=()):
        try:
            r = conn.execute(f"SELECT COUNT(*) n, SUM(ret>0) w, AVG(ret) a, COALESCE(SUM(ret*size),0) p FROM shadow_trades "
                             f"WHERE status='closed' AND {where}", args).fetchone()
        except Exception:
            return {"n": 0, "win": None, "avg": None, "pnl": 0}
        return {"n": r["n"], "win": (r["w"] or 0) / r["n"] if r["n"] else None, "avg": r["a"], "pnl": r["p"]}

    # ---- desks: core desks, live lab desks, copy desk
    weights = learning.desk_weights(conn)
    versions = current_versions(conn)
    desks = []
    names = list(DEFAULTS)
    labs = rows("SELECT id, base, rules, params, live_ts, fwd_score, status FROM hypotheses WHERE status IN ('live', 'graduated') ORDER BY live_ts")
    names += [f"lab-{h['id']}" for h in labs]
    if not config.CRYPTO and conn.execute("SELECT 1 FROM trades WHERE strategy='copy' LIMIT 1").fetchone():
        names.append("copy")
    lab_by = {f"lab-{h['id']}": h for h in labs}
    from bot.consistency import bench_state
    bench = bench_state(conn)
    from bot import portfolio
    pf = portfolio.load(conn) if config.PORTFOLIO else {}
    for n in names:
        s = stats("strategy=?", (n,))
        s24 = stats("strategy=? AND exit_ts>=?", (n, day))
        sh = shadow_stats("strategy=?", (n,))
        opens = conn.execute("SELECT COUNT(*) FROM trades WHERE strategy=? AND status='open'", (n,)).fetchone()[0]
        d = {"name": n, "all": s, "day": s24, "shadow": sh, "open": opens}
        if n in lab_by:
            h = lab_by[n]
            grad = h["status"] == "graduated"
            d.update(kind="graduated" if grad else "lab", what=describe(h["base"], json.loads(h["rules"]), h.get("params")), since=h["live_ts"],
                     size=weights.get(n, {}).get("weight", 1.0) if grad else config.LAB_SIZE)
        elif n == "copy":
            d.update(kind="copy", what="copies buys of the top smart-money traders", since=None, size=config.LAB_SIZE)
        else:
            vid = versions.get(n, (0, None))[0]
            row = conn.execute("SELECT ts FROM params_history WHERE id=?", (vid,)).fetchone() if vid else None
            d.update(kind="core", what=None, since=row[0] if row else None, size=weights.get(n, {}).get("weight", 1.0),
                     version=vid)
        from bot import consistency
        d["cons"] = consistency.desk(conn, n)
        b = bench.get(n)
        d["bench"] = b if b and b.get("since") else None
        d["verdict"] = "benched" if d["bench"] else d["cons"]["verdict"]
        pt = (pf.get("desks") or {}).get(n)
        if pt:  # portfolio manager decides the real bet size
            d["tier"] = pt
            d["size"] = pt["mult"] * (pf.get("brakes") or {}).get("mult", 1.0)
            if pt["tier"] == "sidelined" and not d["bench"]:
                d["verdict"] = "sidelined"
        desks.append(d)
    desks.sort(key=lambda d: -(d["all"]["pnl"] or 0))

    # ---- pipeline counts
    by_status = {r["status"]: r["n"] for r in rows("SELECT status, COUNT(*) n FROM hypotheses GROUP BY status")}
    tot = conn.execute("SELECT COALESCE(SUM(tested),0), COALESCE(SUM(passed),0) FROM research_runs").fetchone()
    tested_24 = conn.execute("SELECT COALESCE(SUM(tested),0) FROM research_runs WHERE ts>=?", (day,)).fetchone()[0]
    ev = {r["kind"]: r["n"] for r in rows("SELECT kind, COUNT(*) n FROM events WHERE stage='optimizer' AND ts>=? "
                                          "GROUP BY kind", (day,))}
    try:
        sh_open = conn.execute("SELECT COUNT(*) FROM shadow_trades WHERE status='open'").fetchone()[0]
        sh_closed = conn.execute("SELECT COUNT(*) FROM shadow_trades WHERE status='closed'").fetchone()[0]
    except Exception:
        sh_open = sh_closed = 0
    mb = metabrain.learn(conn, persist=False)
    cal = timemachine.calibration(conn)
    real_day = stats("exit_ts>=?", (day,))
    flow = {
        "research": {"tested": tot[0], "tested_24h": tested_24, "passed": tot[1], "forward": by_status.get("forward", 0),
                     "ready": by_status.get("ready", 0), "live": by_status.get("live", 0), "slots": config.LAB_SLOTS,
                     "graduated": by_status.get("graduated", 0), "grad_trades": config.GRAD_TRADES, "grad_score": config.GRAD_SCORE,
                     "retired": by_status.get("retired", 0), "faded": by_status.get("faded", 0)},
        "tuning": {"runs_24h": ev.get("start", 0), "promoted_24h": ev.get("promote", 0), "rollbacks_24h": ev.get("rollback", 0),
                   "every": config.OPT_EVERY_MIN, "window_h": config.OPT_WINDOW_H},
        "meta": {"active": mb.get("active"), "why": mb.get("why"), "n": mb.get("n"), "shadow": mb.get("shadow", 0),
                 "skill": mb.get("skill"), "need": mb.get("min_trades")},
        "tm": {"n": cal.get("n"), "gap": cal.get("gap"), "trusted": cal.get("trusted")},
        "shadow": {"open": sh_open, "closed": sh_closed},
        "trades_24h": real_day,
    }

    # ---- brains: does each input help?
    brains = []
    for i in mb.get("inputs", []):
        brains.append({"name": i["label"], "verdict": i["verdict"], "corr": i["corr"], "used": i["used"],
                       "note": "how its signal lined up with real and shadow trade results"})
    tm_block = shadow_stats("blocked_by='time machine odds against'")
    brains.append({"name": "Time machine (odds check)", "verdict": "not enough data" if not cal.get("n") or cal["n"] < 10
                   else "accurate" if (cal.get("gap") or 1) <= 0.10 else "off", "gap": cal.get("gap"), "used": cal.get("n"),
                   "note": "predicted odds vs how trades really ended", "veto": tm_block})

    # ---- blocked buys (shadow trades) by reason vs real trades
    blocks = []
    try:
        for r in rows("SELECT blocked_by, COUNT(*) n, SUM(ret>0) w, AVG(ret) a, SUM(ret*size) p, "
                      "SUM(status='open') o FROM shadow_trades GROUP BY blocked_by ORDER BY n DESC"):
            closed = shadow_stats("blocked_by=?", (r["blocked_by"],))
            blocks.append({"why": r["blocked_by"], "open": r["o"], **closed})
    except Exception:
        pass
    real_all = stats("1=1")

    # ---- what the system changed about itself
    log_rows = rows("SELECT ts, stage, kind, message FROM events WHERE (stage='optimizer' AND kind IN ('promote','rollback')) "
                    "OR (stage='research' AND kind IN ('lab','graduate')) OR (stage='strategy' AND kind IN ('risk','bench','unbench','guard','rotate','tier','exits')) ORDER BY ts DESC LIMIT 30")
    if not config.CRYPTO:  # Brain + Learning are one page: the rug model / research budget notes join this log
        try:
            log_rows = sorted(log_rows + [{"ts": r["ts"], "stage": "learn", "kind": "learn", "message": r["text"]} for r in
                                          rows("SELECT ts, text FROM learn_log ORDER BY id DESC LIMIT 20")],
                              key=lambda e: -(e["ts"] or 0))[:40]
        except Exception:
            pass
    return {"desks": desks, "flow": flow, "brains": brains, "blocks": blocks, "real": real_all, "log": log_rows, "brakes": pf.get("brakes"),
            "unit": config.UNIT, "crypto": config.CRYPTO, "ev": ev_view()}


def ev_view():
    """Expected value per buy (calibration + self-check), learned exits per desk, and how much each source is trusted."""
    from bot import ev, exits
    try:
        ex = sorted(exits.load(conn).values(), key=lambda r: (r["status"] != "learned", -(r["n"] or 0)))
    except Exception:
        ex = []
    try:
        src = rows("SELECT source, kind, n, rate, weight FROM source_skill WHERE n > 0 ORDER BY n DESC LIMIT 12")
    except Exception:
        src = []
    for r in src:
        if r["kind"] == "wallet":
            r["source"] = r["source"][:6] + "…"
    try:
        cal = ev.calibration(conn)
    except Exception:
        cal = {"n": 0, "corr": None, "buckets": []}
    return {"on": bool(config.EV), "state": ev.load(conn), "ref": ev.REF, "cal": cal, "exits": ex,
            "learn_exits": bool(config.LEARN_EXITS), "sources": src}

# ---------------- execution layer (bot/executor.py): dryrun vs paper, kill switch, flatten ----------------
@app.get("/api/exec")
def exec_view():
    from bot import executor
    if config.CRYPTO:
        return JSONResponse({"error": "live execution is memecoin-only"}, status_code=404)
    import sqlite3
    own = db.connect_exec(readonly=True) if db.exec_path().exists() else sqlite3.connect(f"file:{db.DB_PATH}?mode=ro", uri=True, timeout=30)
    own.row_factory = sqlite3.Row
    try:
        rows = executor.panel(own)
        st = executor._kv(own, "exec_state", {}) or {}
        hb = own.execute("SELECT ts, status, detail FROM heartbeat WHERE stage='executor'").fetchone()
        fl = executor._kv(own, "exec_flatten", None)
        lv = executor._kv(own, "live_state", None)
        live_modes = [n for n, m in executor.modes(own).items() if m["mode"] == "live"]
        all_modes = {n: m["mode"] for n, m in executor.modes(own).items()}
        speed = executor._kv(own, "exec_speed", None)
        lats = sorted(r[0] for r in own.execute("SELECT lat_s FROM orders WHERE side='buy' AND lat_s IS NOT NULL "
                                                 "ORDER BY id DESC LIMIT 50"))
        day0 = time.time() - 86400
        ent = own.execute("SELECT COUNT(*), SUM(state='refused' AND (error LIKE 'entry check:%' OR error LIKE 'live liquidity floor%')), "
                          "SUM(state IN ('dryrun_ok','reconciled','landed')) FROM orders WHERE side='buy' AND strategy='lab-4' "
                          "AND ts_intent>=? AND (error IS NULL OR error LIKE 'entry check:%' OR error LIKE 'live liquidity floor%' OR state!='refused')",
                          (day0,)).fetchone()
        why = [dict(r) for r in own.execute("SELECT error, COUNT(*) n FROM orders WHERE side='buy' AND strategy='lab-4' AND "
                                             "(error LIKE 'entry check:%' OR error LIKE 'live liquidity floor%') AND ts_intent>=? "
                                             "GROUP BY CASE WHEN error LIKE 'live liquidity floor%' THEN 'floor' ELSE substr(error, 1, 32) END "
                                             "ORDER BY n DESC LIMIT 4", (day0,))]
        trig = [dict(r) for r in own.execute("SELECT trigger, COUNT(*) n FROM orders WHERE side='sell' AND trigger IS NOT NULL "
                                              "AND ts_intent>=? GROUP BY substr(trigger, 1, 18) ORDER BY n DESC", (day0,))]
        perf = {"speed": speed, "lat_median_s": lats[len(lats) // 2] if lats else None, "lat_n": len(lats),
                "entry_24h": {"checked": ent[0], "refused": ent[1] or 0, "passed": ent[2] or 0, "why": why},
                "triggers_24h": trig}
        live_orders = [dict(r) for r in own.execute(
            "SELECT id, strategy, symbol, mint, side, mode, state, size_sol, signature, sol_delta, net_fee, gap_bps, pnl_sol, "
            "tries, error, note, trigger, lat_s, ts_intent, ts_done FROM orders WHERE mode IN ('live','live-test') ORDER BY id DESC LIMIT 25")]
        from bot import live as live_mod
        positions = []
        for p in live_mod.positions(own):
            t = own.execute("SELECT entry_price, last_price, status FROM trades WHERE id=?", (p["paper_trade_id"],)).fetchone()
            cost = int(p["real_in_raw"]) / 1e9 if p["real_in_raw"] else p["size_sol"]
            swap = int(p["amount_raw"]) / 1e9 if p["amount_raw"] else cost
            mark = (t["last_price"] / t["entry_price"]) if t and t["last_price"] and t["entry_price"] else None
            positions.append({"symbol": p["symbol"], "mint": p["mint"], "strategy": p["strategy"], "state": p["state"],
                              "cost": cost, "swap": swap, "coins": p["real_out_raw"], "ts": p["ts_done"] or p["ts_intent"],
                              "value": swap * mark if mark else None, "pnl": swap * (mark - 1) if mark else None,
                              "paper_status": t["status"] if t else None, "signature": p["signature"]})
        recent = [dict(r) for r in own.execute(
            "SELECT id, strategy, symbol, side, state, size_sol, out_sol, price_impact, router, gap_bps, fee_sol, pnl_sol, "
            "paper_ret, error, note, ts_intent FROM orders ORDER BY id DESC LIMIT 15")]
    except sqlite3.OperationalError:
        rows, st, hb, fl, recent, lv, live_modes, all_modes, live_orders, positions, perf = [], {}, None, None, [], None, [], {}, [], [], {}
    finally:
        own.close()
    return {"rows": rows, "state": st, "kill": executor.killed(), "live": lv, "live_desks": live_modes, "modes": all_modes,
            "live_orders": live_orders, "positions": positions, "sol_usd": sol_usd(), "perf": perf,
            "live_limits": {"hard_stop": config.LIVE_HARD_STOP_WALLET_SOL, "min_score": config.MIGRATE_MIN_SCORE,
                            "allowed": _eligible_names()}, "flatten_pending": executor.flatten_path().exists(),
            "last_flatten": fl, "heartbeat": dict(hb) if hb else None, "recent": recent,
            "limits": {"trade": config.LIVE_TRADE_SOL, "max_open": config.LIVE_MAX_OPEN, "reserve": config.LIVE_FEE_RESERVE_SOL,
                       "daily_loss": config.LIVE_DAILY_LOSS_SOL, "hard_stop": config.LIVE_HARD_STOP_SOL,
                       "bankroll": config.DRYRUN_BANKROLL_SOL},
            "keyed": bool(config.JUPITER_API_KEY)}


@app.post("/api/exec/kill")
async def exec_kill(request: Request):
    from bot import executor
    if config.CRYPTO:
        return JSONResponse({"error": "live execution is memecoin-only"}, status_code=404)
    try:
        body = await request.json()
    except Exception:
        body = {}
    on = bool(body.get("on", True))
    executor.set_kill(on, "dashboard kill switch")
    return {"kill": executor.killed()}


def _eligible_names():
    from bot import migrate
    try:
        b = migrate.board()
        return sorted(n for n in b if (migrate.score(n, b) or 0) >= config.MIGRATE_MIN_SCORE)
    except Exception:
        return []


def _memecoin_only():
    return JSONResponse({"error": "live execution is memecoin-only"}, status_code=404) if config.CRYPTO else None


OPS_STAGES = ["signal", "checks", "quote", "sign", "send", "landed", "reconciled", "watch", "sell", "closed"]


def _ops_stage(o):
    """Which pipeline stage an order is in right now (for in-flight orders)."""
    st = o["state"]
    if o["side"] == "sell":
        return "sell" if st in ("intent", "quoted", "signed", "sent", "expired", "landed") else "closed"
    return {"intent": "checks", "quoted": "quote", "signed": "sign", "sent": "send", "expired": "send",
            "landed": "landed"}.get(st, "reconciled")


@app.get("/api/exec/ops")
def exec_ops():
    """Live operations: the execution pipeline stage by stage today (live and dryrun), what is in flight now, and a
    feed of what the executor did. Read only."""
    if (r := _memecoin_only()):
        return r
    from bot import live as live_mod
    now = time.time()
    lt = time.localtime(now)
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    x = db.connect_exec(readonly=True)
    try:
        rows = [dict(o) for o in x.execute("SELECT * FROM orders WHERE ts_intent>=? ORDER BY id", (midnight,))]
        counts = {}
        reasons = {}

        def bump(mode, stage, k, why=None):
            c = counts.setdefault(mode, {s: {"ok": 0, "skip": 0, "fail": 0} for s in OPS_STAGES})
            c[stage][k] += 1
            if why:
                w = reasons.setdefault(mode, {}).setdefault(stage, {})
                w[why] = w.get(why, 0) + 1

        def short(e):
            e = (e or "?").replace("entry check: ", "")
            return e.split(" (")[0][:70]
        for o in rows:
            m, st, err = o["mode"], o["state"], o["error"]
            if m not in ("live", "dryrun"):
                continue
            if o["side"] == "buy":
                bump(m, "signal", "ok")
                if st == "refused":
                    bump(m, "checks", "skip", short(err))
                    continue
                bump(m, "checks", "ok")
                if o["ts_quoted"] is None and st in ("failed", "dryrun_fail"):
                    bump(m, "quote", "fail", short(err))
                    continue
                if o["ts_quoted"] is not None:
                    bump(m, "quote", "ok")
                if m == "dryrun":
                    if st == "dryrun_ok":
                        bump(m, "landed", "ok")
                    elif st == "dryrun_fail":
                        bump(m, "landed", "fail", short(err))
                    continue
                if o["signature"] or st in ("signed", "sent", "expired", "landed", "reconciled"):
                    bump(m, "sign", "ok")
                if o["ts_sent"] is not None:
                    bump(m, "send", "ok")
                if st in ("landed", "reconciled"):
                    bump(m, "landed", "ok")
                elif st == "failed":
                    bump(m, "landed", "fail", short(err))
                if st == "reconciled":
                    bump(m, "reconciled", "ok")
            else:
                if o["trigger"] and not str(o["trigger"]).startswith("paper exit"):
                    bump(m, "watch", "ok", short(o["trigger"]))
                if st in ("reconciled", "dryrun_ok"):
                    bump(m, "sell", "ok")
                elif st in ("failed", "dryrun_fail"):
                    bump(m, "sell", "fail", short(err))
                if o["pnl_sol"] is not None:
                    bump(m, "closed", "ok")
        pnl = {r[0]: r[1] for r in x.execute("SELECT mode, SUM(pnl_sol) FROM orders WHERE side='sell' AND pnl_sol IS NOT "
                                              "NULL AND ts_intent>=? GROUP BY mode", (midnight,))}
        flight = []
        for o in x.execute("SELECT * FROM orders WHERE state IN ('intent','quoted','signed','sent','expired','landed') "
                           "AND mode IN ('live','dryrun') AND ts_intent>=? ORDER BY id", (now - 600,)):
            o = dict(o)
            flight.append({"id": o["id"], "mode": o["mode"], "desk": o["strategy"], "symbol": o["symbol"],
                           "side": o["side"], "stage": _ops_stage(o), "age": now - o["ts_intent"]})
        held = [{"id": p["id"], "mode": "live", "desk": p["strategy"], "symbol": p["symbol"], "side": "hold",
                 "stage": "watch", "age": now - (p["ts_landed"] or p["ts_intent"])} for p in live_mod.positions(x)
                if p["state"] == "reconciled"]
        dry = [dict(r) for r in x.execute(
            "SELECT b.id, b.strategy, b.symbol, b.ts_done FROM orders b WHERE b.mode='dryrun' AND b.side='buy' "
            "AND b.state='dryrun_ok' AND b.ts_intent>=? AND NOT EXISTS (SELECT 1 FROM orders s WHERE "
            "s.paper_trade_id=b.paper_trade_id AND s.side='sell' AND s.mode='dryrun')", (now - 86400,))]
        held += [{"id": d["id"], "mode": "dryrun", "desk": d["strategy"], "symbol": d["symbol"], "side": "hold",
                  "stage": "watch", "age": now - (d["ts_done"] or now)} for d in dry]
        feed = []
        for o in x.execute("SELECT * FROM orders WHERE mode IN ('live','dryrun') ORDER BY id DESC LIMIT 40"):
            o = dict(o)
            feed.append({"ts": o["ts_done"] or o["ts_intent"], "kind": "order", "mode": o["mode"], "desk": o["strategy"],
                         "symbol": o["symbol"], "side": o["side"], "state": o["state"], "error": o["error"],
                         "trigger": o["trigger"], "lat_s": o["lat_s"], "sig": o["signature"], "pnl": o["pnl_sol"],
                         "gap_bps": o["gap_bps"], "note": o["note"]})
        for e in x.execute("SELECT ts, kind, message FROM bot.events WHERE stage='executor' AND kind IN "
                           "('migrate','halt','flatten','kill','resume') ORDER BY id DESC LIMIT 20"):
            feed.append({"ts": e[0], "kind": e[1], "message": e[2]})
        feed.sort(key=lambda f: -(f["ts"] or 0))
        modes = {r[0]: r[1] for r in x.execute("SELECT strategy, mode FROM exec_modes")}
    finally:
        x.close()
    return {"stages": OPS_STAGES, "counts": counts, "reasons": reasons, "pnl": pnl, "flight": flight + held,
            "feed": feed[:50], "modes": modes, "now": now}


_pnl_q = {}  # buy order id -> (ts, SOL value from a real Jupiter sell quote)
_HTTP = []


def _http():
    if not _HTTP:
        import httpx
        _HTTP.append(httpx.Client(headers={"user-agent": config.USER_AGENT}))
    return _HTTP[0]


@app.get("/api/exec/pnl")
def exec_pnl():
    """Live P/L: realized round trips plus open live positions marked to a real Jupiter sell quote (cached 5 s).
    Real-money orders only (mode 'live'; the manual test swaps are mode 'live-test'). Read only."""
    if (r := _memecoin_only()):
        return r
    from bot import live as live_mod, quotes
    now = time.time()
    lt = time.localtime(now)
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    x = db.connect_exec(readonly=True)
    try:
        sells = [dict(r) for r in x.execute("SELECT strategy, pnl_sol, COALESCE(ts_done, ts_intent) ts FROM orders WHERE "
                                            "mode='live' AND side='sell' AND pnl_sol IS NOT NULL ORDER BY ts")]
        opens = [p for p in live_mod.positions(x) if p["state"] == "reconciled"]
    finally:
        x.close()
    unreal, per_open = 0.0, []
    for p in opens:
        cost = int(p["real_in_raw"]) / 1e9 if p["real_in_raw"] else (p["size_sol"] or 0)
        hit = _pnl_q.get(p["id"])
        if not hit or now - hit[0] > 5:
            try:
                q = quotes.quote(_http(), p["mint"], quotes.SOL_MINT, int(p["real_out_raw"] or 0), 300, timeout=3)
                val = int(q["data"]["outAmount"]) / 1e9 if q["status"] == "ok" else (0.0 if q["status"] == "no_route" else None)
            except Exception:
                val = None
            hit = _pnl_q[p["id"]] = (now, val if val is not None else (hit[1] if hit else None))
        val = hit[1]
        u = (val + live_mod.TOKEN_ACCOUNT_RENT - cost) if val is not None else None  # the rent comes back on close
        unreal += u or 0.0
        per_open.append({"desk": p["strategy"], "symbol": p["symbol"], "cost": cost, "value": val, "upnl": u})
    desks = {}
    for t in sells:
        d = desks.setdefault(t["strategy"], {"realized": 0.0, "unrealized": 0.0, "trades": 0, "wins": 0})
        d["realized"] += t["pnl_sol"]
        d["trades"] += 1
        d["wins"] += t["pnl_sol"] > 0
    for o in per_open:
        desks.setdefault(o["desk"], {"realized": 0.0, "unrealized": 0.0, "trades": 0, "wins": 0})["unrealized"] += o["upnl"] or 0
    realized = sum(t["pnl_sol"] for t in sells)
    today = sum(t["pnl_sol"] for t in sells if t["ts"] >= midnight)
    cum, curve = 0.0, []
    for t in sells:
        cum += t["pnl_sol"]
        curve.append([t["ts"], cum])
    curve.append([now, realized + unreal])
    n, wins = len(sells), sum(1 for t in sells if t["pnl_sol"] > 0)
    return {"total": realized + unreal, "realized": realized, "unrealized": unreal, "today": today + unreal,
            "today_realized": today, "trades": n, "wins": wins, "win_rate": wins / n if n else None,
            "desks": desks, "open": per_open, "curve": curve, "sol_usd": sol_usd(), "ts": now,
            "daily_limit": config.LIVE_DAILY_LOSS_SOL or None}


@app.get("/api/migrate")
def migrate_view():
    """The Migrating tab: desks scoring >= MIGRATE_MIN_SCORE, their modes, the shared live limits, the activate log."""
    if (r := _memecoin_only()):
        return r
    from bot import migrate
    x = db.connect_exec(readonly=True)
    try:
        return migrate.view(x)
    finally:
        x.close()


async def _body(request):
    try:
        return await request.json()
    except Exception:
        return {}


@app.post("/api/migrate/activate")
async def migrate_activate(request: Request):
    """Deploy a desk to live (real SOL). The server re-checks everything: typed name, score, kill switch, wallet."""
    if (r := _memecoin_only()):
        return r
    from bot import migrate
    b = await _body(request)
    x = db.connect_exec()
    try:
        return migrate.activate(x, str(b.get("name") or ""), str(b.get("typed") or ""), by="dashboard")
    except (ValueError, RuntimeError) as e:
        x.rollback()
        return JSONResponse({"error": str(e)}, status_code=400)
    finally:
        x.close()


@app.get("/api/lab/retired")
def lab_retired():
    """Lab desks retired (automatically or by research), newest first, with what they were. Read only."""
    c = db.connect(readonly=True) if "readonly" in db.connect.__code__.co_varnames else db.connect()
    try:
        rows = [dict(r) for r in c.execute(
            "SELECT h.id, h.base, h.note, h.ended_ts, h.live_ts, (SELECT COUNT(*) FROM trades t WHERE t.strategy='lab-'||h.id) n "
            "FROM hypotheses h WHERE status='retired' ORDER BY COALESCE(ended_ts, 0) DESC LIMIT 60")]
    finally:
        c.close()
    return {"retired": rows, "limit_h": config.RETIRE_ZERO_TRADE_H, "max_trades": config.RETIRE_MAX_TRADES}


@app.post("/api/lab/restore")
async def lab_restore(request: Request):
    from bot import research
    b = await _body(request)
    c = db.connect()
    try:
        research.restore(c, int(b.get("id") or 0))
        return {"ok": True}
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    finally:
        c.close()


@app.post("/api/migrate/withdraw")
async def migrate_withdraw(request: Request):
    """Back to dryrun. sell_now: also sell this desk's live positions now (only this desk's)."""
    if (r := _memecoin_only()):
        return r
    from bot import migrate
    b = await _body(request)
    x = db.connect_exec()
    try:
        return migrate.withdraw(x, str(b.get("name") or ""), sell_now=bool(b.get("sell_now")),
                                why="withdrawn from the dashboard" + (" (sell now)" if b.get("sell_now") else ""))
    except (ValueError, RuntimeError) as e:
        x.rollback()
        return JSONResponse({"error": str(e)}, status_code=400)
    finally:
        x.close()


@app.post("/api/exec/flatten")
def exec_flatten():
    from bot import executor
    if config.CRYPTO:
        return JSONResponse({"error": "live execution is memecoin-only"}, status_code=404)
    executor.request_flatten("dashboard flatten button")
    return {"flatten_pending": True}


# ---------------- graduation pipeline (memecoins, paper only) ----------------
def _grad(fn, *a):
    from bot import pipeline
    if config.CRYPTO:
        return JSONResponse({"error": "the graduation pipeline is memecoin-only"}, status_code=404)
    c = conn._c()  # this thread's connection: db.connect() re-ran every schema migration (a write) on each request
    try:
        pipeline.ensure(c)
        out = getattr(pipeline, fn)(c, *a)
        c.commit()
        return out
    except ValueError as e:
        c.rollback()
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception:
        c.rollback()
        raise


@app.get("/api/grad/newbies")
def grad_newbies():
    return _grad("view_newbies")


@app.get("/api/grad/candidates")
def grad_candidates():
    return _grad("view_candidates")


@app.get("/api/grad/research")
def grad_research():
    return _grad("view_research")


@app.get("/api/grad/ladder")
def grad_ladder():
    return _grad("view_ladder")


@app.post("/api/grad/tolab")
async def grad_tolab(request: Request):
    """Owner moves a candidate into a lab slot now (skips the automatic bar). Must carry confirm=true."""
    sid, b = await _grad_id(request)
    if sid is None:
        return JSONResponse({"error": "missing strategy id"}, status_code=400)
    if b.get("confirm") is not True:
        return JSONResponse({"error": "confirm it first"}, status_code=400)

    return await run_in_threadpool(_grad, "owner_to_lab", sid)


async def _grad_id(request):
    b = await _body(request)
    try:
        return int(b.get("id")), b
    except (TypeError, ValueError):
        return None, b


@app.post("/api/grad/promote")
async def grad_promote(request: Request):
    sid, _ = await _grad_id(request)
    if sid is None:
        return JSONResponse({"error": "missing strategy id"}, status_code=400)
    return await run_in_threadpool(_grad, "promote", sid)


@app.post("/api/grad/drop")
async def grad_drop(request: Request):
    """Permanent (blacklisted). The page asks for confirmation; the request must carry confirm=true too."""
    sid, b = await _grad_id(request)
    if sid is None:
        return JSONResponse({"error": "missing strategy id"}, status_code=400)
    if b.get("confirm") is not True:
        return JSONResponse({"error": "dropping is permanent: confirm it first"}, status_code=400)
    return await run_in_threadpool(_grad, "drop", sid)


@app.post("/api/grad/retire")
async def grad_retire(request: Request):
    sid, b = await _grad_id(request)
    if sid is None:
        return JSONResponse({"error": "missing strategy id"}, status_code=400)
    if b.get("confirm") is not True:
        return JSONResponse({"error": "confirm retiring first"}, status_code=400)
    return await run_in_threadpool(_grad, "retire", sid)


def main():
    import uvicorn
    print("Dashboard: http://127.0.0.1:8050")
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")


# ---------------- sound cues ----------------
import re as _re

_CUE_BUY = _re.compile(r"Paper (?:BUY|SHORT) ([\d.]+) \w+ of (.+?) \((\S+?)[,)]")
_CUE_SELL = _re.compile(r"Paper (?:SELL|COVER) (.+?) \((.+?)\) ([+-][\d.]+) \w+ ([+-][\d.]+)%(?: · (\S+))?")
BIG_WIN = 0.5  # +50% or better on one trade


def classify_cue(stage, kind, msg):
    """One event row -> a sound cue dict (or None). Kinds: buy, win, loss, bigwin, rug, graduated, awaiting."""
    if stage == "research" and kind == "learn":
        return {"kind": "model", "text": msg}
    if stage == "research" and kind == "graduate":
        if "graduated to Newbie" in msg:
            return {"kind": "graduated", "text": msg}
        if "awaiting your decision" in msg:
            return {"kind": "awaiting", "text": msg}
        return None
    if (stage, kind) in (("wallet", "open"), ("research", "pipeline")) and (m := _CUE_BUY.search(msg)):
        return {"kind": "buy", "desk": m.group(3), "text": f"BUY {m.group(2)} · {m.group(3)}"}
    if (stage, kind) in (("wallet", "close"), ("research", "pipeline")) and (m := _CUE_SELL.search(msg)):
        sym, reason, ret, desk = m.group(1), m.group(2), float(m.group(4)) / 100, m.group(5) or ""
        rug = reason.startswith("liquidity pulled") or reason.startswith("rug") or ret <= -0.9
        k = "rug" if rug else "bigwin" if ret >= BIG_WIN else "win" if ret > 0 else "loss"
        return {"kind": k, "desk": desk, "ret": ret, "text": f"SELL {sym} {100 * ret:+.1f}% · {desk} ({reason})"}
    return None


def _supervisor_cues(since):
    """Worker restarts / crash loops from the keeper's log, newer than since (epoch seconds)."""
    out, path = [], Path(__file__).resolve().parent.parent / "logs" / "supervisor.log"
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 20000))
            lines = f.read().decode("utf-8", "replace").splitlines()[1:]
    except OSError:
        return out
    for ln in lines:
        if "was not running" not in ln and "keeps dying" not in ln:
            continue
        try:
            ts = time.mktime(time.strptime(ln[:19], "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            continue
        if ts > since:
            out.append({"kind": "crash", "ts": ts, "text": ln[20:].replace("supervisor WARNING ", "").replace("supervisor ERROR ", "")})
    return out


@app.get("/api/cues")
def cues(after: int = -1, sv: float = -1):
    """New sound-cue events since the client's cursor. A fresh page (after<0) gets only the cursor, so nothing replays."""
    last = conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
    now = time.time()
    if after < 0 or sv < 0:
        return {"cursor": last, "sv": now, "cues": []}
    rows = conn.execute("SELECT id, ts, stage, kind, message FROM events WHERE id > ? AND stage IN ('wallet','research') "
                        "AND kind IN ('open','close','graduate','pipeline','learn') ORDER BY id LIMIT 200", (after,)).fetchall()
    out = []
    for r in rows:
        c = classify_cue(r["stage"], r["kind"], r["message"] or "")
        if c:
            out.append(dict(c, id=r["id"], ts=r["ts"]))
    crashes = _supervisor_cues(sv)
    out += crashes
    return {"cursor": max([last] + [r["id"] for r in rows]), "sv": max([sv] + [c["ts"] for c in crashes]), "cues": out}


@app.get("/api/selflearn")
def selflearn():
    """Self-learning loop (bot/learner.py): models, bandit allocation, calibration history, what it learned."""
    from bot import learner
    c = conn._c()
    learner.ensure(c)
    c.commit()
    models = [dict(r) for r in c.execute("SELECT id, ts, n_train, n_val, rug_rate, logloss, auc, prev_logloss, ret_corr, "
                                         "promoted, note, model FROM learn_models ORDER BY id DESC LIMIT 20")]
    active = learner.active_model()
    top, calib = [], []
    for m in models:
        mm = json.loads(m.pop("model") or "{}")
        if active and m["id"] == active.get("version"):
            top = sorted(({"feature": k, "weight": round(w, 3)} for k, w in zip(mm.get("feats", []), mm.get("w", []))),
                         key=lambda d: -abs(d["weight"]))
    if active:  # calibration on the newest held-out samples: predicted vs actual rug rate per score band
        cutoff = models[0]["ts"] if models else time.time()
        rows = [(json.loads(r[0]), r[1]) for r in c.execute(
            "SELECT feats, rug FROM learn_samples WHERE src != 'tracker' ORDER BY ts DESC LIMIT 800")]
        bands = [(0, .1), (.1, .2), (.2, .3), (.3, .5), (.5, 1.01)]
        acc = {b: [0, 0, 0.0] for b in bands}
        for f, rug in rows:
            p = learner.predict(active, f)
            for b in bands:
                if b[0] <= p < b[1]:
                    acc[b][0] += 1; acc[b][1] += rug; acc[b][2] += p
        calib = [{"band": f"{int(100 * b[0])}-{min(100, int(100 * b[1]))}%", "n": v[0],
                  "predicted": round(v[2] / v[0], 3) if v[0] else None, "actual": round(v[1] / v[0], 3) if v[0] else None}
                 for b, v in acc.items()]
    arms = [dict(r) for r in c.execute("SELECT arm, kind, a, b, n, last_reward, ts FROM learn_arms ORDER BY kind, arm")]
    for a in arms:
        a["mean"] = round(a["a"] / (a["a"] + a["b"]), 3)
    return {
        "active": {k: active.get(k) for k in ("version", "ts", "logloss", "auc")} if active else None,
        "models": models, "top_features": top, "calibration": calib,
        "allocation": learner.allocation(c), "arms": arms,
        "samples": dict(zip(("n", "rugs"), c.execute("SELECT COUNT(*), SUM(rug) FROM learn_samples").fetchone())),
        "by_src": {r[0]: {"n": r[1], "rugs": r[2]} for r in
                   c.execute("SELECT src, COUNT(*), SUM(rug) FROM learn_samples GROUP BY src")},
        "meta_rug": (json.loads((c.execute("SELECT value FROM kv WHERE key='meta_brain'").fetchone() or ["{}"])[0]) or {}).get("rug"),
        "charges": [dict(r) for r in c.execute("SELECT ts, gap, hidden_rug, n FROM learn_calib ORDER BY ts DESC LIMIT 60")],
        "log": [dict(r) for r in c.execute("SELECT ts, text FROM learn_log ORDER BY id DESC LIMIT 40")],
        "retrain_min": learner.RETRAIN_MIN,
    }


# ---------------- control centre (paper only) ----------------
import subprocess as _sp
from fastapi import Body as _Body

_CTRL = {"ts": 0.0, "v": None}
_SV_WORKERS = ["collector", "rescreen", "trader", "optimizer", "research", "tracker", "smartmoney", "timemachine",
               "alerts", "backfill", "rugwatch", "executor", "pipeline"]


def _procs():
    """{module: (pid, rss_mb, cpu, etime)} for memecoin-mode Quantling processes (one ps call)."""
    out = {}
    try:
        txt = _sp.run(["ps", "axeww", "-o", "pid=,rss=,%cpu=,etime=,command="], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return out
    for ln in txt.splitlines():
        parts = ln.split(None, 4)
        if len(parts) < 5 or " -m " not in parts[4] or "BOT_MARKET=crypto" in parts[4] or "demo.db" in parts[4]:
            continue
        mod = parts[4].split(" -m ", 1)[1].split()[0]
        if mod.startswith("bot.") or mod == "dashboard.app":
            out[mod] = (int(parts[0]), round(int(parts[1]) / 1024), float(parts[2]), parts[3])
    return out


def _mem():
    try:
        lvl = int(_sp.run(["sysctl", "-n", "kern.memorystatus_level"], capture_output=True, text=True, timeout=3).stdout.strip())
    except Exception:
        lvl = None
    try:
        sw = _sp.run(["sysctl", "-n", "vm.swapusage"], capture_output=True, text=True, timeout=3).stdout
        used = float(sw.split("used = ")[1].split("M")[0])
    except Exception:
        used = None
    return {"free_pct": lvl, "swap_used_mb": used}


def _last_restarts():
    out, path = {}, Path(__file__).resolve().parent.parent / "logs" / "supervisor.log"
    try:
        with open(path, "rb") as f:
            f.seek(0, 2); f.seek(max(0, f.tell() - 30000))
            for ln in f.read().decode("utf-8", "replace").splitlines()[1:]:
                if "was not running" in ln and "memecoin " in ln:
                    mod = ln.split("memecoin ", 1)[1].split()[0]
                    out[mod] = ln[:19]
    except OSError:
        pass
    return out


def _control_view():
    from bot import control, learner, pipeline
    c = conn._c()
    now = time.time()
    learner.ensure(c); pipeline.ensure(c); c.commit()
    procs, restarts = _procs(), _last_restarts()
    beats = {r[0]: {"ts": r[1], "status": r[2], "detail": r[3]} for r in c.execute("SELECT stage, ts, status, detail FROM heartbeat")}
    workers = []
    for w in _SV_WORKERS + ["dashboard"]:
        mod = "dashboard.app" if w == "dashboard" else "bot." + w
        p = procs.get(mod)
        b = beats.get(w) or {}
        workers.append({"name": w, "up": bool(p), "pid": p and p[0], "rss_mb": p and p[1], "cpu": p and p[2], "uptime": p and p[3],
                        "beat_age": round(now - b["ts"]) if b.get("ts") else None, "status": b.get("status"),
                        "detail": b.get("detail"), "last_restart": restarts.get(mod),
                        "restartable": w in control.RESTARTABLE})
    s = summary()
    strat = s["strategies"]
    day = {r[0]: (r[1] or 0, r[2]) for r in c.execute(
        "SELECT strategy, SUM(pnl_sol), COUNT(*) FROM trades WHERE status='closed' AND exit_ts > ? GROUP BY strategy", (now - 86400,))}
    ctl = control.get(c, ttl=0)
    desks = sorted(({"desk": x["strategy"], "equity": x["equity"], "pnl": x["pnl"], "trades": x["closed"], "win": x["win_rate"],
                     "open": x["open"], "pnl24": day.get(x["strategy"], (0, 0))[0], "n24": day.get(x["strategy"], (0, 0))[1],
                     "paused": control.paused(c, x["strategy"])} for x in strat), key=lambda d: -(d["pnl"] or 0))
    # equity curve: realized P/L over the last 24 h, 48 points
    rows = c.execute("SELECT exit_ts, pnl_sol FROM trades WHERE status='closed' AND exit_ts > ? ORDER BY exit_ts", (now - 86400,)).fetchall()
    base = s["total_equity"] - s["unrealized"] - sum(r[1] or 0 for r in rows)
    curve, acc, i = [], base, 0
    for k in range(49):
        t = now - 86400 + k * 1800
        while i < len(rows) and rows[i][0] <= t:
            acc += rows[i][1] or 0; i += 1
        curve.append(round(acc, 4))
    # pipeline funnel (24 h)
    pr = c.execute("SELECT COUNT(*), SUM(passed), SUM(graduated) FROM pipeline_research WHERE ts > ?", (now - 86400,)).fetchone()
    near = sum(1 for r in c.execute("SELECT failed FROM pipeline_research WHERE ts > ? AND passed=0", (now - 86400,))
               if len([x for x in (r[0] or "").split(", ") if x]) <= 2)
    tested = c.execute("SELECT COALESCE(SUM(tested),0) FROM research_runs WHERE ts > ?", (now - 86400,)).fetchone()[0]
    stages = dict(c.execute("SELECT stage, COUNT(*) FROM pipeline_strategies GROUP BY stage").fetchall())
    nb = grad_newbies()
    awaiting = [n for n in (nb.get("newbies") if isinstance(nb, dict) else []) or [] if n.get("stage") == "awaiting"]
    last_run = c.execute("SELECT MAX(ts) FROM research_runs").fetchone()[0]
    # learning
    am = learner.active_model()
    models = [dict(r) for r in c.execute("SELECT id, ts, logloss, auc, promoted FROM learn_models ORDER BY id DESC LIMIT 12")][::-1]
    top = sorted(zip(am["feats"], am["w"]), key=lambda t: -abs(t[1]))[:4] if am else []
    # market pulse
    m = {
        "new_tokens_h": c.execute("SELECT COUNT(*) FROM tokens WHERE first_seen > ?", (now - 3600,)).fetchone()[0],
        "rugs_h": c.execute("SELECT COUNT(*) FROM events WHERE stage='tracker' AND kind='rugged' AND ts > ?", (now - 3600,)).fetchone()[0],
        "mooned_h": c.execute("SELECT COUNT(*) FROM events WHERE stage='tracker' AND kind='mooned' AND ts > ?", (now - 3600,)).fetchone()[0],
        "snaps_5m": c.execute("SELECT COUNT(*) FROM snapshots WHERE ts > ?", (now - 300,)).fetchone()[0],
    }
    m["pulse"] = [c.execute("SELECT COUNT(*) FROM tokens WHERE first_seen > ? AND first_seen <= ?", (now - 21600 + k * 900, now - 21600 + (k + 1) * 900)).fetchone()[0]
                  for k in range(24)]
    eet_h = (time.gmtime(now).tm_hour + 2) % 24
    opens = [dict(r) for r in c.execute("SELECT strategy AS desk, symbol, entry_ts, size_sol, last_price, entry_price FROM trades WHERE status='open'")]
    opens += [dict(r) for r in c.execute("SELECT desk, symbol, entry_ts, size_sol, last_price, entry_price FROM pipeline_trades WHERE status='open'")]
    feed = []
    for r in c.execute("SELECT id, ts, stage, kind, message FROM events WHERE stage IN ('wallet','research','control') "
                       "AND kind IN ('open','close','graduate','pipeline','learn','pause_desk','resume_desk','pause_all','resume_all',"
                       "'research_now','retrain_model','restart_worker') ORDER BY id DESC LIMIT 14"):
        cue = classify_cue(r["stage"], r["kind"], r["message"] or "")
        feed.append({"ts": r["ts"], "kind": (cue or {}).get("kind") or r["kind"], "text": r["message"]})
    return {
        "now": now, "paper_only": True, "risk_per_trade": config.RISK_PER_TRADE, "stake_sol": config.STAKE_SOL, "eet_hour": eet_h, "rug_peak": 19 <= eet_h < 22,
        "memory": _mem(), "workers": workers,
        "equity": {"total": s["total_equity"], "start": s["total_start"], "realized": s["realized"], "unrealized": s["unrealized"],
                   "curve": curve, "sol_usd": s["sol_usd"]},
        "desks": desks, "control": {"pause_all": bool(ctl.get("pause_all")), "paused_desks": ctl.get("paused_desks") or [],
                                    "research_now": ctl.get("research_now")},
        "funnel": {"tested": tested, "checked": pr[0] or 0, "near": near, "passed": pr[1] or 0, "graduated": pr[2] or 0,
                   "newbies": stages.get("newbie", 0) + stages.get("awaiting", 0), "awaiting": len(awaiting),
                   "candidates": stages.get("candidate", 0)},
        "awaiting": [{"id": n["id"], "summary": n.get("summary"), "pnl": n.get("pnl"), "trades": n.get("trades")} for n in awaiting],
        "research": {"last": last_run, "next": (last_run or now) + config.RESEARCH_EVERY_MIN * 60,
                     "status": (beats.get("research") or {}).get("detail")},
        "learning": {"version": am and am.get("version"), "auc": am and am.get("auc"), "logloss": am and am.get("logloss"),
                     "trend": models, "top": [{"feature": k, "weight": round(w, 2)} for k, w in top],
                     "allocation": learner.allocation(c)},
        "market": m, "open": opens, "feed": feed,
    }


@app.get("/api/control")
def control_view():
    """Everything the control centre shows, in one call (cached 4 s: several tabs/phones polling cost one build)."""
    if config.CRYPTO:
        return JSONResponse({"error": "the control centre is memecoin-only"}, status_code=404)
    if time.time() - _CTRL["ts"] > 4 or _CTRL["v"] is None:
        _CTRL["v"], _CTRL["ts"] = _control_view(), time.time()
    return _CTRL["v"]


def _control_action(body):
    from bot import control, learner
    action, target = (body or {}).get("action"), (body or {}).get("target")
    err = control.validate(action, target)
    if err:
        return JSONResponse({"error": err}, status_code=400)
    if not (body or {}).get("confirm"):
        return JSONResponse({"error": "confirm first"}, status_code=400)
    c = conn._c()
    out = {"ok": True, "action": action, "target": target}
    if action in ("pause_desk", "resume_desk", "pause_all", "resume_all", "research_now"):
        control.apply(c, action, target)
    elif action == "retrain_model":
        learner.ensure(c)
        learner.collect(c)
        r = learner.train(c, force=True)
        db.log_event(c, "control", action, f"Control centre: retrain model -> {('v%s ' % r['version'] + ('promoted' if r['promoted'] else 'kept on the shelf')) if r else 'not enough data'}")
        out["model"] = r
    elif action == "restart_worker":
        p = _procs().get("bot." + target)
        if p:
            import os as _os, signal as _sig
            _os.kill(p[0], _sig.SIGTERM)  # the supervisor (keeper) starts it again within a minute
        db.log_event(c, "control", action, f"Control centre: restart {target}" + ("" if p else " (was not running: the keeper will start it)"))
        out["was_running"] = bool(p)
    c.commit()
    _CTRL["ts"] = 0
    return out


@app.post("/api/control/action")
async def control_action(body: dict = _Body(...)):
    if config.CRYPTO:
        return JSONResponse({"error": "the control centre is memecoin-only"}, status_code=404)
    return await run_in_threadpool(_control_action, body)


@app.get("/api/honest")
def honest_view():
    """Raw vs honest (after measured real-fill cost) paper P/L per desk, and the go/no-go bar (GO_NO_GO.md)."""
    from bot import honest
    if config.CRYPTO:
        return JSONResponse({"error": "memecoin-only"}, status_code=404)
    return honest.report(conn._c())


# ---------------- open positions (memecoins): every open paper position, with a manual Sell ----------------
_HCOST = {"ts": 0.0, "v": None}


def _positions():
    from bot import manual, strategies
    c = conn._c()
    now = time.time()
    modes = {}
    try:
        e = db.connect_exec(readonly=True)
        modes = {r[0]: r[1] for r in e.execute("SELECT strategy, mode FROM exec_modes")}
        e.close()
    except Exception:
        pass
    from bot import limits
    pend = {"trades": manual.pending(c, "trades", now), "pipeline_trades": manual.pending(c, "pipeline_trades", now)}
    waits = {"trades": limits.waiting(c, "trades"), "pipeline_trades": limits.waiting(c, "pipeline_trades")}

    def kind(desk):
        if desk.startswith("nb-"):
            return "newbie"
        if desk.startswith("pc-"):
            return "candidate"
        if desk.startswith("lab"):
            return "lab"
        return "copy" if desk == "copy" else "main"

    out = []
    srcs = [("trades", "SELECT id, strategy AS desk, mint, symbol, entry_ts, entry_price, size_sol, last_price, peak_price, "
                       "params, COALESCE(side, 'long') AS side FROM trades WHERE status='open'"),
            ("pipeline_trades", "SELECT id, desk, mint, symbol, entry_ts, entry_price, size_sol, last_price, peak_price, "
                                "params, 'long' AS side FROM pipeline_trades WHERE status='open'")]
    for table, sql in srcs:
        try:
            rs = c.execute(sql).fetchall()
        except Exception:
            rs = []
        for r in rs:
            p = json.loads(r["params"]) if r["params"] else {}
            ep, lp = r["entry_price"], r["last_price"] or r["entry_price"]
            ret = (lp / ep - 1) * (-1 if r["side"] == "short" else 1) if ep else None
            mode = "paper" if table == "pipeline_trades" else modes.get(r["desk"], "paper")
            try:
                max_hold = strategies.max_hold(p) if p else None
            except Exception:
                max_hold = None
            out.append({"table": table, "id": r["id"], "desk": r["desk"], "kind": kind(r["desk"]), "mode": mode,
                        "mint": r["mint"], "symbol": r["symbol"], "side": r["side"], "entry_ts": r["entry_ts"],
                        "held_min": (now - r["entry_ts"]) / 60, "max_hold_min": max_hold, "size_sol": r["size_sol"],
                        "entry_price": ep, "last_price": lp, "ret": ret,
                        "upnl_sol": r["size_sol"] * ret if ret is not None and r["size_sol"] else None,
                        "take_profit": p.get("take_profit"), "stop_loss": p.get("stop_loss"),
                        "sell_pending": r["id"] in pend[table], "sellable": mode != "live",
                        "sell_limit": (pend[table].get(r["id"]) or {}).get("limit"),
                        "limit_wait": waits[table].get(r["id"])})
    out.sort(key=lambda x: -x["entry_ts"])
    # realized P/L: closed trades on every desk (main, lab, copy, newbie, candidate), after fees
    lt = time.localtime(now)
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    closed = []
    for table, desk_col in (("trades", "strategy"), ("pipeline_trades", "desk")):
        try:
            closed += [dict(r, table=table) for r in c.execute(
                f"SELECT id, {desk_col} AS desk, mint, symbol, entry_ts, exit_ts, size_sol, pnl_sol, exit_reason "
                f"FROM {table} WHERE status='closed' AND exit_ts >= ?", (now - 7 * 86400,))]
        except Exception:
            pass

    from bot import honest
    if now - _HCOST["ts"] > 30 or _HCOST["v"] is None:  # the measured real-fill cost (same as /api/honest)
        _HCOST["v"], _HCOST["ts"] = honest.measured_cost(), now
    hc = _HCOST["v"]
    rate = hc["rate"]
    for x in out:
        x["honest_upnl_sol"] = (x["upnl_sol"] or 0) - rate * (x["size_sol"] or 0) if x["upnl_sol"] is not None else None

    def summ(rows):
        pnl = sum(r["pnl_sol"] or 0 for r in rows)
        return {"n": len(rows), "pnl": pnl, "honest": pnl - rate * sum(r["size_sol"] or 0 for r in rows),
                "wins": sum(1 for r in rows if (r["pnl_sol"] or 0) > 0)}
    realized = {"today": summ([r for r in closed if r["exit_ts"] >= midnight]),
                "h24": summ([r for r in closed if r["exit_ts"] >= now - 86400]),
                "manual_today": summ([r for r in closed if r["exit_ts"] >= midnight
                                      and (r["exit_reason"] or "").startswith("manual")])}
    allt = staked = 0.0
    n_all = 0
    for sql in ("SELECT COALESCE(SUM(pnl_sol), 0), COALESCE(SUM(size_sol), 0), COUNT(*) FROM trades WHERE status='closed'",
                "SELECT COALESCE(SUM(pnl_sol), 0), COALESCE(SUM(size_sol), 0), COUNT(*) FROM pipeline_trades WHERE status='closed'"):
        try:
            a, b, k = c.execute(sql).fetchone()
            allt, staked, n_all = allt + a, staked + b, n_all + k
        except Exception:
            pass
    try:
        hon_all = honest.report(c)["total_honest"]
    except Exception:
        hon_all = None
    # percentages are of the money staked (sum of every closed trade's size): what each SOL put to work returned
    realized["all"] = {"pnl": allt, "honest": hon_all, "staked": staked, "n_all": n_all,
                       "pct": allt / staked if staked else None,
                       "honest_pct": hon_all / staked if staked and hon_all is not None else None}
    realized["cost"] = {"rate": rate, "source": hc["source"], "quotes": hc["n_buy"] + hc["n_sell"],
                        "typical_rate": hc.get("typical_rate")}
    recent = sorted(closed, key=lambda r: -r["exit_ts"])[:25]
    for r in recent:
        r["ret"] = r["pnl_sol"] / r["size_sol"] if r["size_sol"] else None
        r["honest_sol"] = (r["pnl_sol"] or 0) - rate * (r["size_sol"] or 0)
    return {"ts": now, "positions": out, "n": len(out), "realized": realized, "recent": recent,
            "honest_upnl_sol": sum(x["honest_upnl_sol"] or 0 for x in out),
            "limit_sells": {"on": bool(config.SELL_LIMIT), "slip": config.SELL_LIMIT_SLIP,
                            "fallback_s": config.SELL_LIMIT_FALLBACK_S},
            "exposure_sol": sum(x["size_sol"] or 0 for x in out),
            "upnl_sol": sum(x["upnl_sol"] or 0 for x in out)}


@app.get("/api/positions")
def positions_view():
    if config.CRYPTO:
        return JSONResponse({"error": "memecoin-only"}, status_code=404)
    return _positions()


def _position_sell(body):
    from bot import manual
    body = body or {}
    if not body.get("confirm"):
        return JSONResponse({"error": "confirm first"}, status_code=400)
    c = conn._c()
    try:
        lim = body.get("limit")
        out = manual.request(c, body.get("table"), body.get("id"), limit=float(lim) if lim not in (None, "") else None)
    except (ValueError, TypeError) as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    c.commit()
    return out


@app.post("/api/positions/sell")
async def positions_sell(body: dict = _Body(...)):
    if config.CRYPTO:
        return JSONResponse({"error": "memecoin-only"}, status_code=404)
    return await run_in_threadpool(_position_sell, body)


if __name__ == "__main__":
    main()
