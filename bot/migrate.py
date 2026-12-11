"""Migrating: which desks may trade real SOL (memecoins only).

A desk may go live only when its Leaderboard readiness score is at least MIGRATE_MIN_SCORE, and only from an explicit
Activate (the dashboard's Migrating tab, or `python -m bot.executor --set NAME live`, both of which make you type the
desk's name). Withdraw puts it back to dryrun: no new live buys, while its open live positions keep being managed and
sold by the normal exits; "withdraw and sell now" also sells that desk's live positions straight away (and only that
desk's). A live desk whose score falls under MIGRATE_WITHDRAW_SCORE is withdrawn automatically.

The live limits stay shared by every live desk together (bot/live.py: per-buy size, open positions, daily loss, hard
stop, fee reserve). Every activate/withdraw is written to kv 'migrate_log' and pushed to the phone by the executor.
"""
import json
import sqlite3
import time

from . import config, db

SCORE_FN = None  # tests: a function returning {desk: {"score", ...}}
_cache = {"ts": 0.0, "rows": None}
LOG_KEY = "migrate_log"
SELL_KEY = "live_sell_desks"  # {desk: {"ts", "why"}}: sell that desk's live positions now


def _kv(conn, key, default=None):
    r = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return json.loads(r[0]) if r and r[0] else default


