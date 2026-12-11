"""Manual sells from the dashboard's Open positions tab (paper and dryrun only).

The dashboard never closes a trade itself. It leaves a request in kv (one key per position, so the dashboard and the
workers never overwrite each other's writes). The worker that owns the position closes it through its normal exit
path, with the reason "manual sell":
  trades           -> bot.trader (main desks, lab desks, copy). A desk in dryrun then gets its real sell quote from the
                      executor, exactly as for any other paper exit.
  pipeline_trades  -> bot.pipeline (newbie nb-* and candidate pc-* desks, always paper).
Desks in live mode are refused: real coins are sold from the executor, by the owner.
"""
import json
import time

from . import db

PREFIX = "manual_sell:"
TABLES = {"trades": "trader", "pipeline_trades": "pipeline"}
REASON = "manual sell"
STALE_S = 3600  # a request nobody acted on for an hour is dropped (the position closed some other way)


def _key(table, tid):
    return f"{PREFIX}{table}:{int(tid)}"


def live_desks(conn):
    """Desks the executor trades for real right now (exec_modes lives in exec.db; empty if it can't be read)."""
    try:
        e = db.connect_exec(readonly=True)
        try:
            return {r[0] for r in e.execute("SELECT strategy FROM exec_modes WHERE mode='live'")}
        finally:
            e.close()
    except Exception:
        return set()


def request(conn, table, tid, now=None, limit=None):
    """Ask the owning worker to sell one open position. -> dict for the dashboard. Raises ValueError when refused."""
    now = now or time.time()
    if table not in TABLES:
        raise ValueError(f"unknown position table '{table}'")
    desk_col = "strategy" if table == "trades" else "desk"
    r = conn.execute(f"SELECT id, {desk_col} AS desk, symbol, mint, status FROM {table} WHERE id=?", (int(tid),)).fetchone()
    if not r:
        raise ValueError(f"position {tid} not found")
    if r["status"] != "open":
        raise ValueError(f"position {tid} is already {r['status']}")
    if table == "trades" and r["desk"] in live_desks(conn):
        raise ValueError(f"{r['desk']} trades live: real positions are sold from the executor, not from here")
    if limit is not None:
        limit = float(limit)
        if not limit > 0:
            raise ValueError("the limit price must be above 0")
    conn.execute("INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (_key(table, tid), json.dumps({"ts": now, "limit": limit})))
    lim = f" at a limit of {limit:.4g} or better" if limit else ""
    db.log_event(conn, "control", "manual", f"Manual sell requested{lim}: {r['symbol'] or r['mint'][:6]} on {r['desk']} "
                                            f"(the {TABLES[table]} sells it on its next check)", r["mint"])
    return {"ok": True, "table": table, "id": int(tid), "desk": r["desk"], "symbol": r["symbol"], "worker": TABLES[table],
            "limit": limit}


def pending(conn, table, now=None):
    """{trade id: {"ts", "limit"}} of the sells waiting for this table's worker. Drops stale requests."""
    now = now or time.time()
    out = {}
    for k, v in conn.execute("SELECT key, value FROM kv WHERE key LIKE ?", (f"{PREFIX}{table}:%",)).fetchall():
        try:
            tid = int(k.rsplit(":", 1)[1])
            d = json.loads(v)
            d = d if isinstance(d, dict) else {"ts": float(d), "limit": None}
            ts = float(d["ts"])
        except (ValueError, TypeError, KeyError):
            continue
        if now - ts > STALE_S:
            conn.execute("DELETE FROM kv WHERE key=?", (k,))
            continue
        out[tid] = {"ts": ts, "limit": d.get("limit")}
    return out


def done(conn, table, tid):
    conn.execute("DELETE FROM kv WHERE key=?", (_key(table, tid),))


def sweep(conn, table):
    """Remove requests whose position is no longer open (closed by its own exit before the worker got to it)."""
    for tid in pending(conn, table):
        r = conn.execute(f"SELECT status FROM {table} WHERE id=?", (tid,)).fetchone()
        if not r or r[0] != "open":
            done(conn, table, tid)
