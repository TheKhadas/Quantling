"""Rug and honeypot style checks. Pure function so it is easy to test and tune."""
from . import config


def evaluate(pair, mint_info, top10_pct):
    """Return a list of human-readable reasons to reject. Empty list means the token passed."""
    flags = []
    if mint_info is None:
        flags.append("could not read mint account")
    else:
        if config.REJECT_MINT_AUTHORITY and mint_info.get("mint_authority"):
            flags.append("mint authority still enabled")
        if config.REJECT_FREEZE_AUTHORITY and mint_info.get("freeze_authority"):
            flags.append("freeze authority enabled")
    if pair is None:
        flags.append("no tradable pair found")
        return flags
    if (pair.get("liquidity_usd") or 0) < config.MIN_LIQUIDITY_USD:
        flags.append(f"liquidity below ${config.MIN_LIQUIDITY_USD:,.0f}")
    if pair.get("buys_m5", 0) < config.MIN_BUYS_M5 and pair.get("sells_m5", 0) == 0:
        flags.append("no recent trading")
    if pair.get("buys_m5", 0) > 20 and pair.get("sells_m5", 0) == 0:
        flags.append("buys but zero sells (possible honeypot)")
    if top10_pct is not None and top10_pct > config.MAX_TOP10_HOLDER_PCT:
        flags.append(f"top 10 holders own {top10_pct:.0f}%")
    return flags
