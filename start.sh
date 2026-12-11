#!/usr/bin/env bash
# ./start.sh        live mode: real Solana data, paper trading only (no wallet, no real orders)
# ./start.sh crypto crypto mode: major coins from Binance, paper trading in USDT (dashboard on :8051)
# ./start.sh demo   demo mode: simulated data
# ./start.sh 247    24/7: both modes, Mac kept awake, dead processes restarted, starts again at login
# ./start.sh stop   stop everything started from this folder
# Logs go to logs/. Ctrl+C stops everything.
set -e
cd "$(dirname "$0")"
mkdir -p logs data
AGENT=com.quantling.keeper
PLIST="$HOME/Library/LaunchAgents/$AGENT.plist"
if [ "$1" = "247" ]; then
  [ -d .venv ] || { python3 -m venv .venv; .venv/bin/pip install -q -r requirements.txt; }
  mkdir -p "$HOME/Library/LaunchAgents"
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$AGENT</string>
  <key>ProgramArguments</key><array><string>$PWD/.venv/bin/python</string><string>-m</string><string>bot.supervisor</string></array>
  <key>WorkingDirectory</key><string>$PWD</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>AbandonProcessGroup</key><true/>
  <key>StandardOutPath</key><string>$PWD/logs/supervisor.log</string>
  <key>StandardErrorPath</key><string>$PWD/logs/supervisor.log</string>
</dict></plist>
EOF
  launchctl bootout "gui/$(id -u)/$AGENT" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
  echo "24/7 keeper on: memecoins http://127.0.0.1:8050 · crypto http://127.0.0.1:8051 (log: logs/supervisor.log)"
  echo "It starts at login and restarts anything that stops. './start.sh stop' turns it all off."
  exit 0
fi
if [ "$1" = "stop" ]; then
  launchctl bootout "gui/$(id -u)/$AGENT" 2>/dev/null || true   # the keeper first, or it would restart everything
  pkill -f -- "-m bot\.supervisor" || true
  pkill -if -- "-m (bot\.(collector|rescreen|trader|executor|optimizer|research|news|tracker|smartmoney|timemachine|alerts|demo|crypto|pipeline)|dashboard\.app)" || true
  echo "stopped"; exit 0
fi
if [ ! -d .venv ]; then python3 -m venv .venv; fi
.venv/bin/pip install -q -r requirements.txt
PIDS=()
LOGP=""
if [ "$1" = "crypto" ]; then
  export BOT_DB="$PWD/data/crypto.db" BOT_MARKET=crypto BOT_PORT=8051
  WORKERS="crypto trader optimizer research news timemachine"
  LOGP="crypto-"
elif [ "$1" = "demo" ]; then
  export BOT_DB="$PWD/data/demo.db"
  WORKERS="demo"
else
  export BOT_DB="$PWD/data/bot.db"
  WORKERS="collector rescreen trader executor optimizer research tracker smartmoney timemachine alerts pipeline"
fi
for w in $WORKERS; do
  .venv/bin/python -m bot.$w > "logs/$LOGP$w.log" 2>&1 &
  PIDS+=($!)
done
trap 'kill "${PIDS[@]}" 2>/dev/null' EXIT
sleep 1
( sleep 2; open "http://127.0.0.1:${BOT_PORT:-8050}/#overview" 2>/dev/null || true ) &
echo "Running: $WORKERS + dashboard on http://127.0.0.1:${BOT_PORT:-8050} (logs in ./logs). Ctrl+C to stop."
.venv/bin/python -m dashboard.app
