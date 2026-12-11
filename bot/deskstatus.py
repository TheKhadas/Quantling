"""One answer to "may this desk open new trades right now?" (streamline, 2026-12-11).

Before, four separate switches could stop a desk, each with its own wording:
  paused   - PAUSED_DESKS in config (pruned for losing in the audit)        -> manual, stays until removed
  control  - switched off in the dashboard's control centre                 -> manual, the owner's switch
  sidelined- the portfolio manager: last 20 results (real + shadow) losing  -> automatic, comes back on recovery
  benched  - the consistency check                                          -> automatic, retired here
The bench and the portfolio manager were two automatic stops doing the same job; over 51 h the bench blocked trades
that went on to average +7.3% (the portfolio manager's blocks averaged -4.7%), so the portfolio manager is now the one
automatic stop. BENCH=1 brings the bench back.

status(...) -> None when the desk may trade, else (blocked_by label for shadow_trades, reason shown to the owner).
"""
from . import config, control, portfolio

BENCH = int(config._f("BENCH", 0))


def status(conn, name, pf=None, bench=None):
    if name in config.PAUSED_DESKS:
        return "desk paused", "paused in config (pruned for losing)"
    if control.paused(conn, name):
        return "paused in control centre", "switched off in the control centre"
    pt = ((pf or {}).get("desks") or {}).get(name) if config.PORTFOLIO else None
    if pt and pt.get("tier") == "sidelined":
        return portfolio.SIDELINED, f"sidelined by the portfolio manager ({pt.get('why')})"
    if BENCH and name in (bench or {}):
        return "desk benched", "benched for inconsistent results"
    return None
