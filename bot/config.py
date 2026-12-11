"""All tunable settings in one place. Override any of them with environment variables."""
import os
from pathlib import Path


def _f(name, default):
    return type(default)(os.environ.get(name, default))


# --- market -----------------------------------------------------------------
# memecoin: new Solana tokens, sized in SOL.  crypto: major coins on Binance, sized in USDT.
MARKET = os.environ.get("BOT_MARKET", "memecoin")
CRYPTO = MARKET == "crypto"
UNIT = "USDT" if CRYPTO else "SOL"
UNIT_USD = 1.0 if CRYPTO else 150.0        # USD value of one unit, for the slippage model (memecoins: live SOL price)
_unit_ts = 0.0


def refresh_unit_usd(max_age=300):
    """Memecoins: keep UNIT_USD at the live SOL price, from the crypto collector's 1-minute Binance data (local, no
    network) or else Binance directly. Keeps the last good value if both fail. Cheap to call often."""
    global UNIT_USD, _unit_ts
    import time
    if CRYPTO or time.time() - _unit_ts < max_age:
        return UNIT_USD
    _unit_ts = time.time()
    v = None
    try:
        import sqlite3
        from pathlib import Path
        path = Path(__file__).resolve().parent.parent / "data" / "crypto.db"
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        r = c.execute("SELECT price, last_update FROM tokens WHERE mint='SOLUSDT'").fetchone()
        c.close()
        if r and r[0] and time.time() - (r[1] or 0) < 900:
            v = float(r[0])
    except Exception:
        pass
    if v is None:
        try:
            import httpx
            v = float(httpx.get("https://data-api.binance.vision/api/v3/ticker/price", params={"symbol": "SOLUSDT"},
                                timeout=5, headers={"user-agent": "quantling/0.1"}).json()["price"])
        except Exception:
            pass
    if v and 1 < v < 10000:
        UNIT_USD = v
    return UNIT_USD


FEE = _f("FEE", 0.001 if CRYPTO else 0.0025)  # exchange taker fee vs DEX fee
refresh_unit_usd()
HIST_WINDOW = _f("HIST_WINDOW", 90 if CRYPTO else 32)  # snapshots a strategy can look back on

# --- crypto mode (Binance public market data, no account or key) --------------
BINANCE = os.environ.get("BINANCE_API", "https://data-api.binance.vision")
CRYPTO_TOP_N = _f("CRYPTO_TOP_N", 25)                  # trade the N most traded USDT pairs
CRYPTO_MIN_VOL_24H = _f("CRYPTO_MIN_VOL_24H", 15e6)    # and only those with at least this 24h volume (USD)
CRYPTO_UNIVERSE_EVERY = _f("CRYPTO_UNIVERSE_EVERY", 1800)  # seconds between universe re-screens
CRYPTO_EXCLUDE = set(os.environ.get("CRYPTO_EXCLUDE", "").split(",")) - {""}  # extra coins to skip
CRYPTO_BACKFILL_MIN = _f("CRYPTO_BACKFILL_MIN", 1000)  # 1-minute candles loaded at start-up


# --- network -------------------------------------------------------------
def _url_file(name):
    """An RPC URL kept in data/<name> (one line), so a keyed URL can be set without editing code or the environment."""
    try:
        p = Path(__file__).resolve().parent.parent / "data" / name
        v = p.read_text().strip() if p.exists() else ""
        return v or None
    except OSError:
        return None


# set either with the environment variable or by putting the URL in data/solana_rpc.txt (a free Helius key URL works
# better than the public endpoint). LIVE_RPC (or data/live_rpc.txt) is the live wallet's own RPC; it falls back to
# SOLANA_RPC, so the collector's heavy traffic and the wallet's calls can be split if you have two URLs.
SOLANA_RPC = os.environ.get("SOLANA_RPC") or _url_file("solana_rpc.txt") or "https://api.mainnet-beta.solana.com"
LIVE_RPC = os.environ.get("LIVE_RPC") or _url_file("live_rpc.txt") or SOLANA_RPC
DEXSCREENER = "https://api.dexscreener.com"
GECKOTERMINAL = "https://api.geckoterminal.com/api/v2"
PUMPPORTAL_WS = os.environ.get("PUMPPORTAL_WS", "wss://pumpportal.fun/api/data")
USER_AGENT = "quantling/0.1"

