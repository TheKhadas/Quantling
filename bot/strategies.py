"""Trading strategies. Each one is a pure function of a token's snapshot history, so the
live paper trader and the backtester use exactly the same logic.

A snapshot is a dict with: ts, price_usd, liquidity_usd, vol_m5, vol_h1, buys_m5, sells_m5,
change_m5, change_h1, and pair_created_at (seconds, may be None).
"""
import math

from . import config

# Default settings. The self-tuning loop changes these within BOUNDS.
MEME_DEFAULTS = {
    "volume_spike": {
        "lookback": 8, "min_volume_mult": 3.0, "min_buy_ratio": 1.3,
        "take_profit": 0.35, "stop_loss": 0.15, "trailing_stop": 0.12, "max_hold_min": 30,
    },
    "momentum_breakout": {
        "lookback": 12, "breakout_pct": 0.10, "min_change_h1": 15.0,
        "take_profit": 0.50, "stop_loss": 0.18, "trailing_stop": 0.15, "max_hold_min": 45,
    },
    "early_launch": {
        "max_age_min": 30, "min_liquidity": 15000, "min_buy_ratio": 1.5,
        "take_profit": 0.80, "stop_loss": 0.25, "trailing_stop": 0.20, "max_hold_min": 60,
    },
}

# (low, high, is_int) search ranges for the optimizer.
MEME_BOUNDS = {
    "lookback": (3, 30, True),
    "min_volume_mult": (1.5, 8.0, False),
    "min_buy_ratio": (1.0, 3.0, False),
    "breakout_pct": (0.03, 0.40, False),
    "min_change_h1": (0.0, 100.0, False),
    "max_age_min": (5, 120, True),
    "min_liquidity": (10000, 100000, True),
    "take_profit": (0.10, 2.0, False),
    "stop_loss": (0.05, 0.50, False),
    "trailing_stop": (0.05, 0.50, False),
    "max_hold_min": (5, 240, True),
}
if config.MAX_HOLD_MIN_HARD and not config.CRYPTO:  # the optimizer/research never propose holding longer than the hard cap
    MEME_BOUNDS["max_hold_min"] = (min(5, int(config.MAX_HOLD_MIN_HARD)), int(config.MAX_HOLD_MIN_HARD), True)


def max_hold(p):
    """A strategy's hold limit in minutes, never above the hard cap."""
    v = (p or {}).get("max_hold_min") or 60
    return min(v, config.MAX_HOLD_MIN_HARD) if config.MAX_HOLD_MIN_HARD else v

# Major coins move far less than memecoins, so targets and stops are in tenths of a percent.
CRYPTO_DEFAULTS = {
    "trend_follow": {  # on 5-minute candles (fast/slow are counted in candles): 1-minute crossings were mostly noise
        "bar_min": 5, "fast": 6, "slow": 20, "min_trend_pct": 0.5,
        "take_profit": 0.025, "stop_loss": 0.012, "trailing_stop": 0.01, "trail_activate": 0.01, "max_hold_min": 360,
    },
    "mean_reversion": {
        "lookback": 40, "band_k": 2.2, "min_drop_m5": 0.4,
        "take_profit": 0.008, "stop_loss": 0.012, "trailing_stop": 0.005, "trail_activate": 0.005, "max_hold_min": 90,
    },
    "range_breakout": {
        "lookback": 45, "breakout_pct": 0.002, "min_volume_mult": 2.0,
        "take_profit": 0.025, "stop_loss": 0.01, "trailing_stop": 0.008, "trail_activate": 0.008, "max_hold_min": 180,
    },
}
CRYPTO_BOUNDS = {
    "fast": (2, 12, True),   # trend_follow, in 5-minute candles
    "slow": (8, 30, True),
    "min_trend_pct": (0.0, 1.0, False),
    "lookback": (10, 85, True),
    "band_k": (1.2, 3.5, False),
    "min_drop_m5": (0.0, 2.0, False),
    "breakout_pct": (0.0, 0.01, False),
    "min_volume_mult": (1.0, 5.0, False),
    "take_profit": (0.003, 0.12, False),
    "stop_loss": (0.002, 0.06, False),
    "trailing_stop": (0.002, 0.04, False),
    "trail_activate": (0.002, 0.05, False),
    "max_hold_min": (10, 2880, True),  # up to 2 days: swing trades, where the 0.2% round trip matters less
}
DEFAULTS = CRYPTO_DEFAULTS if config.CRYPTO else MEME_DEFAULTS
BOUNDS = CRYPTO_BOUNDS if config.CRYPTO else MEME_BOUNDS


