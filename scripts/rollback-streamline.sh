#!/bin/zsh
# Undo the streamline (2026-12-11): smart-money copying + its gate back, bench back, rug checks back in their old
# places, routine events kept 3 days again. Keeps the strategy ladder (use rollback-ladder.sh for that).
# Events already pruned are not restored (they were routine chatter). Run from anywhere.
set -e
cd "$(dirname "$0")/.."
B=backups/streamline-1448
cp $B/bot/*.py bot/
cp $B/dashboard/*.py dashboard/
cp $B/dashboard/static/* dashboard/static/
cp $B/tests/*.py tests/
rm -f bot/deskstatus.py tests/test_deskstatus.py tests/test_ruggate.py
for m in "bot.trader" "bot.timemachine" "dashboard.app"; do
  pid=$(ps ax -o pid=,command= | grep -E "\-m ${m//./\\.}$" | awk '{print $1}')
  [ -n "$pid" ] && kill -TERM $pid && echo "restarted $m"
done
echo "Streamline rolled back."
