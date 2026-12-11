# What drives the honest cost charge (2026-12-11)

## The charge itself
- Honest P/L charges every closed paper trade `rate × stake`. The rate comes from dryrun quotes: 32 buys and 20 sells. It works out to **5.25% per trade**.
- **One sell makes up almost all of it.** Kumar on lab-4 (order 131, 2026-12-10 11:44 UTC) was a paper take-profit at +39%. The real Jupiter sell quote returned 0.00003 SOL for 0.05 SOL in, a gap of −9,996 bps with 99.96% price impact.
  - DexScreener still showed $23.6k of liquidity at that moment. It read $0 one snapshot later.
  - The pool had already been drained on-chain, so the paper price was stale. This was a rug the paper fill could not see. It was not slippage.
- **Without that one sell, the real-vs-paper gap is about zero.** The average sell gap goes from −502 bps to about −2 bps. The trimmed "typical" round trip is 0.38%.
- **Priority fees are not part of this.** Dryrun does not model them. Fees are already in paper P/L: the DEX fee plus the network fee.
- **The metric is left unchanged.** One rug in 20 sells is a real risk. Trimming it out would game the number. With n = 20, the true rate could be anywhere from about 0.1% to 25%. More dryrun quotes (now flowing again) are the only honest way to narrow it.

## The lever that can be changed honestly: churn on trades with no edge
The data covers trades closed in the last 4 days (834 trades on main and lab desks), charged at the current 5.25%.

| EV at entry | trades | raw SOL | honest SOL | raw per trade |
|---|---|---|---|---|
| ≤ 0 | 307 | +0.36 | −2.85 | +0.6% |
| unknown (too little data) | 249 | −0.23 | −4.08 | −0.3% |
| > 0 | 278 | +4.47 | −0.63 | +4.4% |

Two thirds of all trades, about 556, had no positive expected value when they were opened. They earned about nothing raw, but they paid most of the cost charge.

Per day, keeping only the trades with EV > 0 beats taking every trade on every day. It is not one lucky outlier:

| day (UTC) | all: raw / honest | EV>0 only: raw / honest |
|---|---|---|
| 12-09 | +4.90 / −2.42 | +4.71 / **+0.86** |
| 12-10 | −1.82 / −3.24 | −1.48 / **−2.46** |
| 12-11 | +1.94 / −1.10 | +1.24 / **+0.96** |

Each trade's EV is computed from data that existed before the trade, so this comparison is effectively out of sample.

## Why those trades were taken
- The EV gate (`bot/ev.py`) is supposed to skip buys with EV ≤ 0. It had switched itself off.
- It did so because 22 skipped buys averaged +7.9% against +1.5% for real trades. The standard error on that difference is 11.1%, so the gap is 0.6 standard errors: noise.

## Change
- `ev.self_check` now turns the gate off only when the skipped buys beat real trades by more than 2 standard errors (`EV_GUARD_SE`), on 40 or more of them (`EV_GUARD_MIN`, up from 15). On today's data the gate stays on.
- Expected effect: about 37% fewer trades, and about +0.7 SOL/day honest at the current rate, if the next days look like the last four.
- Caveat: the freed exposure goes to other entries, so the real effect could differ. Check it on `/api/honest` after 2 to 3 days.

## Not changed (next candidates)
- **Unknown-EV trades (249, honest −4.08):** these are lab-209, momentum_breakout and volume_spike while EV has too little data. They could trade at minimum size until EV has data.
- **Liquidity band:** 20–50k pools made +10.7% raw per trade. Pools under 20k made −1.1% and 50–150k pools made −15%. This confirms the round-1 finding. It needs a walk-forward test before it becomes a filter.
