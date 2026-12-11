# Go / no-go bar for any real-money discussion

Written 2026-12-11, before the results are in, so the bar can't be bent to fit them. A desk is **GO** only when it
passes all six. GO means "tiny real stakes may be *discussed*": the owner decides, and live trading stays off until
the owner says otherwise. The checks are computed live in `bot/honest.py` and shown as `k/6` / `GO` in the Control
tab scoreboard and on the P/L tab (hover for details).

| # | Check | Bar |
|---|---|---|
| 1 | Trades | at least **150** closed paper trades |
| 2 | Days | trades on at least **3** separate days (UTC) |
| 3 | Honest profit | total P/L **after the real-fill cost** is positive |
| 4 | Not luck | honest P/L is still positive **without its best 5% of trades** |
| 5 | Drawdown | worst peak-to-trough fall of the honest equity curve under **20%** of the desk |
| 6 | Dryrun agrees | at least **20** dryrun quotes for the desk, real round trip no more than **1%** worse than paper |

## Honest P/L
Raw paper fills are optimistic. The executor's dryrun desks quote every paper buy and sell on Jupiter for real; the
average real-vs-paper gap (buy leg + sell leg, measured on all dryrun quotes, never counted as a bonus) is charged
to every closed paper trade on its stake. The raw trade records are never rewritten: honest P/L is computed next
to them. The rate updates by itself as dryrun quotes accumulate (until 10 quotes per leg exist it assumes 1%).

On 2026-12-11 the measured rate was 5.25% a trade (52 quotes). The typical trade costs about 0.4%; the average is
dominated by rare sells that a real wallet could not complete (paper sold, real got ~nothing). That tail is real
risk, so it stays in.

## Freeze
2026-12-11 to 2026-12-13: no strategy or feature changes, so the data that decides this bar is clean. Allowed: bug
and health fixes, memory compaction of the trader. Check-ins only monitor and fix breakage.
