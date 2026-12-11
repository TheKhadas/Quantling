"""Crypto-mode checks, run in a child process by test_crypto_research.py (crypto mode is fixed at import time)."""
import os
import json
import random
import tempfile

d = tempfile.mkdtemp(prefix="quantling-crypto-tests-")
os.environ["BOT_DB"] = os.path.join(d, "crypto.db")
os.environ["BOT_MARKET"] = "crypto"

from bot import backtest, config, db, research, strategies  # noqa: E402

assert config.CRYPTO
for gone in ("vol_mult", "buy_ratio"):
    assert gone not in strategies.FEATURES, gone
for new in ("ret_4h", "range_pos", "squeeze", "rsi", "rel_btc", "btc_trend"):
    assert new in strategies.FEATURES, new

T0 = 1_700_000_000 // 300 * 300
# 1-minute snapshots and the 5-minute candles they make give the same 5-minute closes, hence the same features
mins = [{"ts": T0 + 60 * i, "price_usd": 100 + i * 0.1} for i in range(500)]
closes, start = strategies.bar_closes(mins, 80)
assert len(closes) == 80 and start == (T0 + 60 * 499) // 300 * 300
assert abs(closes[-1] - mins[-1]["price_usd"]) < 1e-9 and abs(closes[-2] - mins[-6]["price_usd"]) < 1e-9
candles = [{"ts": T0 + 300 * k + 290, "price_usd": 100 + (5 * k + 4) * 0.1} for k in range(100)]
f1, f2 = strategies.features(mins), strategies.features(candles)
for k in ("change_h1", "ret_4h", "range_pos", "rsi", "zscore"):
    assert f1[k] is not None and abs(f1[k] - f2[k]) < 1e-6, (k, f1[k], f2[k])
assert f1["rsi"] == 100.0 and f1["range_pos"] == 1.0  # straight line up
assert f1["btc_trend"] is None and f1["rel_btc"] is None  # no BTC context yet

conn = db.connect()
conn.execute("INSERT INTO tokens(mint, status) VALUES ('BTCUSDT','traded'), ('ETHUSDT','traded')")
rng = random.Random(1)
px = {"BTCUSDT": 50000.0, "ETHUSDT": 3000.0}
rows = []
for k in range(400):
    for m in px:
        o = px[m]
        c = o * (1 + rng.gauss(0, 0.003))
        rows.append((m, T0 + 300 * k, o, max(o, c) * 1.001, min(o, c) * 0.999, c))
        px[m] = c
conn.executemany("INSERT INTO bars(mint, ts, o, h, l, c) VALUES (?,?,?,?,?,?)", rows)
conn.commit()
hist = research.crypto_history(conn, T0, T0 + 300 * 400)
assert set(hist) == {"BTCUSDT", "ETHUSDT"} and len(hist["ETHUSDT"]) == 1200
up = rows[1]  # ETH's first candle: low and high come before the close, in the likely order
pts = hist["ETHUSDT"][:3]
assert pts[0]["_mid"] and pts[1]["_mid"] and not pts[2].get("_mid") and pts[2]["price_usd"] == up[5]
assert {pts[0]["price_usd"], pts[1]["price_usd"]} == {up[3], up[4]}
assert len(strategies.CONTEXT["btc"]) == 400
f = strategies.features(hist["ETHUSDT"])
assert f["btc_trend"] is not None and abs(f["rel_btc"] - (f["ret_4h"] - f["btc_trend"])) < 1e-9

# buys only at candle closes, never inside a candle
p = dict(take_profit=0.01, stop_loss=0.01, trailing_stop=0.005, trail_activate=0.005, max_hold_min=60, rules=[])
_, trades = backtest.simulate("lab", p, hist, cooldown_min=0)
assert trades and all(int(t["entry_ts"]) % 300 == 290 for t in trades)

# every strategy family turns into valid rules from the features' own distributions
dist = research.precompute(hist)
desks = {"trend_follow": {"take_profit": 0.02, "stop_loss": 0.01, "trailing_stop": 0.01, "trail_activate": 0.01,
                          "max_hold_min": 240, "fast": 3, "slow": 12, "min_trend_pct": 0.1, "bar_min": 5}}