# --- polling (seconds) ----------------------------------------------------
DEX_DISCOVERY_EVERY = _f("DEX_DISCOVERY_EVERY", 20)   # DexScreener profiles + boosts (60 req/min limit)
GECKO_DISCOVERY_EVERY = _f("GECKO_DISCOVERY_EVERY", 30)  # keyless limit is ~5 req/min, keep this >= 15
SNAPSHOT_EVERY = _f("SNAPSHOT_EVERY", 60 if CRYPTO else 15)              # price/volume refresh for tracked tokens
SAFETY_EVERY = _f("SAFETY_EVERY", 5)                   # how often to run checks on new tokens
ENABLE_PUMPFUN = _f("ENABLE_PUMPFUN", 1)

# --- tracking -------------------------------------------------------------
NEW_TRACK_SLOTS = int(_f("NEW_TRACK_SLOTS", 150))  # extra snapshot slots kept for unchecked new coins (newest first):
# without them the passed coins filled all MAX_TRACKED slots, new coins never got market data and were all rejected
# as "no tradable pair found" (2026-12-09)
MAX_TRACKED = _f("MAX_TRACKED", 300)          # most recent passed tokens to keep snapshotting
TRACK_HOURS = _f("TRACK_HOURS", 24.0)         # stop snapshotting a token after this long
DEAD_AFTER_MIN = _f("DEAD_AFTER_MIN", 10.0)   # stop snapshotting a coin with no liquidity and no trades for this long
PUMPFUN_GRACE_MIN = _f("PUMPFUN_GRACE_MIN", 20.0)  # pump.fun tokens get no DEX pair until they graduate

# --- safety filters -------------------------------------------------------
MIN_LIQUIDITY_USD = _f("MIN_LIQUIDITY_USD", 10000.0)
MAX_TOP10_HOLDER_PCT = _f("MAX_TOP10_HOLDER_PCT", 60.0)
REJECT_MINT_AUTHORITY = _f("REJECT_MINT_AUTHORITY", 1)
REJECT_FREEZE_AUTHORITY = _f("REJECT_FREEZE_AUTHORITY", 1)
HOLDER_CHECK_WAIT_MIN = _f("HOLDER_CHECK_WAIT_MIN", 30.0)  # keep retrying the holder check this long
MIN_BUYS_M5 = _f("MIN_BUYS_M5", 3)

# --- re-screening of rejected coins ---------------------------------------
RESCREEN_EVERY = _f("RESCREEN_EVERY", 60)            # seconds between rounds
RESCREEN_GAP_MIN = _f("RESCREEN_GAP_MIN", 5.0)       # wait at least this long between checks of one coin
RESCREEN_BATCH = _f("RESCREEN_BATCH", 30)            # coins per round
RESCREEN_MAX_TRIES = _f("RESCREEN_MAX_TRIES", 12)    # then drop it for good
RESCREEN_MAX_AGE_H = _f("RESCREEN_MAX_AGE_H", 6.0)   # only re-check coins first seen this recently
RUGCHECK_MAX_SCORE = _f("RUGCHECK_MAX_SCORE", 50)    # RugCheck normalised risk score (higher is riskier)
MIN_LP_LOCKED_PCT = _f("MIN_LP_LOCKED_PCT", 50.0)

