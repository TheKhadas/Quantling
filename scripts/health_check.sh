#!/bin/zsh
# Read-only health snapshot of both bots (used for the 30-minute reports). Changes nothing.
cd "$(dirname "$0")/.." || exit 1
now=$(date +%s)
echo "time $(date '+%H:%M')"
echo "== workers (pid count, memecoin / crypto)"
for w in collector trader executor research optimizer dashboard; do
  m=$(ps axeww -o command | grep -E "(\-m bot\.$w( |$)|dashboard)" | grep -v grep | grep -v BOT_MARKET=crypto | grep -c "$w")
  c=$(ps axeww -o command | grep -E "(\-m bot\.($w|crypto)( |$)|dashboard)" | grep -v grep | grep BOT_MARKET=crypto | grep -c "$w")
  echo "$w $m/$c"
done
echo "== heartbeats older than 120s (memecoin)"
sqlite3 data/bot.db "select stage, status, cast($now-ts as int) from heartbeat where $now-ts>120 or status!='ok'"
echo "== tracebacks in the last 30 min"
for f in logs/*.log; do
  n=$(awk -v t="$(date -v-30M +%H:%M:%S)" '/^[0-9][0-9]:[0-9][0-9]:[0-9][0-9] /{ok=($1>=t)} ok && /Traceback/' "$f" | wc -l | tr -d ' ')
  [ "$n" != 0 ] && echo "$f $n"
done
echo "== live"
sqlite3 data/exec.db "select 'wallet', round(json_extract(value,'$.sol'),4), 'open', json_extract(value,'$.open'), 'day_pnl', round(json_extract(value,'$.day_pnl'),4), 'halt', json_extract(value,'$.reasons') from kv where key='live_state'"
sqlite3 data/exec.db "select strategy, mode from exec_modes where mode!='paper'"
sqlite3 data/exec.db "select id, strategy, symbol, side, state, round(pnl_sol,4), error from orders where mode='live' and ts_intent>$now-1800 order by id"
sqlite3 data/exec.db "select 'stuck', id, symbol, state from orders where mode='live' and state in ('intent','quoted','signed','sent') and ts_intent<$now-60"
echo "== paper last 30 min (memecoin): strategy, closed, pnl, open"
sqlite3 data/bot.db "select strategy, sum(status='closed' and exit_ts>$now-1800), round(sum(case when status='closed' and exit_ts>$now-1800 then pnl_sol else 0 end),3), sum(status='open') from trades group by strategy having sum(status='closed' and exit_ts>$now-1800)>0 or sum(status='open')>0"
echo "== dryrun last 30 min"
sqlite3 data/exec.db "select strategy, side, count(*), round(sum(pnl_sol),4) from orders where mode='dryrun' and ts_intent>$now-1800 group by strategy, side"
echo "== crypto paper last 30 min"
sqlite3 data/crypto.db "select strategy, count(*), round(sum(pnl_sol),2) from trades where status='closed' and exit_ts>$now-1800 group by strategy"
echo "== lab desks / retirements (memecoin)"
sqlite3 data/bot.db "select group_concat('lab-'||id) from hypotheses where status in ('live','graduated')"
sqlite3 data/bot.db "select message from events where stage='research' and kind='lab' and ts>$now-1800"
