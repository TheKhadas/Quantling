"""Shared test setup: a throwaway database (memecoin mode) created before any bot module is imported."""
import os
import tempfile
import time

_DIR = tempfile.mkdtemp(prefix="quantling-tests-")
os.environ["BOT_DB"] = os.path.join(_DIR, "test.db")
os.environ.pop("BOT_MARKET", None)
os.environ["MAX_HOLD_MIN_HARD"] = "0"
os.environ["CONC_CAPS"] = "0"  # tests/test_concentration.py covers the token / copycat caps
os.environ["SELL_LIMIT"] = "0"  # market sells, as the older tests expect; tests/test_manual.py tests limit sells  # older tests use long holds; tests/test_maxhold.py turns the cap on

from bot import db  # noqa: E402

TABLES = ("trades", "shadow_trades", "snapshots", "tokens", "rug_checks", "news", "news_impact", "news_learning",
          "signals", "signal_learning", "traders", "kv", "events", "desk_exits", "source_skill")


_conn = []


def fresh():
    """The (single) connection to the emptied test database, with every module cache reset. One connection for the
    whole run: a second one would wait on the first one's open write transaction."""
    if not _conn:
        _conn.append(db.connect())
    conn = _conn[0]
    conn.rollback()
    from bot import ev, exits, skeptic
    ev.ensure(conn)
    exits.ensure(conn)
    skeptic.ensure(conn)
    from bot import rugguard
    rugguard.ensure(conn)
    for t in TABLES:
        conn.execute(f"DELETE FROM {t}")
    conn.commit()
    ev._cache.update(ts=0.0, rows=[], ids=set(), mood=False, mood_ts=time.time())
    return conn


def add_trade(conn, desk, ret, entry_ts, mint="M", size=0.5, ev_val=None, dex="pumpswap", liq=60000.0):
    """A closed real trade with a snapshot (for its pool liquidity) and a token row (for its venue)."""
    conn.execute("INSERT OR IGNORE INTO tokens(mint, symbol, dex, pair_created_at, status) VALUES (?,?,?,?,?)",
                 (mint, mint[:4], dex, entry_ts - 600, "traded"))
    conn.execute("INSERT INTO snapshots(mint, ts, price_usd, liquidity_usd) VALUES (?,?,?,?)", (mint, entry_ts - 1, 1.0, liq))
    cur = conn.execute("INSERT INTO trades(strategy, mint, symbol, status, entry_ts, entry_price, size_sol, exit_ts, exit_price, "
                       "pnl_sol, exit_reason, ev) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                       (desk, mint, mint[:4], "closed", entry_ts, 1.0, size, entry_ts + 600, 1 + ret, ret * size, "test", ev_val))
    return cur.lastrowid


def add_shadow(conn, desk, ret, entry_ts, mint="S", blocked_by="exposure cap", ev_val=None, size=0.5):
    conn.execute("INSERT INTO shadow_trades(strategy, mint, symbol, status, blocked_by, entry_ts, entry_price, size, exit_ts, "
                 "ret, params, ev) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                 (desk, mint, mint[:4], "closed", blocked_by, entry_ts, 1.0, size, entry_ts + 600, ret, "{}", ev_val))
