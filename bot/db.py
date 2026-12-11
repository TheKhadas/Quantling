"""SQLite storage shared by every part of the bot and the dashboard."""
import json
import os
import sqlite3
import time
from pathlib import Path

DB_PATH = Path(os.environ.get("BOT_DB", Path(__file__).resolve().parent.parent / "data" / "bot.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS tokens (
    mint TEXT PRIMARY KEY,
    symbol TEXT,
    name TEXT,
    source TEXT,
    first_seen REAL,
    last_update REAL,
    price REAL,
    liquidity_usd REAL,
    volume_5m_usd REAL,
    market_cap_usd REAL,
    rug_flags TEXT DEFAULT '[]',
    status TEXT DEFAULT 'new',         -- new | passed | rejected | traded
    pair_address TEXT,
    dex TEXT,
    pair_created_at REAL,
    checked_at REAL,
    tracking INTEGER DEFAULT 1,
    rescreen_count INTEGER DEFAULT 0,
    rescreen_at REAL,
    rugcheck_score REAL
);
CREATE TABLE IF NOT EXISTS hypotheses (      -- research brain: strategy ideas and how they tested
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL,
    source TEXT,                        -- finding | random | mutation | filter
    base TEXT,                          -- existing desk this idea adds a filter to (NULL = brand-new strategy)
    rules TEXT,
    params TEXT,
    status TEXT,                        -- rejected | forward | ready | live | retired | faded | expired
    robust REAL, unseen REAL, trades_in INTEGER, trades_out INTEGER, pos_slices INTEGER, n_in INTEGER,
    base_unseen REAL,
    fwd_trades INTEGER DEFAULT 0, fwd_pnl REAL, fwd_score REAL,
    found_ts REAL, live_ts REAL, ended_ts REAL, note TEXT
);
CREATE TABLE IF NOT EXISTS findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL, scope TEXT, feature TEXT, split REAL, better TEXT,
    n_hi INTEGER, n_lo INTEGER, ret_hi REAL, ret_lo REAL, win_hi REAL, win_lo REAL, t REAL, text TEXT
);
CREATE TABLE IF NOT EXISTS research_runs (
    ts REAL, tested INTEGER, passed INTEGER, graduated INTEGER, retired INTEGER, findings INTEGER,
    took REAL, snapshots INTEGER, window_h REAL
);
CREATE TABLE IF NOT EXISTS news (
    id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT UNIQUE, ts REAL, source TEXT, title TEXT, summary TEXT, coins TEXT
);
CREATE INDEX IF NOT EXISTS idx_news_ts ON news(ts);
CREATE TABLE IF NOT EXISTS calendar (
    id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, ts REAL, country TEXT, title TEXT, impact TEXT,
    forecast TEXT, previous TEXT
);
CREATE TABLE IF NOT EXISTS token_research (      -- coin tracker: profile + outcome of every coin that passed
    mint TEXT PRIMARY KEY, symbol TEXT, source TEXT, dex TEXT, passed_at REAL, revived INTEGER,
    pass_price REAL, pass_liq REAL, pass_mcap REAL,
    website TEXT, twitter TEXT, telegram TEXT, n_socials INTEGER, has_image INTEGER, boosts INTEGER,
    mcap_now REAL, pair_created REAL, dex_url TEXT, info_at REAL,
    rug_score REAL, rug_dangers TEXT, rug_warnings TEXT,
    price_now REAL, liq_now REAL, last_seen REAL, ret_now REAL, peak_ret REAL, low_ret REAL,
    ret_15m REAL, ret_1h REAL, ret_4h REAL, traded_by TEXT, trade_pnl REAL,
    verdict TEXT, verdict_note TEXT, updated_at REAL
);
CREATE TABLE IF NOT EXISTS news_impact (     -- how a coin moved after a headline named it (x = vs BTC)
    news_id INTEGER, coin TEXT, ts REAL, p0 REAL, b0 REAL,
    r15 REAL, r1h REAL, r4h REAL, x15 REAL, x1h REAL, x4h REAL, PRIMARY KEY (news_id, coin)
);
CREATE TABLE IF NOT EXISTS news_learning (
    event TEXT PRIMARY KEY, n INTEGER, mean15 REAL, mean1h REAL, mean4h REAL, prior REAL, expect REAL, ts REAL
);
CREATE TABLE IF NOT EXISTS news_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT, coin TEXT, mint TEXT, price REAL, detail TEXT,
    news_id INTEGER, r1h REAL, outcome TEXT
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS traders (          -- memecoins: wallets from the Kolscan leaderboard
    wallet TEXT PRIMARY KEY, name TEXT, first_seen REAL, last_seen REAL, last_day TEXT, appearances INTEGER DEFAULT 0,
    best_rank INTEGER, last_rank INTEGER, pnl_sol REAL, wins INTEGER, losses INTEGER, last_sig TEXT, polled_at REAL,
    n INTEGER DEFAULT 0, mean1h REAL, win1h REAL, expect REAL
);
CREATE TABLE IF NOT EXISTS smart_trades (
    sig TEXT, mint TEXT, wallet TEXT, ts REAL, side TEXT, tokens REAL, sol REAL, PRIMARY KEY (sig, mint)
);
CREATE INDEX IF NOT EXISTS smart_trades_ts ON smart_trades(ts);
CREATE TABLE IF NOT EXISTS signals (           -- smart buys/sells, boosts, trending, liquidity pulls, dev sells
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, mint TEXT, symbol TEXT, kind TEXT, wallet TEXT, detail TEXT,
    p0 REAL, r15 REAL, r1h REAL, r4h REAL
);
CREATE INDEX IF NOT EXISTS signals_ts ON signals(ts);
CREATE INDEX IF NOT EXISTS signals_mint ON signals(mint, kind);
CREATE TABLE IF NOT EXISTS signal_learning (
    kind TEXT PRIMARY KEY, n INTEGER, mean15 REAL, mean1h REAL, mean4h REAL, win1h REAL, prior REAL, expect REAL, ts REAL
);
CREATE TABLE IF NOT EXISTS dev_watch (mint TEXT PRIMARY KEY, creator TEXT, first_bal REAL, last_bal REAL, checked REAL);
CREATE TABLE IF NOT EXISTS bars (            -- crypto: 60 days of 5-minute candles for the time machine
    mint TEXT, ts REAL, o REAL, h REAL, l REAL, c REAL, PRIMARY KEY (mint, ts)
);
CREATE TABLE IF NOT EXISTS tm_checks (       -- time machine odds for every plan a desk wanted to buy
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, strategy TEXT, mint TEXT, symbol TEXT, price REAL, params TEXT, ok INTEGER,
    p_target REAL, p_stop REAL, p_trail REAL, p_neither REAL, avg_r REAL, avg_r_gross REAL, breakeven REAL, verdict TEXT,
    action TEXT, hist TEXT, why TEXT, trade_id INTEGER, outcome TEXT, actual_ret REAL
);
CREATE INDEX IF NOT EXISTS tm_checks_ts ON tm_checks(ts);
CREATE TABLE IF NOT EXISTS tm_live (trade_id INTEGER PRIMARY KEY, ts REAL, result TEXT);
CREATE TABLE IF NOT EXISTS shadow_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, strategy TEXT, mint TEXT, symbol TEXT, status TEXT, blocked_by TEXT,
    entry_ts REAL, entry_price REAL, size REAL, peak_price REAL, last_price REAL, params TEXT, features TEXT,
    tm_check_id INTEGER, exit_ts REAL, exit_price REAL, ret REAL, exit_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_shadow_status ON shadow_trades(status);
