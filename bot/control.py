"""Control centre switches (paper only). Stored in kv 'control'; workers read them with a short cache.

What the dashboard may switch: pause/resume new paper entries for one desk or for all paper trading (exits always run,
so open paper positions still close), ask research to run now, retrain the rug model now, restart a worker.
Nothing here touches live trading, the executor's modes, the kill switch or wallets: those names are refused."""
import json
import time

from . import db

KEY = "control"
ACTIONS = {"pause_desk", "resume_desk", "pause_all", "resume_all", "research_now", "retrain_model", "restart_worker"}
RESTARTABLE = {"collector", "rescreen", "trader", "optimizer", "research", "tracker", "smartmoney", "timemachine",
               "alerts", "backfill", "rugwatch", "pipeline"}  # never the executor (it owns live/dryrun order routing)
FORBIDDEN = ("live", "kill", "wallet", "exec", "key", "withdraw", "transfer", "real")
_cache = {"ts": 0.0, "v": {}}


def get(conn, ttl=10.0):
    now = time.time()
    if now - _cache["ts"] > ttl:
        try:
            r = conn.execute("SELECT value FROM kv WHERE key=?", (KEY,)).fetchone()
            _cache["v"] = json.loads(r[0]) if r and r[0] else {}
        except Exception:
            _cache["v"] = {}
        _cache["ts"] = now
    return _cache["v"]


def paused(conn, desk):
    """True when new paper entries for this desk are switched off from the control centre."""
    c = get(conn)
    return bool(c.get("pause_all")) or desk in (c.get("paused_desks") or [])


def _save(conn, v):
    conn.execute("INSERT INTO kv(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (KEY, json.dumps(v)))
    _cache["ts"] = 0.0


def validate(action, target=None):
    """-> error text, or None if allowed. Paper-only: anything that smells of live trading is refused."""
    if action not in ACTIONS:
        return f"unknown action '{action}'"
    blob = f"{action} {target or ''}".lower()
    if any(w in blob for w in FORBIDDEN):
        return "refused: the control centre only operates the paper bot (no live trading, executor, kill switch or wallets)"
    if action in ("pause_desk", "resume_desk") and not target:
        return "which desk?"
    if action == "restart_worker" and target not in RESTARTABLE:
        return f"'{target}' can't be restarted from here"
    return None


def apply(conn, action, target=None, now=None):
    """Flag changes only (restart and retrain are done by the caller). Logs every action."""
    now = now or time.time()
    err = validate(action, target)
    if err:
        raise ValueError(err)
    v = dict(get(conn, ttl=0))
    pd = set(v.get("paused_desks") or [])
    if action == "pause_desk":
        pd.add(target)
    elif action == "resume_desk":
        pd.discard(target)
    elif action == "pause_all":
        v["pause_all"] = True
    elif action == "resume_all":
        v["pause_all"] = False
    elif action == "research_now":
        v["research_now"] = now
    v["paused_desks"] = sorted(pd)
    _save(conn, v)
    db.log_event(conn, "control", action, f"Control centre: {action.replace('_', ' ')}{' ' + target if target else ''}")
    return v
