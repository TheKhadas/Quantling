"""Caps on piling into one coin across ALL desks (main, lab, copy, newbie nb-*, candidate pc-*).

Two caps, checked before every paper buy:
  per token address  at most CONC_MINT_MAX_DESKS desks and CONC_MINT_MAX_SOL open in one mint at once.
  per name (copycat waves)  launches that reuse a hot coin's name ("Punch" x9 on 2026-12-11): at most
                     CONC_NAME_MAX_SOL open across every mint with that name, and at most CONC_NAME_MAX_MINTS
                     different mints of that name bought in the last CONC_NAME_WINDOW_S.
Returns a reason string when a buy would break a cap, else None.
"""
from . import config

MINT_MAX_DESKS = int(config._f("CONC_MINT_MAX_DESKS", 2))
MINT_MAX_SOL = config._f("CONC_MINT_MAX_SOL", 1.5)
NAME_MAX_SOL = config._f("CONC_NAME_MAX_SOL", 2.0)
NAME_MAX_MINTS = int(config._f("CONC_NAME_MAX_MINTS", 2))
NAME_WINDOW_S = config._f("CONC_NAME_WINDOW_S", 3600)
ON = int(config._f("CONC_CAPS", 1))

_TABLES = (("trades", "strategy"), ("pipeline_trades", "desk"))


def _norm(sym):
    return "".join(ch for ch in (sym or "").lower() if ch.isalnum())


def check(conn, mint, sym, size, now):
    if not ON:
        return None
    name = _norm(sym)
    desks, mint_sol, name_sol, recent = set(), 0.0, 0.0, set()
    for table, col in _TABLES:
        try:
            for r in conn.execute(f"SELECT {col}, mint, symbol, size_sol FROM {table} WHERE status='open'"):
                if r[1] == mint:
                    desks.add(r[0])
                    mint_sol += r[3] or 0
                if name and _norm(r[2]) == name:
                    name_sol += r[3] or 0
            if name:
                for r in conn.execute(f"SELECT DISTINCT mint, symbol FROM {table} WHERE entry_ts >= ?", (now - NAME_WINDOW_S,)):
                    if _norm(r[1]) == name:
                        recent.add(r[0])
        except Exception:
            continue
    if len(desks) >= MINT_MAX_DESKS:
        return f"token cap: {len(desks)} desks already hold this coin (max {MINT_MAX_DESKS})"
    if mint_sol + size > MINT_MAX_SOL + 1e-9:
        return f"token cap: {mint_sol:.2f} + {size:g} SOL in this coin > {MINT_MAX_SOL:g}"
    if name and name_sol + size > NAME_MAX_SOL + 1e-9:
        return f"copycat cap: {name_sol:.2f} + {size:g} SOL open in coins named {sym} > {NAME_MAX_SOL:g}"
    if name and mint not in recent and len(recent) >= NAME_MAX_MINTS:
        return f"copycat cap: already bought {len(recent)} different coins named {sym} in the last {NAME_WINDOW_S / 60:.0f} min"
    return None
