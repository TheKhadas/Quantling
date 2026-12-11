#!/bin/zsh
# Undo the strategy ladder (2026-12-11): restore the pre-ladder code, put any strategy that moved up into lab back
# to a candidate, and restart the workers. Trades and P/L history are kept. Run from anywhere.
set -e
cd "$(dirname "$0")/.."
B=backups/ladder-1438
cp $B/config.py $B/research.py $B/pipeline.py $B/trader.py bot/
cp $B/app.py dashboard/
cp $B/app.js $B/index.html $B/theme-future.css dashboard/static/
[ -f tests/test_ladder.py ] && mv tests/test_ladder.py $B/test_ladder.py.off
.venv/bin/python - <<'PY'
import sqlite3, time
c = sqlite3.connect("data/bot.db")
cols = {r[1] for r in c.execute("PRAGMA table_info(pipeline_strategies)")}
if "lab_id" in cols:
    for sid, hid in c.execute("SELECT id, lab_id FROM pipeline_strategies WHERE stage='lab'").fetchall():
        c.execute("UPDATE pipeline_strategies SET stage='candidate', note='back from lab (ladder rolled back)' WHERE id=?", (sid,))
        c.execute("UPDATE hypotheses SET status='retired', ended_ts=?, note='ladder rolled back' WHERE id=?", (time.time(), hid))
        print(f"#{sid}: lab-{hid} stopped, back to candidate pc-{sid}")
c.commit()
PY
for m in "bot.research" "bot.trader" "bot.pipeline" "dashboard.app"; do
  pid=$(ps ax -o pid=,command= | grep -E "\-m ${m//./\\.}$" | awk '{print $1}')
  [ -n "$pid" ] && kill -TERM $pid && echo "restarted $m"
done
echo "Ladder rolled back. Full DB copy from before the ladder: $B/bot.db (not restored automatically)."