# --- paper trading ----------------------------------------------------------
START_EQUITY_SOL = _f("START_EQUITY_SOL", 1000.0 if CRYPTO else 10.0)     # paper balance per strategy
POSITION_SOL = _f("POSITION_SOL", 100.0 if CRYPTO else 0.5)              # size of each paper buy
# Risk per trade (paper): a full-size buy stakes this share of the desk's CURRENT equity (compounds both ways).
# Memecoins can rug to -100%, so the stake IS the risk: a stop-loss can't be trusted to cap the loss. Every size
# adjustment (desk weight, portfolio tier, brakes, EV, rug check, smart money, time machine) can only shrink it,
# never push it above this. POSITION_SOL stays the unit for research/backtests and the graduation checks.
# Dryrun/live order size is separate (LIVE_TRADE_SOL) and not affected. RISK_PER_TRADE=0 restores fixed sizing.
RISK_PER_TRADE = _f("RISK_PER_TRADE", 0.0)    # owner 2026-12-11: fixed 0.5 SOL per trade instead of 2% (STAKE_SOL)
# Fixed stake (paper, memecoins): every buy stakes STAKE_SOL; per-trade adjustments and the account brakes can only
# shrink it, never grow it. Used when RISK_PER_TRADE is 0. STAKE_SOL=0 restores the old weighted sizing.
STAKE_SOL = _f("STAKE_SOL", 0.0 if CRYPTO else 1.0)   # owner 2026-12-11: 1 SOL per trade (was 0.5)
STAKE_MAX_SHARE = _f("STAKE_MAX_SHARE", 0.10)            # never stake more than 10% of the desk's current equity
MIN_STAKE_SHARE = _f("MIN_STAKE_SHARE", 0.001)  # never a dust buy: at least 0.1% of the desk (still capped at the risk)
MAX_OPEN_PER_STRATEGY = _f("MAX_OPEN_PER_STRATEGY", 5)
REENTRY_COOLDOWN_MIN = _f("REENTRY_COOLDOWN_MIN", 30.0)  # don't re-buy the same token too soon
# Profit protection (memecoins). Break-even stop: once a trade has been up BE_ARM, sell if it falls back to
# entry + BE_FLOOR (covers the sell cost). Partial take profit: sell PARTIAL_FRAC of the position at +PARTIAL_AT.
# 0 turns a rule off. Desk settings can override these per desk (be_arm, be_floor, partial_at, partial_frac).
# Backtest on all memecoin desks (9 h, 144 coins): break-even at +5% beat the current exits on every desk and in both
# halves of the data (+1.4 SOL, lower drawdown). Selling half at +15/20/25% LOST 4-7 SOL (it cuts the big winners that
# pay for everything), so partial selling stays off and is only wired into the backtester.
BE_ARM = _f("BE_ARM", 0.0 if CRYPTO else 0.05)
BE_FLOOR = _f("BE_FLOOR", 0.01)
PARTIAL_AT = _f("PARTIAL_AT", 0.0)
PARTIAL_FRAC = _f("PARTIAL_FRAC", 0.5)
FAST_EXIT_EVERY = _f("FAST_EXIT_EVERY", 1.5)  # was 4.0 until 2026-12-11 (owner: faster live prices)
# (FAST_EXIT_EVERY: seconds between live-price stop/target checks on held coins)
# --- account-wide guardrails (bot/risk.py) ---
DAILY_LOSS_LIMIT = _f("DAILY_LOSS_LIMIT", 0)  # 0 = off (removed at your request); >0 pauses buying until midnight past this loss
MAX_EXPOSURE = _f("MAX_EXPOSURE", 1000.0 if CRYPTO else 3.0)
# when the cap is full, a buy from a consistent desk may replace a weak open position (stalled, past part of its time)
# memecoins: old-pool guard. Switches itself on when buys on pools older than OLD_POOL_MIN lose (real + shadow
# trades over OLD_POOL_DAYS), and off again when the buys it blocks (followed as shadow trades) do better than real ones.
OLD_POOL_MIN = _f("OLD_POOL_MIN", 60.0)
OLD_POOL_DAYS = _f("OLD_POOL_DAYS", 3.0)
OLD_POOL_MIN_TRADES = int(_f("OLD_POOL_MIN_TRADES", 30))
# memecoins: venue guard. A pool type (DEX) whose buys rug at RUG_VENUE_RATE or more (real + shadow trades over
# RUG_VENUE_DAYS, at least RUG_VENUE_MIN) is blocked; it reopens when the blocked buys stop rugging.
RUG_VENUE_RATE = _f("RUG_VENUE_RATE", 0.2)
RUG_VENUE_DAYS = _f("RUG_VENUE_DAYS", 3.0)
RUG_VENUE_MIN = int(_f("RUG_VENUE_MIN", 15))
RUG_BLOCK_STICKY_MIN = _f("RUG_BLOCK_STICKY_MIN", 30.0)  # a coin that fails the rug check stays blocked this long, for every desk (0 = off)
RUG_GUARD = int(_f("RUG_GUARD", 1))  # memecoins: fresh RugCheck report before each buy (bot/rugguard.py)
# Streamline (owner, 2026-12-11): smart-money copying retired on memecoins. Smart buys were followed by -24% an hour
# later and the copy desk never traded; the "news said no" gate (smart-money blocks) only blocked winners. The tracker
# still runs as a meta-brain input. SMART_TRADE=1 brings back the copy desk, the gate and the news exits.
SMART_TRADE = int(_f("SMART_TRADE", 0))
PORTFOLIO = int(_f("PORTFOLIO", 1))  # 1 = size desks by track record + account brakes (bot/portfolio.py)
EV = int(_f("EV", 1))                # 1 = expected value per buy: skip EV <= 0, size by EV (bot/ev.py; EV_GATE=0 keeps sizing only)
LEARN_EXITS = int(_f("LEARN_EXITS", 1))  # 1 = per-desk exits learned walk-forward from the desk's trades (bot/exits.py)
ROTATE = int(_f("ROTATE", 1))
ROTATE_MIN_CONS = _f("ROTATE_MIN_CONS", 60)      # only desks with this consistency score (or more) can make room
ROTATE_MIN_HELD = _f("ROTATE_MIN_HELD", 0.4)     # a position must have used this share of its max hold...
ROTATE_MAX_RET = _f("ROTATE_MAX_RET", 0.02)      # ...and be up less than this to be replaced
ROTATE_MAX_PER_H = int(_f("ROTATE_MAX_PER_H", 6))
# promising desks (leaderboard: Watch/Candidate, profitable after real-world costs, 8+ trades) get more attention.
# The total exposure cap is unchanged; other desks may only fill (1 - PRIORITY_RESERVE) of it, so the rest is kept
# free for promising desks. Their bet size is NOT changed. Research spends RESEARCH_FOCUS of its ideas on variants of them.
PRIORITY = int(_f("PRIORITY", 1))
PRIORITY_RESERVE = _f("PRIORITY_RESERVE", 0.3)
PRIORITY_MIN_TRADES = int(_f("PRIORITY_MIN_TRADES", 8))
RESEARCH_FOCUS = _f("RESEARCH_FOCUS", 0.3)  # at most this many replacements an hour (no churning)        # total size of all open positions, max
ONE_POSITION_PER_COIN = int(_f("ONE_POSITION_PER_COIN", 1))         # only one desk may hold a coin at a time
JUPITER_FILLS = int(_f("JUPITER_FILLS", 1))  # memecoins: price each paper fill from a live Jupiter quote
RUGCHECK_FIRST_IGNORE = ("Low Liquidity", "Large Amount of LP Unlocked")  # first pass: our own liquidity check covers these; unlocked LP is normal on Meteora pools (most coins)
TRADER_EVERY = _f("TRADER_EVERY", 20.0 if CRYPTO else 15.0)
EVENT_DRIVEN = int(_f("EVENT_DRIVEN", 1))  # trader + pipeline run a cycle as soon as a new snapshot round lands
EVENT_MIN_GAP_S = _f("EVENT_MIN_GAP_S", 3.0)  # but never two full cycles closer than this             # seconds between trader cycles
# paper short-selling (crypto only): a lab desk whose params say side=short sells first and buys back later.
# Modelled like an isolated 1x margin short: taker fee both ways, a borrow/funding cost per hour held, and a hard loss
# cap where the position is closed out (liquidation-style), however far the price gaps past it.
SHORTS = CRYPTO and _f("SHORTS", 1.0) > 0
SHORT_FUNDING_H = _f("SHORT_FUNDING_H", 0.00002)  # 0.002% of the position per hour held (~0.05% a day)
SHORT_MAX_LOSS = _f("SHORT_MAX_LOSS", 0.15)       # a short is closed out at a 15% loss, and never loses more
SHORT_MAX_SHARE = _f("SHORT_MAX_SHARE", 0.5)      # shorts may use at most this share of the exposure cap
TRADER_HISTORY_MIN = _f("TRADER_HISTORY_MIN", 420.0 if CRYPTO else 60.0)  # crypto: lab rules read 6 h of 5-min candles  # snapshot history the strategies can look at

