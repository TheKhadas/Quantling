"""Limit sells (paper). With SELL_LIMIT on, a sell only fills at or above its limit price:
  automatic exits  limit = the price when the exit triggered, minus SELL_LIMIT_SLIP. If the real fill (Jupiter quote,
                   or the model fill) is worse, the position waits and retries; after SELL_LIMIT_FALLBACK_S unfilled it
                   sells at market (0 = never: strict), so a drained pool can't trap a position forever.
  manual sells     market sells (no limit). A limit can still be passed in code: then no market fallback.
Waiting sells are kept in kv 'limit_wait:<table>:<id>' (shown on the Open positions tab)."""
import json
import time

from . import config

PREFIX = "limit_wait:"


def _key(table, tid):
    return f"{PREFIX}{table}:{int(tid)}"


def get(conn, table, tid):
    r = conn.execute("SELECT value FROM kv WHERE key=?", (_key(table, tid),)).fetchone()
    try:
        return json.loads(r[0]) if r and r[0] else None
    except ValueError:
        return None


def clear(conn, table, tid):
    conn.execute("DELETE FROM kv WHERE key=?", (_key(table, tid),))


def waiting(conn, table):
    """{trade id: wait info} for the Open positions tab."""
    out = {}
    for k, v in conn.execute("SELECT key, value FROM kv WHERE key LIKE ?", (f"{PREFIX}{table}:%",)).fetchall():
        try:
            out[int(k.rsplit(":", 1)[1])] = json.loads(v)
        except (ValueError, TypeError):
            pass
    return out


def check(conn, table, tid, fill, price, reason, now=None, limit=None):
    """May this sell fill now? fill: what selling would really give, per coin; price: the market price when the
    exit triggered; limit: a manual limit price (else price * (1 - SELL_LIMIT_SLIP)). -> (ok, reason)."""
    if reason.startswith("manual sell") and limit is None:
        return True, reason  # manual sells are market sells (owner's call, 2026-12-11)
    if not config.SELL_LIMIT or (limit is None and reason.startswith("liquidity pulled") and not fill):
        return True, reason  # an emptied pool sells for nothing however long it waits
    now = now or time.time()
    manual = limit is not None
    limit = limit if manual else (price or 0) * (1 - config.SELL_LIMIT_SLIP)
    w = get(conn, table, tid) or {}
    if fill is not None and fill >= limit:
        clear(conn, table, tid)
        return True, reason + (f" (limit {limit:.4g} filled)" if manual else "")
    since = w.get("since", now) if w.get("reason") == reason or not manual else now
    if not manual and config.SELL_LIMIT_FALLBACK_S and now - since >= config.SELL_LIMIT_FALLBACK_S:
        clear(conn, table, tid)
        return True, f"{reason} (limit unfilled {config.SELL_LIMIT_FALLBACK_S:g}s: market)"
    conn.execute("INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (_key(table, tid), json.dumps({"since": since, "last": now, "reason": reason, "limit": limit,
                                                "fill": fill, "manual": manual})))
    return False, reason


def sweep(conn, table, now=None, idle_s=300):
    """Drop waits for closed positions, and automatic waits whose exit stopped firing (price came back)."""
    now = now or time.time()
    for tid, w in waiting(conn, table).items():
        r = conn.execute(f"SELECT status FROM {table} WHERE id=?", (tid,)).fetchone()
        if not r or r[0] != "open" or now - (w.get("last") or 0) > idle_s:
            clear(conn, table, tid)