def _set_kv(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES (?, ?)", (key, json.dumps(value)))


def board(bconn=None, max_age=30.0):
    """{desk: leaderboard row} for every desk, all-time. Read from bot.db on its own read-only connection (the executor's
    connection has its own kv table, which would hide bot.db's), cached for max_age seconds."""
    if SCORE_FN is not None:
        return SCORE_FN()
    if bconn is None and _cache["rows"] is not None and time.time() - _cache["ts"] < max_age:
        return _cache["rows"]
    from . import leaderboard
    own = bconn or sqlite3.connect(f"file:{db.DB_PATH}?mode=ro", uri=True, timeout=10)
    own.row_factory = sqlite3.Row
    try:
        rows = {r["name"]: r for r in leaderboard.build(own, "all")}
    finally:
        if bconn is None:
            own.close()
    if bconn is None:
        _cache.update(ts=time.time(), rows=rows)
    return rows


def score(name, rows=None):
    r = (rows if rows is not None else board()).get(name)
    if not r:
        return None
    return (r.get("ready") or {}).get("score") if "ready" in r else r.get("score")


def _gate_reasons(xconn, name, rows=None, now=None):
    """Why this desk may not be switched to live right now ([] = it may)."""
    from . import executor, live
    now = now or time.time()
    out = []
    if config.CRYPTO:
        return ["live trading is memecoin-only"]
    s = score(name, rows)
    if s is None:
        out.append(f"{name} has no readiness score")
    elif s < config.MIGRATE_MIN_SCORE:
        out.append(f"{name} scores {s}, under the {config.MIGRATE_MIN_SCORE} needed to go live")
    if executor.kill_path().exists():
        out.append("the kill switch is on")
    hs = live.hard_stop(xconn)
    if hs:
        out.append(f"the live hard stop is latched ({hs.get('why')}); re-arm it first")
    st = _kv(xconn, "live_state", None) or {}
    if not st or now - (st.get("ts") or 0) > 180:
        out.append("wallet balance unknown (the executor has not reported it in the last 3 minutes)")
    elif st.get("value") is None:
        out.append("wallet balance unknown (RPC)")
    elif st["value"] < config.LIVE_HARD_STOP_WALLET_SOL:
        out.append(f"wallet value {st['value']:.4f} SOL is under the {config.LIVE_HARD_STOP_WALLET_SOL:g} SOL hard stop")
    return out


def log(xconn, action, name, why, score_now=None, now=None):
    """Append to the activate/withdraw log; the executor pushes unsent entries to the phone."""
    now = now or time.time()
    lg = _kv(xconn, LOG_KEY, []) or []
    lg.append({"ts": now, "action": action, "desk": name, "why": why, "score": score_now, "sent": False})
    _set_kv(xconn, LOG_KEY, lg[-100:])
    from . import executor
    executor._event(xconn, "executor", "migrate", f"{action.upper()} {name}: {why}")


def activate(xconn, name, typed, by="dashboard", rows=None, now=None):
    """Switch a desk to live (real SOL). Raises ValueError with the reasons when it may not."""
    from . import executor, pipeline
    if pipeline.is_pipeline_desk(name):  # graduation-pipeline desks are paper only, always
        raise ValueError(f"{name} is a graduation-pipeline desk: paper only, it can never go live")
    if (typed or "").strip() != name:
        raise ValueError(f"type the strategy name exactly ({name}) to confirm")
    if executor.mode_of(xconn, name) == "live":
        raise ValueError(f"{name} is already live")
    why = _gate_reasons(xconn, name, rows, now)
    if why:
        raise ValueError("; ".join(why))
    s = score(name, rows)
    executor.set_mode(xconn, name, "live", note=f"activated from the {by}, score {s}", rows=rows)
    log(xconn, "activate", name, f"deployed to live from the {by} (score {s})", s, now)
    xconn.commit()
    return {"desk": name, "mode": "live", "score": s}


def withdraw(xconn, name, sell_now=False, why=None, action="withdraw", now=None, rows=None):
    """Back to dryrun: no new live buys. Open live positions keep their normal exits; sell_now sells this desk's now."""
    from . import executor, live
    now = now or time.time()
    was = executor.mode_of(xconn, name)
    held = [p for p in live.positions(xconn) if p["strategy"] == name]
    if was != "live" and not (sell_now and held):
        raise ValueError(f"{name} is not live")
    if was == "live":
        executor.set_mode(xconn, name, "dryrun", note=why or "withdrawn")
    if sell_now and held:
        sd = _kv(xconn, SELL_KEY, {}) or {}
        sd[name] = {"ts": now, "why": why or "withdrawn: sell now"}
        _set_kv(xconn, SELL_KEY, sd)
    s = score(name, rows) if rows is not None or SCORE_FN is not None else None
    text = (why or "withdrawn by hand") + (f"; selling its {len(held)} live position(s) now" if sell_now and held else
                                            f"; its {len(held)} open live position(s) exit normally" if held else "")
    log(xconn, action, name, text, s, now)
    xconn.commit()
    return {"desk": name, "mode": "dryrun", "selling": len(held) if sell_now else 0, "held": len(held)}


def auto_withdraw(xconn, rows=None, now=None):
    """Withdraw every live desk whose score fell under MIGRATE_WITHDRAW_SCORE. -> [desk, ...]"""
    from . import executor
    rows = rows if rows is not None else board()
    out = []
    for name, m in executor.modes(xconn).items():
        if m["mode"] != "live":
            continue
        s = score(name, rows)
        if s is None or s < config.MIGRATE_WITHDRAW_SCORE:
            withdraw(xconn, name, why=f"auto-withdrawn: score {s} fell under {config.MIGRATE_WITHDRAW_SCORE}",
                     action="auto-withdraw", now=now, rows=rows)
            out.append(name)
    return out


def flush_alerts(xconn):
    """Push unsent log entries to the phone (the executor calls this: it is the process allowed to notify)."""
    from . import live
    lg = _kv(xconn, LOG_KEY, []) or []
    todo = [e for e in lg if not e.get("sent")]
    for e in todo:
        title = {"activate": f"LIVE ON: {e['desk']}", "withdraw": f"Live off: {e['desk']}",
                 "auto-withdraw": f"Live auto-off: {e['desk']}"}.get(e["action"], f"Live {e['action']}: {e['desk']}")
        live.notify(title, e["why"], priority=5 if e["action"] != "withdraw" else 4, tags="rotating_light")
        e["sent"] = True
    if todo:
        _set_kv(xconn, LOG_KEY, lg)
    return len(todo)


def sell_desks(xconn):
    return _kv(xconn, SELL_KEY, {}) or {}


def clear_sold(xconn, name):
    sd = sell_desks(xconn)
    if name in sd:
        del sd[name]
        _set_kv(xconn, SELL_KEY, sd)


def view(xconn, rows=None, now=None):
    """Everything the Migrating tab shows."""
    from . import executor, live
    now = now or time.time()
    rows = rows if rows is not None else board()
    md = executor.modes(xconn)
    live_pnl = {r[0]: (r[1], r[2]) for r in xconn.execute(
        "SELECT strategy, SUM(pnl_sol), COUNT(*) FROM orders WHERE mode='live' AND side='sell' AND pnl_sol IS NOT NULL "
        "GROUP BY strategy")}
    gaps = {}
    for r in xconn.execute(
            "SELECT b.strategy, b.paper_trade_id, s.pnl_sol, s.size_sol FROM orders b JOIN orders s ON s.paper_trade_id="
            "b.paper_trade_id AND s.side='sell' AND s.mode='dryrun' AND s.state='dryrun_ok' WHERE b.side='buy' "
            "AND b.mode='dryrun' AND b.state='dryrun_ok'"):
        gaps.setdefault(r[0], []).append((r[1], r[2], r[3]))
    held = {}
    for p in live.positions(xconn):
        held[p["strategy"]] = held.get(p["strategy"], 0) + 1
    out = []
    for name, r in rows.items():
        s = score(name, rows)
        if s is None:
            continue
        gap = None
        g = gaps.get(name) or []
        diffs = []
        for tid, dpnl, size in g:
            t = xconn.execute("SELECT pnl_sol, size_sol FROM trades WHERE id=?", (tid,)).fetchone()
            if t and t[0] is not None and t[1] and size and dpnl is not None:
                diffs.append(dpnl / size - t[0] / t[1])
        if diffs:
            gap = {"mean": sum(diffs) / len(diffs), "n": len(diffs)}
        since = r.get("since")
        lp = live_pnl.get(name)
        out.append({"name": name, "score": s, "label": (r.get("ready") or {}).get("label"), "trades": r.get("n"),
                    "days": (now - since) / 86400 if since else None, "pnl": r.get("pnl"),
                    "real_pnl": (r.get("ready") or {}).get("real_pnl"), "gap": gap,
                    "mode": (md.get(name) or {}).get("mode", "paper"), "since_mode": (md.get(name) or {}).get("ts"),
                    "live_pnl": lp[0] if lp else None, "live_sells": lp[1] if lp else 0, "live_open": held.get(name, 0),
                    "selling_now": name in sell_desks(xconn)})
    out.sort(key=lambda x: (-x["score"], x["name"]))
    eligible = [x for x in out if x["score"] >= config.MIGRATE_MIN_SCORE]
    # a desk that is live but slipped under the bar stays listed (so it can be withdrawn by hand)
    eligible += [x for x in out if x["score"] < config.MIGRATE_MIN_SCORE and (x["mode"] == "live" or x["live_open"])]
    almost = [x for x in out if x["score"] < config.MIGRATE_MIN_SCORE and x not in eligible][:5]
    for x in eligible:
        x["blocked"] = _gate_reasons(xconn, x["name"], rows, now) if x["mode"] != "live" else []
    st = _kv(xconn, "live_state", None) or {}
    b = live.book(xconn, st.get("sol"), now)
    return {"min_score": config.MIGRATE_MIN_SCORE, "withdraw_score": config.MIGRATE_WITHDRAW_SCORE,
            "eligible": eligible, "almost": almost,
            "limits": {"per_buy": config.LIVE_TRADE_SOL, "max_open": config.LIVE_MAX_OPEN, "open": b["open"],
                       "daily_loss": config.LIVE_DAILY_LOSS_SOL, "day_pnl": b["day_pnl"],
                       "hard_stop": config.LIVE_HARD_STOP_WALLET_SOL, "fee_reserve": config.LIVE_FEE_RESERVE_SOL,
                       "wallet_sol": st.get("sol"), "wallet_value": st.get("value"), "wallet_ts": st.get("ts"),
                       "hard_stop_latched": bool(live.hard_stop(xconn))},
            "kill": executor.kill_path().exists(),
            "log": list(reversed((_kv(xconn, LOG_KEY, []) or [])[-15:]))}