# --- self-tuning --------------------------------------------------------------
OPT_EVERY_MIN = _f("OPT_EVERY_MIN", 15.0)  # was 30 until 2026-12-11 (owner: use more of the Mac)          # minutes between tuning runs
OPT_WINDOW_H = _f("OPT_WINDOW_H", 336.0 if CRYPTO else 6.0)            # how much recent history to tune on
OPT_CANDIDATES = _f("OPT_CANDIDATES", 30 if CRYPTO else 100)  # memecoins: was 40          # settings tried per strategy per run
OPT_MIN_SNAPSHOTS = _f("OPT_MIN_SNAPSHOTS", 2000)  # don't tune until there is this much data
OPT_MIN_TEST_TRADES = _f("OPT_MIN_TEST_TRADES", 3)  # new settings need at least this many unseen-data trades
OPT_MARGIN = _f("OPT_MARGIN", 0.25)  # new settings must beat current ones by this much (score units)
OPT_SEGMENTS = int(_f("OPT_SEGMENTS", 5))   # walk-forward: window split into this many time slices
OPT_HOLDOUT = int(_f("OPT_HOLDOUT", 2))     # the most recent slices are never used for the search
OPT_MEMORY = int(_f("OPT_MEMORY", 6))
# memecoins: months of pump.fun history (bot/backfill.py) join the tuning and research slices
# memecoin market mood: pump.fun graduations in the last MOOD_WINDOW_H vs the median of the previous MOOD_BASE_H
MOOD_WINDOW_H = _f("MOOD_WINDOW_H", 2.0)
MOOD_BASE_H = _f("MOOD_BASE_H", 72.0)
HIST_COINS = int(_f("HIST_COINS", 600))      # history coins sampled per run (more = slower runs)
HIST_DAYS = _f("HIST_DAYS", 60.0)            # how far back to sample them
HIST_SLICES = int(_f("HIST_SLICES", 3))      # extra tuning slices made from history (by launch date)
HIST_MIN_COINS = int(_f("HIST_MIN_COINS", 150))  # use history once at least this many coins are stored       # best candidates carried over to the next run
RET_SCALE = 0.006 if CRYPTO else 0.10       # a "typical" per-trade return, used to scale scores and weights
SCORE_SD_FLOOR = 0.004 if CRYPTO else 0.10  # minimum return spread assumed, so 1-2 lucky trades can't score high
# --- live scorecard, rollback, capital allocation, regimes -----------------------
ROLLBACK_MIN_TRADES = _f("ROLLBACK_MIN_TRADES", 4)  # live trades before a promotion can be judged
ALLOC_LOOKBACK = _f("ALLOC_LOOKBACK", 20)    # recent closed trades per desk used for sizing
ALLOC_PRIOR = _f("ALLOC_PRIOR", 5.0)         # shrink toward "normal size" as if this many flat trades
ALLOC_MIN = _f("ALLOC_MIN", 0.25)            # smallest size multiplier (a desk is never fully switched off)
ALLOC_MAX = _f("ALLOC_MAX", 2.0)             # largest size multiplier
REGIME_SYMBOL = "BTCUSDT"                    # crypto: market regime is read from BTC
REGIME_LOOKBACK_MIN = _f("REGIME_LOOKBACK_MIN", 120.0)
REGIME_ER = _f("REGIME_ER", 0.30)            # efficiency ratio at or above this = trending                # and must beat the current settings by this much             # no buyers at all usually means a dead or fake pair

