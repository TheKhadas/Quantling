# Quantling (Python, paper trading)

A self-tuning paper-trading platform with two modes: **Memecoins** (new Solana tokens, `./start.sh`, dashboard on http://127.0.0.1:8050) and **Crypto** (major coins from Binance public data in USDT, `./start.sh crypto`, dashboard on http://127.0.0.1:8051). The toggle in the dashboard header switches between them.


A Solana memecoin research and paper-trading bot whose strategies retune their own settings.
**Paper mode only. No wallet, no real funds.** Separate from the Node bot in `../memecoin-bot`.

## Run it

```bash
./start.sh
```

The first run creates a `.venv` and installs FastAPI and Uvicorn. The dashboard opens at
http://127.0.0.1:8050 (the Node bot's dashboard stays on port 3000).

Right now the data is **simulated** by `bot/demo.py`. The real collector, strategies and
optimizer replace the demo in the next steps.

## Dashboard screens

- **Overview**: paper equity, profit and loss, equity chart per strategy, strategy table
- **Live diagram**: the pipeline as a diagram. Dots move along the arrows as events happen,
  boxes light up, and a live feed lists every action.
- **Trades**: every paper buy and sell
- **Tokens**: tokens discovered and why unsafe ones were rejected
- **Self-tuning**: every settings change the optimizer tried, and whether it was promoted

## Layout

```
bot/db.py          SQLite schema shared by everything (data/bot.db)
bot/demo.py        simulated activity (temporary)
dashboard/app.py   FastAPI server + JSON API
dashboard/static/  the web page (plain HTML/CSS/JS, no internet needed)
```

## Manual commands

```bash
.venv/bin/python -m bot.demo --reset   # wipe and restart the simulated data
.venv/bin/python -m dashboard.app      # dashboard only
pkill -f bot.demo; pkill -f dashboard.app   # stop both
```

## Live mode processes (`./start.sh`)

- `bot.collector`: finds new tokens (DexScreener, GeckoTerminal, pump.fun), snapshots price and volume
  every 15s, runs the first safety checks.
- `bot.rescreen`: re-checks rejected coins every few minutes. A coin that now passes the normal checks
  must also pass extra screening (top-holder concentration and a RugCheck report) before it is revived
  and goes back on the watchlist. Coins with hard red flags (freeze authority, honeypot, RugCheck
  danger) or 12 failed re-checks are dropped for good. Settings are in `bot/config.py`.
- `dashboard.app`: the web dashboard on http://127.0.0.1:8050
- `bot.trader`: paper trader. Runs 3 strategies (volume spike, momentum breakout, early launch) on
  every fresh snapshot, with take profit, stop loss, trailing stop and a time limit. Each strategy has
  its own 10 SOL paper balance and buys 0.5 SOL per trade, with fees and slippage simulated.
- `bot.optimizer`: self-tuning. Every 30 min it searches for better settings on the first 70% of the
  last 6h of data and only promotes them if they also do better on the last 30%, which the search
  never saw. It waits until enough data has been collected.

Other commands:

```bash
./start.sh stop                              # stop all of the above
.venv/bin/python -m bot.backtest --hours 6   # how each strategy would have done on recorded data
.venv/bin/python -m bot.optimizer --once     # run one tuning pass now
```
