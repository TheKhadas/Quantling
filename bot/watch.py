"""Fast checks on real Jupiter quotes for dryrun and live positions, independent of the paper trader.

exit_trigger: every WATCH_EVERY seconds per held position, quote a sell of what is held. Exit at once when there is
  no sell route, when the real sell value is down past the desk's stop_loss, or when the pool's liquidity fell
  WATCH_LIQ_DROP since entry (pulled or draining). API errors never trigger an exit.
entry_check: before a live/dryrun buy, quote buy then sell-back at entry size: skip when the sell-back has price impact
  above ENTRY_MAX_SELL_IMPACT or the immediate round trip loses more than ENTRY_MAX_ROUNDTRIP_LOSS.
"""
import json
import time

from . import config, quotes


def stop_of(trade):
    try:
        p = json.loads(trade["params"] or "{}")
        return float(p.get("stop_loss") or config.WATCH_STOP_DEFAULT)
    except (ValueError, TypeError, KeyError, IndexError):
        return config.WATCH_STOP_DEFAULT


def liq_drop(conn, mint, since):
    """Fraction the pool's liquidity fell from the first snapshot at/after `since` to the latest (None if unknown)."""
    a = conn.execute("SELECT liquidity_usd FROM snapshots WHERE mint=? AND ts>=? AND liquidity_usd IS NOT NULL "
                     "ORDER BY ts LIMIT 1", (mint, since - 120)).fetchone()
    b = conn.execute("SELECT liquidity_usd, ts FROM snapshots WHERE mint=? AND liquidity_usd IS NOT NULL ORDER BY ts DESC "
                     "LIMIT 1", (mint,)).fetchone()
    if not a or not b or not a[0] or time.time() - b[1] > 180:
        return None
    return 1 - b[0] / a[0]


def exit_trigger(conn, trade, cost_sol, amount_raw, quote_fn, entry_ts, bg=None, key=None):
    """-> (trigger text or None, info dict). quote_fn(inp, out, amount) -> quotes.quote result.
    The real sell quote decides; a liquidity drop alone exits only when the quote does not contradict it (a snapshot
    glitch with a healthy quote holds)."""
    info = {}
    if config.MAX_HOLD_MIN_HARD and entry_ts and time.time() - entry_ts >= config.MAX_HOLD_MIN_HARD * 60:
        return f"max hold {config.MAX_HOLD_MIN_HARD:g} min", info  # hard cap: sell now, whatever the quote says
    d = liq_drop(conn, trade["mint"], entry_ts)
    info["liq_drop"] = d
    pulled = d is not None and d >= config.WATCH_LIQ_DROP
    if bg is not None and amount_raw and int(amount_raw) > 0:  # quote from the worker thread; ask for the next one
        q = bg.take(key)
        bg.submit(key, trade["mint"], amount_raw)
        if q is None:
            return None, {"pending": True}
    else:
        q = quote_fn(trade["mint"], quotes.SOL_MINT, int(amount_raw)) if amount_raw and int(amount_raw) > 0 else None
    info["quote"] = q["status"] if q else None
    if q and q["status"] == "no_route":
        return "no sell route", info
    ret = None
    if q and q["status"] == "ok":
        val = int(q["data"]["outAmount"]) / 1e9
        ret = val / cost_sol - 1 if cost_sol else 0
        info.update(value=val, ret=ret)
        stop = stop_of(trade)
        if ret <= -stop:
            return f"real sell value {100 * ret:+.1f}% (stop -{100 * stop:.0f}%)", info
    if pulled and (ret is None or ret < -0.05):
        return f"liquidity down {100 * d:.0f}% since entry", info
    return None, info


def entry_check(mint, size_sol, quote_fn, buy_quote=None):
    """-> (ok, why, info). Quotes SOL->coin at size (or reuses buy_quote), then coin->SOL for what came out."""
    lam = int(size_sol * 1e9)
    b = buy_quote or quote_fn(quotes.SOL_MINT, mint, lam)
    if b["status"] != "ok":
        return (b["status"] == "error"), f"buy quote {b['status']}", {"buy": b["status"]}
    out = int(b["data"]["outAmount"])
    s = quote_fn(mint, quotes.SOL_MINT, out)
    if s["status"] == "no_route":
        return False, "no sell-back route", {}
    if s["status"] != "ok":
        return True, "sell-back quote unavailable (not blocking)", {}
    imp = quotes.impact(s["data"]) or 0.0
    back = int(s["data"]["outAmount"]) / lam
    info = {"sell_impact": imp, "roundtrip": back - 1, "buy_out": out}
    if imp > config.ENTRY_MAX_SELL_IMPACT:
        return False, f"sell-back impact {100 * imp:.1f}% > {100 * config.ENTRY_MAX_SELL_IMPACT:.0f}%", info
    if back - 1 < -config.ENTRY_MAX_ROUNDTRIP_LOSS:
        return False, f"instant round trip {100 * (back - 1):+.1f}% (limit -{100 * config.ENTRY_MAX_ROUNDTRIP_LOSS:.0f}%)", info
    return True, None, info


class Background:
    """Watcher quotes fetched on a worker thread, so a slow quote never delays entries in the executor loop.
    submit() asks for a coin->SOL quote; take() returns it once it is in (and fresher than max_age seconds)."""
    def __init__(self, quote_fn, max_age=6.0):
        import threading
        self.quote_fn, self.max_age = quote_fn, max_age
        self.want, self.got = {}, {}
        self.lock = threading.Lock()
        self.ev = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def submit(self, key, mint, amount):
        with self.lock:
            self.want[key] = (mint, int(amount))
        self.ev.set()

    def take(self, key):
        with self.lock:
            v = self.got.pop(key, None)
        if v and time.time() - v[0] <= self.max_age:
            return v[1]
        return None

    def _run(self):
        while True:
            self.ev.wait(1.0)
            self.ev.clear()
            with self.lock:
                jobs, self.want = self.want, {}
            for key, (mint, amount) in jobs.items():
                try:
                    q = self.quote_fn(mint, quotes.SOL_MINT, amount)
                except Exception as e:  # never let the worker die
                    q = {"status": "error", "data": None, "error": type(e).__name__}
                with self.lock:
                    self.got[key] = (time.time(), q)