# --- research brain -----------------------------------------------------------------
RESEARCH_EVERY_MIN = _f("RESEARCH_EVERY_MIN", 10.0)  # was 30 until 2026-12-11      # minutes between research runs
RESEARCH_WINDOW_H = _f("RESEARCH_WINDOW_H", 336.0 if CRYPTO else 8.0)  # history new ideas are backtested on
RESEARCH_IDEAS = int(_f("RESEARCH_IDEAS", 120 if CRYPTO else 180))  # memecoins: was 60  # new ideas tested per run (crypto runs on candles are quick)
RESEARCH_MIN_TRADES = int(_f("RESEARCH_MIN_TRADES", 8))  # backtest trades an idea needs on the tuning slices
RESEARCH_FWD_TRADES = int(_f("RESEARCH_FWD_TRADES", 3))  # forward-test trades (data that arrived after it was found)
RESEARCH_FWD_MAX_H = _f("RESEARCH_FWD_MAX_H", 12.0)      # give up on a forward test after this long
# Shadow trades: every buy signal that a cap, guardrail or brain blocked is followed invisibly with the same exit
# rules (never counted in P/L), so the meta-brain, the time machine and desk sizing learn from far more outcomes.
SHADOW_TRADES = int(_f("SHADOW_TRADES", 1))
SHADOW_MAX_OPEN = int(_f("SHADOW_MAX_OPEN", 300))
# One strategy ladder (owner, 2026-12-11): idea -> newbie nb-N (12 h) -> candidate pc-N (owner's Promote) -> lab desk
# (main trader, dryrun quotes) -> live (owner's choice). Research no longer puts ideas straight into lab slots.
LADDER = int(_f("LADDER", 1))
LADDER_LAB_MIN_TRADES = int(_f("LADDER_LAB_MIN_TRADES", 15))  # candidate-desk trades before it can take a lab slot
LADDER_LAB_MIN_ADJ = _f("LADDER_LAB_MIN_ADJ", 0.0)             # ...with a real-price-adjusted mean return above this
LADDER_LAB_MAX_RUG = _f("LADDER_LAB_MAX_RUG", 0.15)            # ...and at most this share of rugs
LAB_SLOTS = int(_f("LAB_SLOTS", 10))                      # ideas allowed to trade live at once (lab desks)
LAB_SIZE = _f("LAB_SIZE", 0.5)                           # lab desks trade at this fraction of normal size
GRAD_TRADES = int(_f("GRAD_TRADES", 25))                 # a lab desk needs this many live trades to graduate...
GRAD_SCORE = _f("GRAD_SCORE", 60)                         # ...a consistency score this high, and a profit without its best trade
LAB_RETIRE_TRADES = int(_f("LAB_RETIRE_TRADES", 6))      # live trades before a lab desk can be retired

