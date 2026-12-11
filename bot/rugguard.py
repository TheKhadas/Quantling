"""Pre-buy rug check (memecoins): a fresh RugCheck report on the coin right before the bot buys it.

Rules (each one blocks the buy, or shrinks it, and every blocked buy is followed as a shadow trade):
  rugged          RugCheck already marks the coin rugged                         block
  mint authority  someone can still print new tokens                             block
  freeze          someone can freeze holders' tokens (nobody can sell)            block
  transfer fee    a tax on every transfer                                        block
  few holders     under RUG_MIN_HOLDERS wallets hold it: busy trading with few     block
                  real holders is usually a handful of wallets faking volume
  concentrated    top 10 wallets (pools and lockers excluded) hold RUG_TOP10%+   half size
  launch-size pool  the pool holds $80-95k of liquidity and is under 30 min old  block
                  (no RugCheck needed). On 9 Dec, 48 h of data: 17 real buys in such pools, 76% were pulled, -4.71 SOL;
                  shadow buys agreed (58, 71% pulled). Every other buy: 13% rugged. Looks like a fixed-size seeding
                  template used by pull-the-pool deployers (mostly PumpSwap pools of moon/BAGS/bonk launches).
Watch rules (recorded on every check, block only once live data shows they catch rugs, see self_check):
  LP unlocked     under RUG_LP_LOCKED% of the pool's LP tokens are burned/locked: the deployer can pull it
  serial deployer the creator has launched RUG_SERIAL+ coins before

Why few holders: on our last 120 traded coins, coins with under 100 holders rugged 41% of the time (-2.23 SOL),
coins with more rugged 15% (+0.34 SOL). That was measured after the fact, so the rule has to prove itself live.

Self-check: every 15 min, each rule's blocked buys (shadow trades) are compared with real trades. A rule whose
blocked buys rug less often than real trades and do at least as well switches itself off (and back on if that
flips). Every check is saved in rug_checks so the thresholds can be learned from live data.
"""
import json
import logging
import time

from . import config, db

log = logging.getLogger("rugguard")
URL = "https://api.rugcheck.xyz/v1/tokens/{}/report"
MIN_HOLDERS = int(config._f("RUG_MIN_HOLDERS", 100))
TOP10 = config._f("RUG_TOP10", 90)
MIN_BLOCKED = int(config._f("RUG_GUARD_MIN", 15))   # finished blocked buys before a rule can switch itself off
POOL_LO, POOL_HI = config._f("RUG_POOL_LO", 80000), config._f("RUG_POOL_HI", 95000)
POOL_AGE_MIN = config._f("RUG_POOL_AGE", 30)
LP_LOCKED = config._f("RUG_LP_LOCKED", 50)
SERIAL = int(config._f("RUG_SERIAL", 3))
POOL_RULES = ("launch-size pool",)                     # judged from our own snapshot, before asking RugCheck
WATCH_RULES = ("LP unlocked", "serial deployer")       # off until proven: see self_check
BLOCK_RULES = ("rugged", "mint authority", "freeze authority", "transfer fee", "few holders") + POOL_RULES
SHRINK_RULES = ("concentrated",)
PREFIX = "rug risk: "                                # shadow_trades.blocked_by = PREFIX + rule
RUG_SQL = "(exit_reason LIKE 'liquidity pulled%' OR {r} <= -0.6)"

_cache = {}