CREATE INDEX IF NOT EXISTS idx_shadow_desk ON shadow_trades(strategy, mint);
CREATE TABLE IF NOT EXISTS meta_inputs (
    trade_id INTEGER PRIMARY KEY, ts REAL, strategy TEXT, features TEXT, pred REAL, mult REAL, active INTEGER
);
CREATE TABLE IF NOT EXISTS snapshots (
    mint TEXT,
    ts REAL,
    price_usd REAL,
    liquidity_usd REAL,
    fdv_usd REAL,
    vol_m5 REAL,
    vol_h1 REAL,
    buys_m5 INTEGER,
    sells_m5 INTEGER,
    change_m5 REAL,
    change_h1 REAL
);
CREATE INDEX IF NOT EXISTS idx_snap_mint_ts ON snapshots(mint, ts);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy TEXT,
    mint TEXT,
    symbol TEXT,
    status TEXT,                        -- open | closed
    entry_ts REAL,
    entry_price REAL,
    size_sol REAL,
    exit_ts REAL,
    exit_price REAL,
    pnl_sol REAL,
    exit_reason TEXT,
    last_price REAL,
    peak_price REAL
);
CREATE TABLE IF NOT EXISTS equity (
    ts REAL,
    strategy TEXT,
    equity_sol REAL
);
CREATE TABLE IF NOT EXISTS params_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL,
    strategy TEXT,
    params TEXT,
    train_score REAL,
    test_score REAL,
    promoted INTEGER
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL,
    stage TEXT,                         -- sources | collector | filter | rescreen | strategy | wallet | optimizer
    kind TEXT,
    message TEXT,
    mint TEXT
);
CREATE TABLE IF NOT EXISTS heartbeat (
    stage TEXT PRIMARY KEY,
    ts REAL,
    status TEXT,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS tuner_memory (
    strategy TEXT,
    regime TEXT,
    params TEXT,
    score REAL,
    ts REAL
);
CREATE TABLE IF NOT EXISTS orders (           -- execution layer (bot/executor.py): one row per order a desk would send
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy TEXT, mint TEXT, symbol TEXT,
    side TEXT,                          -- buy | sell
    mode TEXT,                          -- paper | dryrun | live
    state TEXT,                         -- intent -> quoted -> dryrun_ok | dryrun_fail ; intent -> refused (halt / limits)
    size_sol REAL,                      -- SOL in (buy) or SOL-equivalent of the coins out (sell)
    amount_raw TEXT,                    -- raw units sent in to the quote (lamports for a buy, token units for a sell)
    quoted_out TEXT,                    -- raw units Jupiter says come out
    out_sol REAL,                       -- sell: SOL that would come back
    price_impact REAL, slippage_bps INTEGER, router TEXT,
    paper_fill REAL, paper_ret REAL,    -- what the paper trade got (fill price, and on a sell its return)
    gap_bps REAL,                       -- quoted vs paper fill, + = the real quote was better than paper
    fee_sol REAL,                       -- Jupiter platform + network fee this order would pay
    pnl_sol REAL,                       -- sell: round-trip result of the dryrun position, net of fees
    error TEXT, note TEXT,
    paper_trade_id INTEGER,
    ts_intent REAL, ts_quoted REAL, ts_done REAL
);
CREATE INDEX IF NOT EXISTS idx_orders_trade ON orders(paper_trade_id, side);
CREATE INDEX IF NOT EXISTS idx_orders_desk ON orders(strategy, ts_intent);
CREATE TABLE IF NOT EXISTS exec_modes (strategy TEXT PRIMARY KEY, mode TEXT, ts REAL, note TEXT);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_equity_ts ON equity(ts);
CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
"""


MIGRATIONS = [
    "ALTER TABLE tokens ADD COLUMN pair_address TEXT",
    "ALTER TABLE tokens ADD COLUMN dex TEXT",
    "ALTER TABLE tokens ADD COLUMN pair_created_at REAL",
    "ALTER TABLE tokens ADD COLUMN checked_at REAL",
    "ALTER TABLE tokens ADD COLUMN tracking INTEGER DEFAULT 1",
    "ALTER TABLE tokens ADD COLUMN rescreen_count INTEGER DEFAULT 0",
    "ALTER TABLE tokens ADD COLUMN rescreen_at REAL",
    "ALTER TABLE tokens ADD COLUMN rugcheck_score REAL",
    "ALTER TABLE trades ADD COLUMN qty_raw TEXT",
    "ALTER TABLE trades ADD COLUMN entry_slip REAL",
    "ALTER TABLE trades ADD COLUMN exit_slip REAL",
    "ALTER TABLE trades ADD COLUMN model_slip REAL",
    "ALTER TABLE trades ADD COLUMN fill_src TEXT",
    "ALTER TABLE trades ADD COLUMN peak_price REAL",
    "ALTER TABLE trades ADD COLUMN side TEXT DEFAULT 'long'",          # crypto: paper shorts
    "ALTER TABLE shadow_trades ADD COLUMN side TEXT DEFAULT 'long'",
    "ALTER TABLE tokens ADD COLUMN rank INTEGER",          # crypto mode: rank by 24h volume
    "ALTER TABLE tokens ADD COLUMN vol_24h REAL",
    "ALTER TABLE tokens ADD COLUMN change_24h REAL",
    "ALTER TABLE tokens ADD COLUMN change_h1 REAL",
    "ALTER TABLE tokens ADD COLUMN high_24h REAL",
    "ALTER TABLE tokens ADD COLUMN low_24h REAL",
    "ALTER TABLE params_history ADD COLUMN regime TEXT",    # crypto: settings per market regime
    "ALTER TABLE params_history ADD COLUMN kind TEXT",      # baseline | tune | promote | rollback
    "ALTER TABLE params_history ADD COLUMN detail TEXT",    # JSON: walk-forward slices, live stats
    "ALTER TABLE trades ADD COLUMN params_id INTEGER",      # which settings version opened the trade
    "ALTER TABLE trades ADD COLUMN params TEXT",            # those settings (exits follow them)
    "ALTER TABLE trades ADD COLUMN regime TEXT",
    "ALTER TABLE news ADD COLUMN sentiment REAL",
    "ALTER TABLE news ADD COLUMN event TEXT",
    "ALTER TABLE news ADD COLUMN severe INTEGER",
]


LONG_TXN_S = float(os.environ.get("LONG_TXN_S", 3.0))  # log write transactions held longer than this (lock hogs)


def _watch_txns(conn):
    """Log any write transaction this connection keeps open over LONG_TXN_S, with where it began: those block every
    other worker ("database is locked")."""
    import logging
    import traceback
    st = {}
    lg = logging.getLogger("db")

    def cb(sql):
        q = sql.lstrip()[:8].upper()
        if q.startswith("BEGIN"):
            st["t"], st["where"] = time.time(), traceback.extract_stack(limit=8)[:-1]
        elif (q.startswith("COMMIT") or q.startswith("ROLLBACK")) and "t" in st:
            d = time.time() - st.pop("t")
            if d > LONG_TXN_S:
                w = " < ".join(f"{Path(f.filename).stem}:{f.lineno} {f.name}" for f in reversed(st["where"][-4:]))
                lg.warning("write transaction held %.1fs (others wait): began at %s", d, w)
    conn.set_trace_callback(cb)


WAL_LIMIT_MB = float(os.environ.get("WAL_LIMIT_MB", 32))     # the write log is cut back to this after a checkpoint
CHECKPOINT_EVERY_S = float(os.environ.get("CHECKPOINT_EVERY_S", 300))
_last_ckpt = {}


def _tune(conn):
    """WAL settings every connection shares (2026-12-10: the write log had grown to 73 MB and every worker stalled
    10-20 s at once). NORMAL sync is the standard WAL setting: still crash-safe, far fewer disk flushes per commit."""
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(f"PRAGMA journal_size_limit={int(WAL_LIMIT_MB * 1024 * 1024)}")


def checkpoint(conn, force=False):
    """Fold the write log back into the database (PASSIVE: never waits on, or blocks, other workers). At most every
    CHECKPOINT_EVERY_S per connection. -> (log pages, pages folded) or None when skipped / busy."""
    now = time.time()
    if not force and now - _last_ckpt.get(id(conn), 0) < CHECKPOINT_EVERY_S:
        return None
    _last_ckpt[id(conn)] = now
    if conn.in_transaction:
        return None
    try:
        r = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        return (r[1], r[2]) if r else None
    except sqlite3.OperationalError:
        return None


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    _tune(conn)
    if LONG_TXN_S > 0:
        _watch_txns(conn)
    conn.executescript(SCHEMA)
    for m in MIGRATIONS:  # bring older databases up to date
        try:
            conn.execute(m)
        except sqlite3.OperationalError:
            pass
    conn.execute(
        "UPDATE params_history SET kind=CASE "
        "WHEN promoted=1 AND (train_score IS NULL OR train_score=0) AND test_score=0 THEN 'baseline' "
        "WHEN promoted=1 THEN 'promote' ELSE 'tune' END WHERE kind IS NULL")
    conn.execute(  # older trades: link to the settings version that was live when they opened
        "UPDATE trades SET params_id=(SELECT h.id FROM params_history h WHERE h.strategy=trades.strategy "
        "AND h.promoted=1 AND h.ts<=trades.entry_ts ORDER BY h.ts DESC LIMIT 1) WHERE params_id IS NULL")
    conn.commit()
    return conn


def log_event(conn, stage, kind, message, mint=None):
    conn.execute(
        "INSERT INTO events(ts, stage, kind, message, mint) VALUES (?,?,?,?,?)",
        (time.time(), stage, kind, message, mint),
    )


def beat(conn, stage, status="ok", detail=""):
    fresh = not conn.in_transaction
    conn.execute(
        "INSERT INTO heartbeat(stage, ts, status, detail) VALUES (?,?,?,?) "
        "ON CONFLICT(stage) DO UPDATE SET ts=excluded.ts, status=excluded.status, detail=excluded.detail",
        (stage, time.time(), status, detail),
    )
    if fresh:  # the beat opened the write transaction: close it now, or it stays open (locking every other
        conn.commit()  # worker) through whatever slow work the caller does next
        checkpoint(conn)


def save_params(conn, strategy, params, train_score, test_score, promoted, regime=None, kind=None, detail=None):
    conn.execute(
        "INSERT INTO params_history(ts, strategy, params, train_score, test_score, promoted, regime, kind, detail) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (time.time(), strategy, json.dumps(params), train_score, test_score, int(promoted), regime,
         kind or ("promote" if promoted else "tune"), json.dumps(detail) if detail is not None else None),
    )


# ---------------- execution DB (data/exec.db) ----------------
# The executor's own tables live in a separate database, so its writes never wait on the busy bot.db write lock (other
# workers hold it for seconds at a time). bot.db is ATTACHed as "bot": unqualified names (trades, snapshots, tokens,
# heartbeat, events) resolve to it, while orders, exec_modes and kv resolve to exec.db.
def _exec_schema():
    import re
    plain = re.sub(r"--[^\n]*", "", SCHEMA)  # comments may hold ';'
    parts = [m.group(0) for m in re.finditer(r"CREATE (TABLE|INDEX) IF NOT EXISTS (\w+) .*?;", plain, re.S)
             if m.group(2) in ("orders", "exec_modes", "kv", "idx_orders_trade", "idx_orders_desk")]
    return "\n".join(parts)


def exec_path():
    return DB_PATH.parent / "exec.db"


def connect_exec(readonly=False):
    if readonly:
        conn = sqlite3.connect(f"file:{exec_path()}?mode=ro", uri=True, timeout=10, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("ATTACH DATABASE ? AS bot", (f"file:{DB_PATH}?mode=ro",))
        return conn
    fresh = not exec_path().exists()
    conn = sqlite3.connect(exec_path(), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    _tune(conn)
    conn.executescript(_exec_schema())
    conn.execute("ATTACH DATABASE ? AS bot", (str(DB_PATH),))
    from . import executor
    executor.ensure(conn)
    if fresh or not conn.execute("SELECT value FROM main.kv WHERE key='exec_migrated'").fetchone():
        _migrate_exec(conn)
    return conn


def _migrate_exec(conn):
    """One time: copy orders, desk modes and the executor's kv keys from bot.db into exec.db."""
    have = {r[1] for r in conn.execute("PRAGMA bot.table_info(orders)")}
    if have:
        from . import executor
        for c in executor.LIVE_COLS:
            try:
                conn.execute(f"ALTER TABLE bot.orders ADD COLUMN {c}")
            except sqlite3.OperationalError:
                pass
        cols = [r[1] for r in conn.execute("PRAGMA main.table_info(orders)")]
        bcols = {r[1] for r in conn.execute("PRAGMA bot.table_info(orders)")}
        cols = [c for c in cols if c in bcols]
        cl = ", ".join(cols)
        conn.execute(f"INSERT OR IGNORE INTO main.orders({cl}) SELECT {cl} FROM bot.orders")
        conn.execute("INSERT OR IGNORE INTO main.exec_modes SELECT * FROM bot.exec_modes")
    conn.execute("INSERT OR IGNORE INTO main.kv SELECT key, value FROM bot.kv WHERE key LIKE 'exec\\_%' ESCAPE '\\' "
                 "OR key LIKE 'live\\_%' ESCAPE '\\'")
    conn.execute("INSERT OR REPLACE INTO main.kv(key, value) VALUES ('exec_migrated', ?)", (json.dumps(time.time()),))
    conn.commit()


class SideWriter:
    """Events and heartbeats for bot.db, written without ever making the caller wait: queued, and flushed with a very
    short lock timeout; whatever does not get in stays queued for the next flush."""
    def __init__(self, max_q=5000):
        self.q, self.beats, self.max_q, self.c = [], {}, max_q, None

    def event(self, stage, kind, message, mint=None):
        self.q.append((time.time(), stage, kind, message, mint))
        del self.q[:-self.max_q]

    def beat(self, stage, status="ok", detail=""):
        self.beats[stage] = (stage, time.time(), status, detail)

    def flush(self, timeout=0.05):
        if not self.q and not self.beats:
            return True
        try:
            if self.c is None:
                self.c = sqlite3.connect(DB_PATH, timeout=timeout, check_same_thread=False)
            self.c.executemany("INSERT INTO events(ts, stage, kind, message, mint) VALUES (?,?,?,?,?)", self.q)
            self.c.executemany("INSERT INTO heartbeat(stage, ts, status, detail) VALUES (?,?,?,?) ON CONFLICT(stage) DO UPDATE "
                               "SET ts=excluded.ts, status=excluded.status, detail=excluded.detail", list(self.beats.values()))
            self.c.commit()
            self.q, self.beats = [], {}
            return True
        except sqlite3.OperationalError:
            try:
                self.c.rollback()
            except Exception:
                pass
            return False


def snapshot_round(conn):
    """When the collector last stored a round of price snapshots (its heartbeat). Workers that decide on snapshots
    wake on a change, instead of waiting out a fixed timer (median 9-12 s late before 2026-12-11)."""
    try:
        r = conn.execute("SELECT ts FROM heartbeat WHERE stage='collector' AND status='ok'").fetchone()
        return r[0] if r else 0.0
    except Exception:
        return 0.0