# --- real-money costs on Solana, charged on paper fills going forward (memecoins) ------------------------
# Jupiter platform fee per side: higher on tokens whose pair is under JUP_NEW_TOKEN_H hours old. Plus a fixed
# network + priority fee per swap. Stored per trade in trades.fee_sol and taken off pnl_sol at close.
JUP_FEE_NEW_BPS = _f("JUP_FEE_NEW_BPS", 50.0)
JUP_FEE_BPS = _f("JUP_FEE_BPS", 10.0)
JUP_NEW_TOKEN_H = _f("JUP_NEW_TOKEN_H", 24.0)
NETWORK_FEE_SOL = _f("NETWORK_FEE_SOL", 0.0005)
# pre-trade sell-route check: before a paper buy, ask Jupiter for a quote selling the coins back to SOL
SELL_ROUTE_CHECK = int(_f("SELL_ROUTE_CHECK", 1))
SELL_ROUTE_MAX_IMPACT = _f("SELL_ROUTE_MAX_IMPACT", 0.03)  # skip the buy when selling back would move the price more
SELL_ROUTE_CACHE_S = _f("SELL_ROUTE_CACHE_S", 60.0)        # reuse a check this long (Jupiter rate limits)
JUPITER_API_KEY = os.environ.get("JUPITER_API_KEY") or None  # optional; read from env only, keyless endpoint otherwise