def ensure(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS rug_checks (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, mint TEXT, "
                 "strategy TEXT, feats TEXT, hits TEXT, action TEXT)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rug_checks_mint ON rug_checks(mint, ts)")
    conn.execute("CREATE TABLE IF NOT EXISTS rug_blocks (mint TEXT PRIMARY KEY, ts REAL, until REAL, rule TEXT, why TEXT, "
                 "strategy TEXT, attempts INTEGER DEFAULT 0)")


STICKY = "sticky block"  # rule name for buys refused by a block still in force (shadow: PREFIX + STICKY)


def sticky(conn, mint, now=None):
    """The block still in force on this coin (dict), or None."""
    now = now or time.time()
    r = conn.execute("SELECT ts, until, rule, why, strategy, attempts FROM rug_blocks WHERE mint=? AND until>?", (mint, now)).fetchone()
    return dict(zip(("ts", "until", "rule", "why", "strategy", "attempts"), r)) if r else None


def add_sticky(conn, mint, rule, why, name, now=None):
    """A coin failed the rug check: no desk may buy it for RUG_BLOCK_STICKY_MIN, even if it passes later. Logged once."""
    now = now or time.time()
    mins = config.RUG_BLOCK_STICKY_MIN
    if mins <= 0 or sticky(conn, mint, now):
        return
    conn.execute("INSERT OR REPLACE INTO rug_blocks(mint, ts, until, rule, why, strategy, attempts) VALUES (?,?,?,?,?,?,0)",
                 (mint, now, now + mins * 60, rule, why, name))
    sym = conn.execute("SELECT symbol FROM tokens WHERE mint=?", (mint,)).fetchone()
    db.log_event(conn, "strategy", "skip", f"rug check blocked {(sym[0] if sym else None) or mint[:6]} for {mins:g} min, "
                                           f"every desk ({why}; first hit by {name})", mint)


def report(http, mint, ttl=90):
    """Parsed RugCheck facts for a coin, cached ttl seconds. None when RugCheck can't answer."""
    hit = _cache.get(mint)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    try:
        r = http.get(URL.format(mint), timeout=6)
        d = r.json() if r.status_code == 200 else None
    except Exception:
        d = None
    f = parse(d) if d else None
    _cache[mint] = (time.time(), f)
    if len(_cache) > 2000:
        for k in sorted(_cache, key=lambda k: _cache[k][0])[:1000]:
            _cache.pop(k, None)
    return f


def parse(d):
    mk = json.dumps(d.get("markets") or [])
    known = d.get("knownAccounts") or {}
    skip = {a for a, v in known.items() if (v or {}).get("type") in ("AMM", "LOCKER")} | set((d.get("lockers") or {}).keys())
    hold = [h for h in d.get("topHolders") or [] if h.get("owner") not in skip and h.get("address") not in skip
            and (h.get("owner") or "-") not in mk and (h.get("address") or "-") not in mk]
    pcts = sorted((h.get("pct") or 0 for h in hold), reverse=True)
    supply = (d.get("token") or {}).get("supply") or 0
    fee = (d.get("transferFee") or {}).get("pct") or 0
    lp = [(m.get("lp") or {}) for m in d.get("markets") or []]
    lp = [x for x in lp if x.get("lpLockedPct") is not None]
    big = max(lp, key=lambda x: (x.get("quoteUSD") or 0) + (x.get("baseUSD") or 0)) if lp else None
    return {
        "lp_locked_pct": round(big["lpLockedPct"], 1) if big else None,  # biggest pool: share of LP burned/locked
        "holders": d.get("totalHolders"), "top1": round(pcts[0], 2) if pcts else None,
        "top10": round(sum(pcts[:10]), 2) if pcts else None,
        "rugged": bool(d.get("rugged")), "mint_auth": d.get("mintAuthority") is not None,
        "freeze_auth": d.get("freezeAuthority") is not None, "fee": fee,
        "creator_pct": round(100 * (d.get("creatorBalance") or 0) / supply, 2) if supply else None,
        "creator_launches": len(d.get("creatorTokens") or []), "insiders": d.get("graphInsidersDetected") or 0,
        "lp_providers": d.get("totalLPProviders"), "score": d.get("score_normalised"),
        "risks": [x.get("name") for x in d.get("risks") or []],
    }


def hits(f):
    out = []
    if f["rugged"]:
        out.append("rugged")
    if f["mint_auth"]:
        out.append("mint authority")
    if f["freeze_auth"]:
        out.append("freeze authority")
    if f["fee"]:
        out.append("transfer fee")
    if f["holders"] is not None and f["holders"] < MIN_HOLDERS:
        out.append("few holders")
    if f["top10"] is not None and f["top10"] >= TOP10:
        out.append("concentrated")
    if f.get("lp_locked_pct") is not None and f["lp_locked_pct"] < LP_LOCKED:
        out.append("LP unlocked")
    if (f.get("creator_launches") or 0) >= SERIAL:
        out.append("serial deployer")
    return out


def pool_hits(snap, now=None):
    """Rules read from our own pool snapshot (liquidity, pool age): no RugCheck call needed."""
    now = now or time.time()
    liq, created = (snap or {}).get("liquidity_usd"), (snap or {}).get("pair_created_at")
    if liq and POOL_LO <= liq < POOL_HI and created and (now - created) / 60 < POOL_AGE_MIN:
        return ["launch-size pool"]
    return []


def describe(rule, f):
    if rule == "few holders":
        return f"only {f['holders']} holders (under {MIN_HOLDERS})"
    if rule == "concentrated":
        return f"top 10 wallets hold {f['top10']:.0f}%"
    if rule == "transfer fee":
        return f"{f['fee']}% transfer tax"
    if rule == "launch-size pool":
        return f"${POOL_LO / 1000:.0f}-{POOL_HI / 1000:.0f}k pool under {POOL_AGE_MIN:g} min old (the pull-the-pool template)"
    if rule == "LP unlocked":
        return f"only {f['lp_locked_pct']:.0f}% of the pool's LP is burned or locked"
    if rule == "serial deployer":
        return f"creator has launched {f['creator_launches']} coins"
    return {"rugged": "RugCheck marks it rugged", "mint authority": "new tokens can still be minted",
            "freeze authority": "holders can be frozen"}.get(rule, rule)


def check(conn, http, name, mint, rules_on, snap=None):
    """-> (action, mult, rule, why, feats). action: 'block' | 'shrink' | 'ok' | 'unknown'.
    Watch rules are recorded in rug_checks.hits but only act once self_check has switched them on."""
    sb = sticky(conn, mint)
    if sb:  # failed earlier: stays blocked until it expires, whatever RugCheck says now
        conn.execute("UPDATE rug_blocks SET attempts=attempts+1 WHERE mint=?", (mint,))
        left = (sb["until"] - time.time()) / 60
        return "block", None, STICKY, f"blocked {left:.0f} more min ({sb['why']})", None
    ph = [r for r in pool_hits(snap) if rules_on.get(r, True)]
    f = None if ph else report(http, mint)
    if ph:
        act, mult, rule, h = "block", None, ph[0], ph
        why = describe(rule, f)
    elif f is None:
        act, mult, rule, why, h = "unknown", 1.0, None, "RugCheck unavailable", []
    else:
        h = hits(f)
        blk = [r for r in h if (r in BLOCK_RULES and rules_on.get(r, True)) or (r in WATCH_RULES and rules_on.get(r, False))]
        shr = [r for r in h if r in SHRINK_RULES and rules_on.get(r, True)]
        if blk:
            act, mult, rule = "block", None, blk[0]
        elif shr:
            act, mult, rule = "shrink", 0.5, shr[0]
        else:
            act, mult, rule = "ok", 1.0, None
        why = describe(rule, f) if rule else "no rug signs"
    if snap:
        f = dict(f or {}, pool_liq=snap.get("liquidity_usd"),
                 pool_age_min=(time.time() - snap["pair_created_at"]) / 60 if snap.get("pair_created_at") else None)
    try:
        conn.execute("INSERT INTO rug_checks(ts, mint, strategy, feats, hits, action) VALUES (?,?,?,?,?,?)",
                     (time.time(), mint, name, json.dumps(f), json.dumps(h), act))
    except Exception:
        log.exception("could not save rug check")
    if act == "block":
        add_sticky(conn, mint, rule, why, name)
    return act, mult, rule, why, f


def self_check(conn, now=None, prev=None):
    """Per rule: on unless its blocked buys (shadow trades) rug less often than real trades and do at least as well.
    Shrink rules are judged on the real (half-size) trades they hit vs the rest."""
    now = now or time.time()
    since = now - 3 * 86400
    prev = prev or {}
    real = conn.execute("SELECT COUNT(*), SUM(CASE WHEN " + RUG_SQL.format(r="pnl_sol / size_sol") + " THEN 1 ELSE 0 END), "
                        "AVG(pnl_sol / size_sol) FROM trades WHERE status='closed' AND size_sol>0 AND exit_ts>=?",
                        (since,)).fetchone()
    rn, rr, ra = real[0] or 0, real[1] or 0, real[2] or 0
    out = {}
    for rule in WATCH_RULES:  # off until the buys they flag (real, or blocked once on) rug clearly more than the rest
        n, r, a = conn.execute(
            "SELECT COUNT(*), SUM(CASE WHEN " + RUG_SQL.format(r="x.r") + " THEN 1 ELSE 0 END), AVG(x.r) FROM ("
            "SELECT t.mint, t.entry_ts, t.exit_reason, t.pnl_sol / t.size_sol AS r FROM trades t WHERE t.status='closed' "
            "AND t.size_sol>0 AND t.exit_ts>=? UNION ALL SELECT s.mint, s.entry_ts, s.exit_reason, s.ret FROM shadow_trades s "
            "WHERE s.status='closed' AND s.exit_ts>=? AND s.blocked_by LIKE ?) x WHERE EXISTS (SELECT 1 FROM rug_checks c "
            "WHERE c.mint=x.mint AND c.hits LIKE ? AND c.ts BETWEEN x.entry_ts-120 AND x.entry_ts+5)",
            (since, since, PREFIX + "%", f'%"{rule}"%')).fetchone()
        n, r = n or 0, r or 0
        on = n >= MIN_BLOCKED and rn >= 10 and r / n >= 1.5 * (rr / rn) and (a or 0) < ra
        why = (f"{r} of {n} flagged buys rugged vs {rr}/{rn} of all real trades: "
               + ("blocking" if on else "watching only")) if n else "no flagged buys finished yet: watching only"
        out[rule] = {"on": on, "n": n, "rugs": r, "avg": a, "why": why, "watch": True}
        was = (prev.get(rule) or {}).get("on")
        if was is not None and was != on:
            db.log_event(conn, "strategy", "guard", f"rug check '{rule}' {'on' if on else 'off'}: {why}")
    for rule in BLOCK_RULES + SHRINK_RULES:
        if rule in SHRINK_RULES:  # half-size buys really happened: judge those trades
            n, r, a = conn.execute(
                "SELECT COUNT(*), SUM(CASE WHEN " + RUG_SQL.format(r="t.pnl_sol / t.size_sol") + " THEN 1 ELSE 0 END), "
                "AVG(t.pnl_sol / t.size_sol) FROM trades t WHERE t.status='closed' AND t.size_sol>0 AND t.exit_ts>=? AND EXISTS "
                "(SELECT 1 FROM rug_checks c WHERE c.mint=t.mint AND c.action='shrink' AND c.hits LIKE ? "
                "AND c.ts BETWEEN t.entry_ts-120 AND t.entry_ts+5)", (since, f'%"{rule}"%')).fetchone()
        else:
            n, r, a = conn.execute("SELECT COUNT(*), SUM(CASE WHEN " + RUG_SQL.format(r="ret") + " THEN 1 ELSE 0 END), AVG(ret) "
                                   "FROM shadow_trades WHERE blocked_by=? AND status='closed' AND exit_ts>=?",
                                   (PREFIX + rule, since)).fetchone()
        n, r, a = n or 0, r or 0, a
        on = True
        why = f"{r} of {n} blocked buys rugged" if n else "no blocked buys finished yet"
        if n >= MIN_BLOCKED and rn >= 10 and r / n < rr / rn and (a or 0) >= ra:
            on = False
            why = (f"its blocked buys rugged less than real trades ({r}/{n} vs {rr}/{rn}) and averaged "
                   f"{100 * (a or 0):+.1f}% vs {100 * ra:+.1f}%: switched off")
        out[rule] = {"on": on, "n": n, "rugs": r, "avg": a, "why": why}
        was = (prev.get(rule) or {}).get("on")
        if was is not None and was != on:
            db.log_event(conn, "strategy", "guard", f"rug check '{rule}' {'on' if on else 'off'}: {why}")
    conn.execute("INSERT INTO kv(key, value) VALUES ('rug_guard', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (json.dumps(out),))
    return out
