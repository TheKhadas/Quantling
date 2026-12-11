"""Real-money costs on a Solana memecoin swap that the old paper fills left out (memecoins only).

Jupiter platform fee per side (JUP_FEE_NEW_BPS on a coin whose pair is under JUP_NEW_TOKEN_H hours old, JUP_FEE_BPS
otherwise) plus a fixed network + priority fee per swap (NETWORK_FEE_SOL). Charged going forward only: the trade
record keeps it in trades.fee_sol and pnl_sol is net of it. Closed trades from before are left as they were.
"""
import time

from . import config


def ensure(conn):
    try:
        conn.execute("ALTER TABLE trades ADD COLUMN fee_sol REAL")
    except Exception:
        pass


def jup_bps(pair_created_at, now=None):
    """Platform fee in bps for a coin whose pair was created at pair_created_at (unix seconds; None = unknown = new)."""
    now = now or time.time()
    if not pair_created_at or now - pair_created_at < config.JUP_NEW_TOKEN_H * 3600:
        return config.JUP_FEE_NEW_BPS
    return config.JUP_FEE_BPS


def swap_fee(value_sol, pair_created_at, now=None):
    """SOL paid on one swap of value_sol: platform fee on the value plus the fixed network fee. 0 in crypto mode."""
    if config.CRYPTO:
        return 0.0
    return max(0.0, value_sol) * jup_bps(pair_created_at, now) / 1e4 + config.NETWORK_FEE_SOL