# --- execution (bot/executor.py): paper | dryrun | live per strategy. live is not built yet. ---------------
# Nothing here signs or sends a transaction. dryrun = real Jupiter quotes (no taker, no transaction) for each
# paper entry/exit of a dryrun desk, accounted as if live with the limits below.
EXEC_DRYRUN_DEFAULT = os.environ.get("EXEC_DRYRUN_DEFAULT", "lab-4,lab-325,momentum_breakout")  # first run only
EXECUTOR_EVERY = _f("EXECUTOR_EVERY", 1.0)
LIVE_TRADE_SOL = _f("LIVE_TRADE_SOL", 0.05)
LIVE_MAX_OPEN = int(_f("LIVE_MAX_OPEN", 2))
LIVE_FEE_RESERVE_SOL = _f("LIVE_FEE_RESERVE_SOL", 0.03)
LIVE_DAILY_LOSS_SOL = _f("LIVE_DAILY_LOSS_SOL", 0.0)  # 0 = off (turned off by Khadas 2026-12-09; was 0.07)
LIVE_HARD_STOP_SOL = _f("LIVE_HARD_STOP_SOL", 0.2)
DRYRUN_BANKROLL_SOL = _f("DRYRUN_BANKROLL_SOL", 0.25)    # virtual wallet the dryrun accounting starts from
# Dryrun only places quotes (no SOL moves), so by default its virtual bankroll does not block quoting: the fee reserve,
# daily loss and hard stop on the dryrun book are reported but do not refuse entries. 1 = enforce them like live.
# Live limits (bot/live.py) are separate and unchanged.
DRYRUN_STRICT_LIMITS = int(_f("DRYRUN_STRICT_LIMITS", 0))
# Limit sells (bot/limits.py): every paper sell needs a fill at or above its limit. 0 = market sells (old behaviour).
SELL_LIMIT = int(_f("SELL_LIMIT", 1))  # on since 2026-12-11 (owner chose option A: 2-min market fallback)
SELL_LIMIT_SLIP = _f("SELL_LIMIT_SLIP", 0.03)           # automatic exits: limit = trigger price minus this
SELL_LIMIT_FALLBACK_S = _f("SELL_LIMIT_FALLBACK_S", 120)  # unfilled this long -> market sell (0 = strict, never)
LIVE_SLIPPAGE_BPS = int(_f("LIVE_SLIPPAGE_BPS", 300))
HALT_HEARTBEAT_S = _f("HALT_HEARTBEAT_S", 120.0)         # collector heartbeat older than this halts entries
QUOTE_FAIL_MAX = int(_f("QUOTE_FAIL_MAX", 3))            # this many failed quotes...
QUOTE_FAIL_WINDOW_MIN = _f("QUOTE_FAIL_WINDOW_MIN", 10.0)  # ...inside this window...
QUOTE_FAIL_PAUSE_MIN = _f("QUOTE_FAIL_PAUSE_MIN", 15.0)    # ...pause entries this long

# --- live execution (bot/executor.py LiveExecutor). Only these desks may ever be set to live. ---------------------
LIVE_DESKS = tuple(x for x in os.environ.get("LIVE_DESKS", "lab-4").split(",") if x)
LIVE_MAX_PRICE_MOVE = _f("LIVE_MAX_PRICE_MOVE", 0.03)      # skip a live buy when the quote is this much worse than the signal
LIVE_SELL_SLIPPAGE = (1500, 2500, 4000)                     # sell retries: rising slippage caps (bps)
LIVE_STUCK_RETRY_S = _f("LIVE_STUCK_RETRY_S", 60.0)         # a stuck sell is retried this often
LIVE_HARD_STOP_WALLET_SOL = _f("LIVE_HARD_STOP_WALLET_SOL", 0.2)  # wallet value (SOL + open positions at cost) under this halts live
KEYCHAIN_SERVICE = "memecoin-bot"
KEYCHAIN_ACCOUNT = "live-wallet"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
# fast exit watcher (bot/watch.py): real sell quotes on held dryrun/live positions, independent of the paper exit
WATCH_EVERY = _f("WATCH_EVERY", 3.0)
WATCH_LIQ_DROP = _f("WATCH_LIQ_DROP", 0.5)        # pool liquidity down this much since entry: exit
WATCH_STOP_DEFAULT = _f("WATCH_STOP_DEFAULT", 0.15)  # when the desk has no stop_loss setting
# live entry checks (bot/watch.py entry_check): sell-back quote at entry size
ENTRY_MAX_SELL_IMPACT = _f("ENTRY_MAX_SELL_IMPACT", 0.03)
ENTRY_MAX_ROUNDTRIP_LOSS = _f("ENTRY_MAX_ROUNDTRIP_LOSS", 0.04)
WATCH_ON = os.environ.get("WATCH_ON", "1") == "1"
ENTRY_CHECK = os.environ.get("ENTRY_CHECK", "1") == "1"
# never a memecoin: wrapped SOL, stablecoins and liquid-staked SOL (by mint), and anything else using their tickers
# (impostor tokens named "WSOL" etc. were bought by lab-4). Discovery skips the mints; no desk opens either.
EXCLUDED_MINTS = frozenset({
    "So11111111111111111111111111111111111111112",   # wSOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
    "2b1kV6DkPAnxd5ixfnxCpjxmKwqjjaYmCZfHsFu24GXo",  # PYUSD
    "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So",   # mSOL
    "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn",  # JitoSOL
    "jupSoLaHXQiZZTSfEWMTRRgpnyFm8f6sZdosWBjx93v",   # jupSOL
    "bSo13r4TkiE4KumL71LsHTPpL2euBYLFx6h9HP3piy1",   # bSOL
})
EXCLUDED_SYMBOLS = frozenset({"SOL", "WSOL", "USDC", "USDT", "PYUSD", "USDS", "USD1", "MSOL", "JITOSOL", "JUPSOL",
                              "BSOL", "INF", "BNSOL", "STSOL", "JSOL", "HSOL"})