seen = set()
for _ in range(300):
    src, base, rules, ex = research.family_idea(rng, dist, desks)
    seen.add(src)
    assert base is None and rules and ex
    assert all(r[0] in strategies.FEATURES and r[1] in "<>" for r in rules)
assert seen == {"family:" + n for n, _ in research.FAMILIES} | {"family:" + n + " (short)" for n, _ in research.SHORT_FAMILIES}, seen
kinds = {research.make_idea(rng, dist, [], [], desks)[0].split(":")[0] for _ in range(300)}
assert "family" in kinds and "filter" in kinds

# ---- paper shorts ----
L, S = {"side": "long"}, {"side": "short"}
assert strategies.is_short(S) and not strategies.is_short(L) and not strategies.is_short(None)
assert strategies.best(S, 100, 95) == 95 and strategies.best(L, 100, 95) == 100 and strategies.best(S, None, 90) == 90
assert strategies.open_fill(S, 100, 1, None) < 100 < strategies.close_fill(S, 100, 1, None)  # sell first, buy back: fee both ways
assert abs(strategies.trade_pnl(S, 100, 100, 90) - 10) < 1e-9            # price fell 10%: +10
assert abs(strategies.trade_pnl(S, 100, 100, 110) + 10) < 1e-9           # price rose 10%: -10
assert abs(strategies.trade_pnl(S, 100, 100, 100, hours=10) + 100 * config.SHORT_FUNDING_H * 10) < 1e-9  # funding cost
assert strategies.trade_pnl(S, 100, 100, 300) == -100 * config.SHORT_MAX_LOSS  # loss cap: never more than that
ex = dict(take_profit=0.05, stop_loss=0.02, trailing_stop=0.5, trail_activate=0.5, max_hold_min=600, side="short", be_arm=0)
pos = {"entry_ts": 0, "entry_price": 100.0, "peak_price": 100.0}
assert strategies.exit_signal(ex, pos, {"ts": 60, "price_usd": 94.9}) == "take profit"
assert strategies.exit_signal(ex, pos, {"ts": 60, "price_usd": 102.1}) == "stop loss"
assert strategies.exit_signal(ex, pos, {"ts": 60, "price_usd": 99.0}) is None
assert strategies.exit_signal(dict(ex, stop_loss=0.5), pos, {"ts": 60, "price_usd": 116}) == "short loss cap"
tr = dict(ex, trailing_stop=0.01, trail_activate=0.02)  # fell 3% (best 97), bounced over 1% off the low: trail out
assert strategies.exit_signal(tr, dict(pos, peak_price=97.0), {"ts": 60, "price_usd": 98.1}) == "trailing stop"
assert strategies.exit_signal(tr, dict(pos, peak_price=97.0), {"ts": 60, "price_usd": 97.5}) is None
# a steady fall: the short makes money, the same long loses
down = {"X": [{"ts": T0 + 60 * i, "price_usd": 100 * (1 - 0.0005 * i), "liquidity_usd": None} for i in range(600)]}
q = dict(take_profit=0.03, stop_loss=0.02, trailing_stop=0.5, trail_activate=0.5, max_hold_min=120, rules=[], be_arm=0)
ms, ts_ = backtest.simulate("lab", dict(q, side="short"), down, cooldown_min=0)
ml, tl = backtest.simulate("lab", q, down, cooldown_min=0)
assert ms["pnl_sol"] > 0 > ml["pnl_sol"] and all(t["reason"] == "take profit" for t in ts_[:-1])
# research keeps a short's side through mutations and treats it as a separate idea from the long
e = research.exits(rng, dict(q, side="short"))
assert e["side"] == "short" and research.idea_key(None, [["rsi", ">", 70]], "short") != research.idea_key(None, [["rsi", ">", 70]])
assert research.describe(None, [["rsi", ">", 70]], json.dumps({"side": "short"})).startswith("Short when")
print("OK")