def _sma(vals):
    return sum(vals) / len(vals) if vals else 0.0


def _ratio_ok(s, need):
    """Buy/sell check. History rows (1-minute candles) have no buy/sell counts: the check is skipped there,
    so history tunes everything else and the live data alone decides the buy-ratio threshold."""
    return s.get("buys_m5") is None and s.get("hist") or _ratio(s) >= need


def _ratio(s):
    return (s.get("buys_m5") or 0) / max(1, s.get("sells_m5") or 0)


def bars(hist, bar_min):
    """Closing prices of the finished candles of bar_min minutes in a snapshot history (the current candle is left out),
    and whether 'now' is the first snapshot of a new candle (so a crossing is acted on once, when the candle closes)."""
    w = bar_min * 60
    cur = int(hist[-1]["ts"] // w)
    closes, last = [], None
    for h in hist[:-1]:
        b = int(h["ts"] // w)
        if b >= cur:
            break
        px = h.get("price_usd") or 0
        if b != last:
            closes.append(px)
            last = b
        else:
            closes[-1] = px
    fresh = len(hist) >= 2 and int(hist[-2]["ts"] // w) < cur
    return closes, fresh


def lookback(name, p):
    """Snapshots a strategy needs to see (the backtester slices history to this)."""
    if name == "trend_follow" and config.CRYPTO:
        bm = int(p.get("bar_min", 1))
        return (int(p["slow"]) + 3) * bm * max(1, round(60 / config.SNAPSHOT_EVERY))
    if name.startswith("lab"):
        return FEATURE_WINDOW
    return config.HIST_WINDOW


def entry_signal(name, p, hist):
    """hist: list of snapshots for one token, oldest first, last one is 'now'.
    Returns a short reason string if the strategy wants to buy, else None."""
    if not hist:
        return None
    if name.startswith("lab"):  # a strategy invented by the research brain
        return rule_signal(p, hist)
    now = hist[-1]
    price = now.get("price_usd")
    if not price or price <= 0:
        return None

    if name == "volume_spike":
        prev = hist[-1 - int(p["lookback"]):-1]
        if len(prev) < max(3, int(p["lookback"]) // 2):
            return None
        avg = sum(s.get("vol_m5") or 0 for s in prev) / len(prev)
        if avg <= 0:
            return None
        mult = (now.get("vol_m5") or 0) / avg
        if mult >= p["min_volume_mult"] and (now.get("change_m5") or 0) > 0 and _ratio_ok(now, p["min_buy_ratio"]):
            return f"5m volume {mult:.1f}x average, buys/sells {_ratio(now):.1f}"

    elif name == "momentum_breakout":
        prev = hist[-1 - int(p["lookback"]):-1]
        if len(prev) < max(3, int(p["lookback"]) // 2):
            return None
        hi = max(s.get("price_usd") or 0 for s in prev)
        if hi > 0 and price >= hi * (1 + p["breakout_pct"]) and (now.get("change_h1") or 0) >= p["min_change_h1"]:
            return f"broke {100 * (price / hi - 1):.0f}% above recent high, 1h {now.get('change_h1') or 0:.0f}%"

    elif name == "early_launch":
        created = now.get("pair_created_at")
        if not created:
            return None
        age_min = (now["ts"] - created) / 60
        if 0 <= age_min <= p["max_age_min"] and (now.get("liquidity_usd") or 0) >= p["min_liquidity"] \
                and _ratio_ok(now, p["min_buy_ratio"]) and (now.get("change_m5") or 0) > 0:
            return f"pair {age_min:.0f} min old, liq ${now.get('liquidity_usd') or 0:,.0f}"

    # ---- major coins (one snapshot per minute) ----
    elif name == "trend_follow":
        fast, slow, bm = int(p["fast"]), int(p["slow"]), int(p.get("bar_min", 1))
        if fast >= slow:
            return None
        if bm > 1:
            px, fresh = bars(hist, bm)
            if not fresh:
                return None
        else:
            px = [h.get("price_usd") or 0 for h in hist]
        if len(px) < slow + 2:
            return None
        f_now, s_now = _sma(px[-fast:]), _sma(px[-slow:])
        f_prev, s_prev = _sma(px[-fast - 1:-1]), _sma(px[-slow - 1:-1])
        if f_prev <= s_prev and f_now > s_now and (now.get("change_h1") or 0) >= p["min_trend_pct"]:
            unit = f" ({bm}-min candles)" if bm > 1 else " (1-min)"
            return f"{fast}-candle average crossed above {slow}-candle{unit}, 1h {now.get('change_h1') or 0:+.2f}%"

    elif name == "mean_reversion":
        n = int(p["lookback"])
        if len(hist) < n + 1:
            return None
        px = [h.get("price_usd") or 0 for h in hist[-n - 1:-1]]
        mean = _sma(px)
        sd = (sum((x - mean) ** 2 for x in px) / len(px)) ** 0.5
        if sd > 0 and price < mean - p["band_k"] * sd and (now.get("change_m5") or 0) <= -p["min_drop_m5"]:
            return f"{(mean - price) / sd:.1f} std below {n}m average, 5m {now.get('change_m5') or 0:+.2f}%"

    elif name == "range_breakout":
        n = int(p["lookback"])
        prev = hist[-n - 1:-1]
        if len(prev) < n:
            return None
        hi = max(h.get("price_usd") or 0 for h in prev)
        vols = [h.get("vol_m5") or 0 for h in prev]
        avg_v = _sma(vols)
        mult = (now.get("vol_m5") or 0) / avg_v if avg_v else 0
        if hi > 0 and price >= hi * (1 + p["breakout_pct"]) and mult >= p["min_volume_mult"]:
            return f"broke {n}m high by {100 * (price / hi - 1):.2f}%, volume {mult:.1f}x"
    return None


def lp_draining(hist, window_s=150, drop=0.7):
    """Memecoins: liquidity fell by more than the price move explains, i.e. someone is taking liquidity out.
    In a constant-product pool the liquidity moves with the square root of the price, so a sell-off alone can't do it.
    hist: snapshots oldest first, the last one is now. Only 4% of pulls show this first (most empty the pool in one
    transaction), but those give 15-150 s of warning."""
    if config.CRYPTO or not hist:
        return False
    now = hist[-1]
    l1, p1 = now.get("liquidity_usd"), now.get("price_usd")
    if not l1 or not p1 or l1 < 2000:  # under 2000 it is already pulled: exit_signal's "liquidity pulled" handles it
        return False
    for s in hist[-12:-1]:
        if now["ts"] - s["ts"] > window_s:
            continue
        l0, p0 = s.get("liquidity_usd"), s.get("price_usd")
        if l0 and p0 and l0 >= 10000 and l1 < drop * l0 * min(1.0, (p1 / p0) ** 0.5):
            return True
    return False


def sane_price(prev, cur):
    """Memecoins: a price jump up that the pool's liquidity doesn't back up is a feed glitch, not a real move
    (typically the feed briefly switches to another, empty pool: liquidity reads 0 and the price shows 10x).
    prev = the last snapshot that had a liquidity reading. In a constant-product pool the liquidity (both sides, in
    USD) moves with the square root of the price, so the price can't really rise more than (liquidity ratio)^2;
    1.5x slack is allowed. Only gains are capped: drops are always believed (a missed stop is the worse error)."""
    p1 = (cur or {}).get("price_usd")
    if config.CRYPTO or not prev or not p1:
        return p1
    p0, l0, l1 = prev.get("price_usd"), prev.get("liquidity_usd"), cur.get("liquidity_usd")
    if not p0 or p0 <= 0 or not l0 or l0 <= 0 or p1 <= p0 * 1.3:
        return p1
    if not l1 or l1 <= 0:
        return p0  # no liquidity reading behind the jump: keep the last price we can trust
    if l1 > 4 * l0:
        # liquidity can't really quadruple between two readings: the feed switched to another pool (audit 2026-12-10:
        # a shadow trade booked +28,700x this way, and the exit learner chased such spikes to a +200% take profit)
        return p0
    return min(p1, max(p0, p0 * (l1 / l0) ** 2 * 1.5))


DEAD_POOL_S = 45      # liquidity has read exactly 0 for at least this long...
DEAD_POOL_READS = 2   # ...over at least this many readings, after a real reading of DEAD_POOL_LIQ or more
DEAD_POOL_LIQ = 2000


def pool_dead(hist):
    """Memecoins: the pool was pulled. After a pull the feed keeps the old price with liquidity 0, so without this the
    price looks fine (shadow trades and the exit learner booked rugs as wins, e.g. SAH +95% on an empty pool).
    A single 0 is a glitch; 0 for DEAD_POOL_S after real liquidity is a pull. Missing readings (None) are skipped."""
    if config.CRYPTO or not hist:
        return False
    zeros, first = 0, None
    for s in reversed(hist):
        liq = s.get("liquidity_usd")
        if liq is None:
            continue
        if liq > 0:
            return zeros >= DEAD_POOL_READS and liq >= DEAD_POOL_LIQ and hist[-1]["ts"] - first >= DEAD_POOL_S
        zeros, first = zeros + 1, s["ts"]
    return False


def coherent(p):
    """Settings with contradictions removed: a trailing stop that only arms above the take profit can never fire
    (the crypto tuner promoted trail_activate 3.1% with take profit 1.4%), so it arms at half the take profit."""
    if p and p.get("trail_activate") is not None and p.get("take_profit") and p["trail_activate"] >= p["take_profit"]:
        p = dict(p, trail_activate=round(p["take_profit"] / 2, 4))
    return p


# ---------------- direction: long (buy, sell later) or short (sell, buy back later; crypto paper only) ----------------
def is_short(p):
    return bool(p) and p.get("side") == "short"


def side_of(p):
    return "short" if is_short(p) else "long"


def best(p, a, b):
    """The best price seen so far for this direction: highest for a long, lowest for a short (peak_price holds it)."""
    vals = [x for x in (a, b) if x and x > 0]
    if not vals:
        return a or b
    return min(vals) if is_short(p) else max(vals)


def open_fill(p, price, size, liq):
    return fill_price(price, size, liq, "sell" if is_short(p) else "buy")


def close_fill(p, price, size, liq):
    return fill_price(price, size, liq, "buy" if is_short(p) else "sell")


def gross(p, entry, price):
    """Move in our favour: +1% when a long's price rose 1% or a short's price fell 1%."""
    return (1 - price / entry) if is_short(p) else (price / entry - 1)


def trade_pnl(p, size, entry_fill, exit_fill, hours=0.0):
    """Profit of one position. A short pays the borrow/funding cost and can never lose more than its loss cap."""
    if not is_short(p):
        return size * (exit_fill / entry_fill - 1)
    pnl = size * (1 - exit_fill / entry_fill) - size * config.SHORT_FUNDING_H * max(0.0, hours)
    return max(pnl, -size * config.SHORT_MAX_LOSS)


def _mirror(p, pos, snap):
    """A short seen as a long: prices mirrored around the entry, so every exit rule below works unchanged."""
    e = pos["entry_price"]
    m = lambda x: 2 * e - x if x else x
    return dict(pos, peak_price=m(pos.get("peak_price") or e)), dict(snap, price_usd=m(snap.get("price_usd")))


def exit_signal(p, pos, snap):
    """pos: dict with entry_ts, entry_price, peak_price. Returns exit reason or None."""
    price = snap.get("price_usd")
    if not price:
        return None
    if is_short(p):
        if price >= pos["entry_price"] * (1 + config.SHORT_MAX_LOSS):
            return "short loss cap"
        pos, snap = _mirror(p, pos, snap)
        price = snap["price_usd"]
    ret = price / pos["entry_price"] - 1
    if ret >= p["take_profit"]:
        return "take profit"
    if ret <= -p["stop_loss"]:
        return "stop loss"
    peak = max(pos.get("peak_price") or pos["entry_price"], price)
    if peak > pos["entry_price"] * (1 + p.get("trail_activate", 0.05)) and price <= peak * (1 - p["trailing_stop"]):
        return "trailing stop"
    arm = p.get("be_arm", config.BE_ARM)
    if arm and peak >= pos["entry_price"] * (1 + arm) and price <= pos["entry_price"] * (1 + p.get("be_floor", config.BE_FLOOR)):
        return "break-even stop"  # it was up nicely and has fallen back to entry: don't let a winner turn into a loser
    if (snap["ts"] - pos["entry_ts"]) / 60 >= max_hold(p):
        return "time exit" if max_hold(p) == p.get("max_hold_min") else f"max hold {config.MAX_HOLD_MIN_HARD:g} min"
    liq = snap.get("liquidity_usd")
    if liq is not None and 0 < liq < 2000:  # a 0 reading is a glitch; a real pull also crashes the price (stop loss)
        return "liquidity pulled"
    return None


def partial_signal(p, pos, price):
    """True when it's time to sell part of the position (once per trade): bank some profit before a possible rug."""
    at = p.get("partial_at", config.PARTIAL_AT)
    if is_short(p) and price:
        price = 2 * pos["entry_price"] - price
    return bool(at) and bool(price) and not pos.get("partial") and price >= pos["entry_price"] * (1 + at)


def partial_frac(p):
    return p.get("partial_frac", config.PARTIAL_FRAC)


def fill_price(price, size_sol, liquidity_usd, side, sol_usd=None, fee=None):
    """Price after fee and a simple slippage model (bigger trade vs pool = worse price).
    In crypto mode liquidity_usd is a depth proxy, so the impact is tiny and the fee dominates."""
    sol_usd = config.UNIT_USD if sol_usd is None else sol_usd
    fee = config.FEE if fee is None else fee
    if not liquidity_usd or liquidity_usd <= 0:
        impact = 0.0 if config.CRYPTO else 0.01  # no reading (a data glitch, not an empty pool): assume a normal fill
    else:
        x = (size_sol * sol_usd) / liquidity_usd
        impact = min(0.5, x)  # constant-product approximation for small trades
        if side == "sell" and not config.CRYPTO and x >= 0.2:
            # a drained pool (a liquidity pull): sell into what is left. Constant product, quote side = half the
            # liquidity: you get Q/(Q+V) of the position's value, which goes to 0 as the pool empties (no 50% floor)
            impact = min(1.0, 2 * x / (1 + 2 * x))
    adj = fee + impact
    return price * (1 + adj) if side == "buy" else price * (1 - adj)


def clamp(params):
    out = {}
    for k, v in params.items():
        if k in BOUNDS:
            lo, hi, is_int = BOUNDS[k]
            v = min(hi, max(lo, v))
            v = int(round(v)) if is_int else round(float(v), 4)
        out[k] = v
    return coherent(out)


def isfinite(x):
    return x is not None and not (isinstance(x, float) and (math.isnan(x) or math.isinf(x)))


# ---------------- research brain: market features and rule-based strategies ----------------
# label, unit. Each is computed from a token's recent snapshots, the same way live and in backtests.
FEATURES = {
    "change_m5": ("5m price change", "%"),
    "change_h1": ("1h price change", "%"),
    "vol_mult": ("5m volume vs its recent average", "x"),
    "buy_ratio": ("buys per sell (5m)", "r"),
    "dist_hi": ("price vs recent high", "%"),
    "zscore": ("price vs recent average", "sd"),
    "trend": ("short-term vs longer average", "%"),
}
if not config.CRYPTO:
    FEATURES["liquidity"] = ("liquidity", "$")
    FEATURES["age_min"] = ("pair age", "min")
    FEATURES["p_rug"] = ("learned rug risk (model)", "p")  # only present while a model is active (bot/learner.py)
else:
    # Major coins: every feature is read from 5-minute candle closes, so research can screen ideas on months of
    # 5-minute candles (the bars table) and the live trader, on 1-minute snapshots, sees exactly the same numbers.
    # No volume in the candle history, so the volume and buy/sell features are left out.
    del FEATURES["vol_mult"], FEATURES["buy_ratio"]
    FEATURES.update({
        "ret_4h": ("4h price change", "%"),                      # trend / momentum
        "range_pos": ("position in its 4h range (0 low, 1 high)", "r"),  # range breakouts
        "squeeze": ("volatility now vs its 6h normal", "x"),      # volatility squeeze
        "rsi": ("RSI (14 five-minute candles)", "r"),             # mean reversion
        "rel_btc": ("4h change vs BTC", "%"),                     # relative strength rotation
        "btc_trend": ("BTC 4h change", "%"),                      # market backdrop
    })
BAR_S = 300
# snapshots (or candle points) features() needs: crypto reads 73 five-minute candles (6 h) from 1-minute snapshots
FEATURE_WINDOW = 400 if config.CRYPTO else config.HIST_WINDOW
CONTEXT = {"btc": {}}  # crypto: BTC 5-minute closes by candle start, filled by the trader / research


def bar_closes(hist, n):
    """Last n 5-minute closes from a history of 1-minute snapshots or 5-minute candles (newest is the current,
    possibly unfinished, candle), oldest first, plus the candle start of the newest."""
    out, last = [], None
    for h in reversed(hist):
        px = h.get("price_usd")
        if not px:
            continue
        b = int(h["ts"] // BAR_S)
        if b != last:
            if len(out) >= n:
                break
            out.append(px)
            last = b
    return out[::-1], (int(hist[-1]["ts"] // BAR_S) * BAR_S)


def _pct(a, b):
    return 100 * (a / b - 1) if a and b else None


def crypto_features(hist):
    closes, start = bar_closes(hist, 73)
    if len(closes) < 13:
        return None
    price = closes[-1]
    f = {"change_m5": _pct(price, closes[-2]), "change_h1": _pct(price, closes[-13])}
    w = closes[-49:]  # 4 h
    f["ret_4h"] = _pct(price, w[0]) if len(closes) >= 49 else None
    hi, lo = max(w), min(w)
    f["range_pos"] = (price - lo) / (hi - lo) if len(closes) >= 49 and hi > lo else None
    prev = closes[-31:-1]  # 2.5 h
    f["dist_hi"] = _pct(price, max(prev)) if len(prev) >= 10 else None
    m = sum(prev) / len(prev) if prev else 0
    sd = (sum((x - m) ** 2 for x in prev) / len(prev)) ** 0.5 if prev else 0
    f["zscore"] = (price - m) / sd if sd > 0 and len(prev) >= 10 else None
    f["trend"] = _pct(sum(closes[-5:]) / 5, m) if len(prev) >= 10 else None
    rets = [b / a - 1 for a, b in zip(closes, closes[1:]) if a]
    if len(rets) >= 72:
        def sd_(x):
            mu = sum(x) / len(x)
            return (sum((y - mu) ** 2 for y in x) / len(x)) ** 0.5
        base = sd_(rets[-72:])
        f["squeeze"] = sd_(rets[-12:]) / base if base > 0 else None
    else:
        f["squeeze"] = None
    if len(rets) >= 14:
        up = sum(r for r in rets[-14:] if r > 0)
        dn = -sum(r for r in rets[-14:] if r < 0)
        f["rsi"] = 100.0 if dn == 0 else 100 - 100 / (1 + up / dn)
    else:
        f["rsi"] = None
    btc = CONTEXT.get("btc") or {}
    b_now = btc.get(start) or btc.get(start - BAR_S)
    b_then = btc.get(start - 48 * BAR_S)
    f["btc_trend"] = _pct(b_now, b_then)
    f["rel_btc"] = f["ret_4h"] - f["btc_trend"] if f["ret_4h"] is not None and f["btc_trend"] is not None else None
    return f


def features(hist):
    """Market features at the last snapshot of hist (oldest first)."""
    now = hist[-1]
    price = now.get("price_usd")
    if not price:
        return None
    if config.CRYPTO:
        return crypto_features(hist)
    prev = hist[:-1][-30:]
    f = {"change_m5": now.get("change_m5"), "change_h1": now.get("change_h1")}
    vols = [s.get("vol_m5") or 0 for s in prev[-8:]]
    avg = sum(vols) / len(vols) if vols else 0
    f["vol_mult"] = (now.get("vol_m5") or 0) / avg if avg > 0 else None
    b = now.get("buys_m5")
    f["buy_ratio"] = (b or 0) / max(1, now.get("sells_m5") or 0) if b is not None else None
    px = [s["price_usd"] for s in prev if s.get("price_usd")]
    f["dist_hi"] = f["zscore"] = f["trend"] = None
    if len(px) >= 10:
        f["dist_hi"] = 100 * (price / max(px) - 1)
        m = sum(px) / len(px)
        sd = (sum((x - m) ** 2 for x in px) / len(px)) ** 0.5
        f["zscore"] = (price - m) / sd if sd > 0 else None
        f["trend"] = 100 * (sum(px[-5:]) / 5 / m - 1)
    if not config.CRYPTO:
        f["liquidity"] = now.get("liquidity_usd")
        created = now.get("pair_created_at")
        f["age_min"] = (now["ts"] - created) / 60 if created else None
        from . import learner  # self-learning: the active rug model's score is one more feature ideas can use
        pr = learner.score(f, now.get("ts"))
        if pr is not None:
            f["p_rug"] = pr
    return f


def snap_features(hist):
    """features() cached on the snapshot dict, so a backtest of many ideas computes each one once."""
    now = hist[-1]
    f = now.get("_f")
    if f is None:
        f = now["_f"] = features(hist) or {}
    return f


def rule_signal(p, hist):
    f = snap_features(hist)
    for feat, op, x in p["rules"]:
        v = f.get(feat)
        if v is None or not (v > x if op == ">" else v < x):
            return None
    base = p.get("base")
    why = "; ".join(describe_rule(r) for r in p["rules"]) or "no conditions (control)"
    if base:
        r = entry_signal(base, p, hist)
        return f"{r} + {why}" if r else None
    return why


def fmt_value(feat, x):
    unit = FEATURES.get(feat, ("", ""))[1]
    if unit == "%":
        return f"{x:+.2f}%" if config.CRYPTO else f"{x:+.1f}%"
    if unit == "$":
        return f"${x:,.0f}"
    if unit == "min":
        return f"{x:.0f} min"
    if unit == "x":
        return f"{x:.1f}x"
    if unit == "sd":
        return f"{x:+.1f} std"
    if feat == "rsi":
        return f"{x:.0f}"
    return f"{x:.2f}"


def describe_rule(r):
    feat, op, x = r
    return f"{FEATURES.get(feat, (feat,))[0]} {'above' if op == '>' else 'below'} {fmt_value(feat, x)}"