def excluded(mint, symbol=None):
    return mint in EXCLUDED_MINTS or (symbol or "").strip().upper().lstrip("$") in EXCLUDED_SYMBOLS
# Migrating (memecoins): a desk may be switched to live only with a Leaderboard readiness score of at least
# MIGRATE_MIN_SCORE; a live desk whose score falls under MIGRATE_WITHDRAW_SCORE is put back to dryrun automatically.
MIGRATE_MIN_SCORE = int(_f("MIGRATE_MIN_SCORE", 60))
MIGRATE_WITHDRAW_SCORE = int(_f("MIGRATE_WITHDRAW_SCORE", 55))
MIGRATE_CHECK_EVERY = _f("MIGRATE_CHECK_EVERY", 60)
# live wallet balance cache (bot/live.py LiveExecutor.balance): RPC read every BAL_REFRESH_S, backoff on errors,
# a buy may use a cached value up to BAL_MAX_STALE_S old (minus buys still in flight)
BAL_REFRESH_S = _f("BAL_REFRESH_S", 20)
BAL_MAX_STALE_S = _f("BAL_MAX_STALE_S", 60)
# live-only minimum pool liquidity per desk (USD): live (and that desk's dryrun) entries under it are skipped as
# "live liquidity floor". Paper is unchanged. lab-4: $15k (approved 2026-12-09 after the CAESER pool pull).
LIVE_MIN_LIQ_USD = {k: v for k, v in {"lab-4": _f("LIVE_MIN_LIQ_USD_LAB4", 15000)}.items() if v}
# a lab desk that has been trading on paper this many hours without a single paper trade (shadow trades don't count)
# is retired automatically, freeing its slot for the next idea. Never: desks in live/dryrun mode or holding positions.
# Retired desks stay in the hypotheses table (status 'retired', params and history kept) and can be restored.
RETIRE_ZERO_TRADE_H = _f("RETIRE_ZERO_TRADE_H", 12.0)
# ...and one with this many paper trades or fewer once it has run RETIRE_ZERO_TRADE_H hours, unless it is in profit
# (closed paper P/L after fees > 0) or wins at least RETIRE_KEEP_WINRATE of its closed trades (with >= 5 closed).
RETIRE_MAX_TRADES = int(_f("RETIRE_MAX_TRADES", 25))
RETIRE_KEEP_WINRATE = _f("RETIRE_KEEP_WINRATE", 0.60)
# hard cap on how long any position is held, for every strategy and mode (paper, dryrun, live). Khadas 2026-12-09:
# "never hold for more than 8 minutes". Memecoins only; 0 = no cap (crypto swing desks hold hours by design).
MAX_HOLD_MIN_HARD = _f("MAX_HOLD_MIN_HARD", 0.0)  # rolled back by Khadas 2026-12-09 (was 8 on memecoins); 0 = off
# Strategy audit 2026-12-10: desks that lost with no edge after costs make no new paper buys. Their signals are still
# followed as shadow trades ("desk paused"), so the record keeps growing and a desk can be switched back on by
# removing it here (or PAUSED_DESKS= in the environment). Lab desks built on them are not affected.
#   memecoin volume_spike  -0.85 SOL / 43 trades, ~0 without its one rug; replay of its own exits -5% a trade
#   memecoin early_launch  -2.1 SOL / 17 trades, 27% of buys rugged
#   crypto trend_follow    -9.7 USDT / 25 trades, loses at every candle speed tested
#   crypto range_breakout  -12.2 USDT / 29 trades, consistency 0
PAUSED_DESKS = frozenset(x for x in os.environ.get(
    "PAUSED_DESKS", "trend_follow,range_breakout" if CRYPTO else "volume_spike,early_launch").split(",") if x)
# at most this many live lab desks built on the same base desk: 5 of 5 slots were early_launch variants (one bet, 5 times)
LAB_MAX_PER_BASE = int(_f("LAB_MAX_PER_BASE", 3))
