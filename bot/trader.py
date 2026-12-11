"""Paper trader: runs every strategy on live snapshots and simulates buys and sells.
No wallet and no real orders. Each strategy has its own paper balance.

Run:  python -m bot.trader
"""
import json

import httpx
import logging
import signal
import time

from . import config, consistency, deskstatus, db, ev, exits, fees, leaderboard, concentration, learning, limits, manual, metabrain, newsbrain, portfolio, quotes, risk, rugguard, smartmoney, strategies, timemachine
from . import control
from .backtest import SNAP_COLS, current_versions
from .strategies import DEFAULTS, entry_signal, exit_signal, fill_price, sane_price

log = logging.getLogger("trader")


RUG_SPIKE = "liquidity pulled (price spike on a drained pool)"
GLITCH_RET = 5.0  # a shadow trade "up" more than +500% is a feed glitch (audit 2026-12-10: one booked +28,700x)


def relabel_spike_rugs(conn):
    """One-off: past 'take profit'/'trailing stop' exits that really lost over half the trade were drained-pool spikes."""
    n = conn.execute("UPDATE trades SET exit_reason=?, last_price=exit_price WHERE status='closed' AND exit_reason IN "
                     "('take profit','trailing stop') AND COALESCE(side,'long')='long' AND pnl_sol <= -0.5 * size_sol",
                     (RUG_SPIKE,)).rowcount
    conn.commit()
    return n



def stake(equity, w=1.0):
    """Paper stake for a buy at weight w: RISK_PER_TRADE of equity at w >= 1, less below it, never above it."""
    cap = config.RISK_PER_TRADE * max(0.0, equity)
    return round(max(min(cap, cap * max(0.0, w)), min(cap, config.MIN_STAKE_SHARE * max(0.0, equity))), 4)

class PaperTrader:
    def __init__(self, conn):
        self.conn = conn
        self.last_seen = {}  # mint -> ts of the last snapshot we evaluated (each snapshot is used once)
        self.stopped = False
        self.news_logged = {}  # (desk, coin) -> last time a news decision was recorded
        for name, p in DEFAULTS.items():  # record starting settings once so the dashboard can show them
            if not conn.execute("SELECT 1 FROM params_history WHERE strategy=?", (name,)).fetchone():
                db.save_params(conn, name, p, 0.0, 0.0, True, kind="baseline")
        metabrain.backfill(conn)  # older trades get the inputs we can still recover
        ev.ensure(conn)
        exits.ensure(conn)
        fees.ensure(conn)
        self.exits = exits.load(conn)  # learned exits per desk (bot/exits.py)
        conn.commit()

    # ---------------- data ----------------
    def history(self):
        since = time.time() - config.TRADER_HISTORY_MIN * 60
        rows = self.conn.execute(
            f"SELECT s.mint, t.symbol, t.pair_created_at, {', '.join('s.' + c.strip() for c in SNAP_COLS.split(','))} "
            "FROM snapshots s JOIN tokens t ON t.mint = s.mint "
            "WHERE s.ts >= ? AND t.status IN ('passed', 'traded') ORDER BY s.mint, s.ts",
            (since,),
        ).fetchall()
        out = {}
        for r in rows:
            out.setdefault(r["mint"], []).append(dict(r))
        return out

    def realized(self, name):
        return self.conn.execute(
            "SELECT COALESCE(SUM(pnl_sol), 0) FROM trades WHERE strategy=? AND status='closed'", (name,)
        ).fetchone()[0]

    # ---------------- one cycle ----------------
    def step(self):
        config.refresh_unit_usd()  # memecoins: slippage model uses today's SOL price
        if config.CRYPTO or time.time() - getattr(self, "regime_ts", 0) > 300:
            self.regime_ts = time.time()  # crypto: BTC trend vs range; memecoins: pump.fun hot vs cold
            self.regime = learning.current_regime(self.conn)
        self.versions = current_versions(self.conn, self.regime)  # settings for the current market regime
        self.versions.update(learning.lab_desks(self.conn))  # research ideas that earned a live desk
        if not config.CRYPTO and config.SMART_TRADE:  # copies the buys of top leaderboard traders (smart-money brain)
            self.versions["copy"] = (None, smartmoney.COPY_PARAMS)
        params = {n: p for n, (_, p) in self.versions.items()}
        self.grads = learning.graduated(self.conn)  # graduated lab desks trade at full, weighted size
        if time.time() - getattr(self, "bench_ts", 0) > 300:  # steadily losing desks sit out (lab desks: research retires)
            self.bench_ts = time.time()
            if deskstatus.BENCH:
                self.bench = consistency.update_bench(self.conn, [n for n in params if not n.startswith("lab") or n in self.grads])
            else:  # retired 2026-12-11: the portfolio manager is the one automatic stop (bot/deskstatus.py)
                self.bench = {}
                if self.conn.execute("SELECT 1 FROM kv WHERE key='bench'").fetchone():
                    self.conn.execute("DELETE FROM kv WHERE key='bench'")
                    self.conn.commit()  # don't hold the write lock through the rest of the step
        self.weights = learning.desk_weights(self.conn)  # capital leans toward desks winning live
        if config.PRIORITY and time.time() - getattr(self, "prio_ts", 0) > 300:  # promising desks: first in line for room
            self.prio_ts = time.time()
            old = set(getattr(self, "promising", {}))
            try:
                self.promising = leaderboard.save_promising(self.conn)
            except Exception:
                log.exception("promising desks")
                self.promising = getattr(self, "promising", {})
            for n in set(self.promising) - old:
                db.log_event(self.conn, "strategy", "focus", f"{n} is promising: {self.promising[n]['why']}. It gets first "
                             f"call on the last {100 * config.PRIORITY_RESERVE:.0f}% of the exposure cap and more research.")
            for n in old - set(self.promising):
                db.log_event(self.conn, "strategy", "focus", f"{n} is no longer on the promising list")
        if config.PORTFOLIO and time.time() - getattr(self, "pf_ts", 0) > 60:  # tiers by track record + account brakes
            self.pf_ts = time.time()
            self.pf = portfolio.refresh(self.conn, list(params), getattr(self, "pf", None) or portfolio.load(self.conn))
        if not config.CRYPTO and config.RUG_GUARD and time.time() - getattr(self, "rug_ts", 0) > 900:
            self.rug_ts = time.time()  # pre-buy rug check: which rules are on (each one keeps proving itself)
            rugguard.ensure(self.conn)
            self.rugguard = rugguard.self_check(self.conn, prev=getattr(self, "rugguard", None))
        if config.EV and time.time() - getattr(self, "ev_ts", 0) > 900:
            self.ev_ts = time.time()  # expected value per buy: is the skip still earning its keep?
            self.ev_state = ev.self_check(self.conn, prev=getattr(self, "ev_state", None))
        if config.LEARN_EXITS:  # one desk per cycle re-learns its exits from its own trades
            self.exits = exits.step(self.conn, params, self.exits)
        # what the news brain (crypto) or smart-money brain (memecoins) says right now
        self.news = newsbrain.state(self.conn) if config.CRYPTO else smartmoney.state(self.conn)
        hist = self.history()
        if config.CRYPTO:  # BTC's 5-minute closes, for the lab desks' strength-vs-BTC rules
            b = strategies.CONTEXT["btc"]
            for x in hist.get(config.REGIME_SYMBOL, []):
                b[int(x["ts"] // strategies.BAR_S) * strategies.BAR_S] = x["price_usd"]
            for k in [k for k in b if k < time.time() - 2 * 86400]:
                del b[k]
        latest = {m: h[-1] for m, h in hist.items()}
        now = time.time()

        # 1. exits
        sells = manual.pending(self.conn, "trades")  # manual sells asked for on the dashboard's Open positions tab
        for t in self.conn.execute("SELECT * FROM trades WHERE status='open'").fetchall():
            snap = latest.get(t["mint"])
            hh = hist.get(t["mint"]) or []
            good = next((x for x in reversed(hh[:-1]) if (x.get("liquidity_usd") or 0) > 0), None)
            if snap and good:  # a spike the pool's liquidity doesn't back up is a feed glitch
                snap = dict(snap, price_usd=sane_price(good, snap))
            held_min = (now - t["entry_ts"]) / 60
            tp = json.loads(t["params"]) if t["params"] else params[t["strategy"]]  # exits follow entry settings
            max_hold = strategies.max_hold(tp)
            if not snap:
                # no price data at all: close at the last known price once the time limit is up (or when sold by hand)
                if held_min >= max_hold or t["id"] in sells:
                    self.close(t, t["last_price"] or t["entry_price"],
                               "time exit (no data)" if held_min >= max_hold else manual.REASON + " (no data)", 0)
                    manual.done(self.conn, "trades", t["id"])
                continue
            pos = {"entry_ts": t["entry_ts"], "entry_price": t["entry_price"],
                   "peak_price": strategies.best(tp, t["peak_price"] or t["entry_price"], snap["price_usd"])}
            reason = ("liquidity pulled (pool reads empty)" if strategies.pool_dead(hh) else None) \
                or exit_signal(tp, pos, snap) or ("liquidity draining" if strategies.lp_draining(hh) else None)
            st = self.news["coins"].get(self.key(t["mint"])) or {}
            sev = st.get("severe")
            if not reason and sev and sev["ts"] > t["entry_ts"] and (config.CRYPTO or config.SMART_TRADE):
                reason = "news exit"
                newsbrain.record(self.conn, "news exit", self.label(t["mint"], t["symbol"]), t["mint"], snap["price_usd"],
                                 f"{t['strategy']} sold: {sev['title']}", sev["id"])
            if not reason and t["strategy"] == "copy":  # the trader we copied sold
                sold = [w for w, ts in st.get("sellers", {}).items() if ts > t["entry_ts"] and w in st.get("buyers", {})]
                if sold:
                    reason = "copied trader sold"
                    newsbrain.record(self.conn, "news exit", self.label(t["mint"], t["symbol"]), t["mint"],
                                     snap["price_usd"], f"copy sold: a trader it copied sold")
            if not reason and held_min >= max_hold:
                # the time limit runs on the wall clock, even if the last price snapshot is old
                reason = "time exit" if now - snap["ts"] < 120 else "time exit (stale price)"
            if not reason and t["id"] in sells:
                reason = manual.REASON
            if reason:
                lim = sells[t["id"]]["limit"] if reason == manual.REASON else None
                if self.close(t, snap["price_usd"], reason, snap.get("liquidity_usd"), limit=lim):
                    manual.done(self.conn, "trades", t["id"])
            else:
                self.conn.execute("UPDATE trades SET last_price=?, peak_price=? WHERE id=?",
                                  (snap["price_usd"], pos["peak_price"], t["id"]))

        if sells:
            manual.sweep(self.conn, "trades")
        limits.sweep(self.conn, "trades", now)
        self.shadow_exits(hist, latest, now)

        # 2. entries (only on snapshots we have not looked at yet, and only fresh ones)
        self.risk = risk.state(self.conn, now)  # account-wide guardrails, after this cycle's exits
        if not config.CRYPTO and now - getattr(self, "oldpool_ts", 0) > 900:
            self.oldpool_ts = now
            g = risk.old_pool_guard(self.conn, now)
            if g["on"] != getattr(self, "oldpool", {}).get("on", False):
                db.log_event(self.conn, "strategy", "guard", ("Old-pool guard ON: " if g["on"] else "Old-pool guard off: ") + g["why"])
            self.oldpool = g
            vg = risk.venue_guard(self.conn, now)
            for dex, v in vg.items():
                if v["on"] != getattr(self, "venues", {}).get(dex, {}).get("on", False):
                    db.log_event(self.conn, "strategy", "guard", (f"Venue guard ON for {dex}: " if v["on"] else
                                                                  f"Venue guard off for {dex}: ") + v["why"])
            self.venues = vg
            self.conn.execute("INSERT INTO kv(key, value) VALUES ('venue_guard', ?) ON CONFLICT(key) DO UPDATE "
                              "SET value=excluded.value", (json.dumps(vg),))
            self.conn.execute("INSERT INTO kv(key, value) VALUES ('old_pool_guard', ?) ON CONFLICT(key) DO UPDATE "
                              "SET value=excluded.value", (json.dumps(g),))
        if self.risk["paused"] != getattr(self, "risk_paused", False):
            self.risk_paused = self.risk["paused"]
            db.log_event(self.conn, "strategy", "risk", self.risk["why"] or "daily loss limit cleared: buying resumed")
        signals = evaluated = 0
        for mint, h in hist.items():
            snap = h[-1]
            if self.last_seen.get(mint) == snap["ts"] or now - snap["ts"] > 90:
                continue
            self.last_seen[mint] = snap["ts"]
            evaluated += 1
            if not config.CRYPTO and (snap.get("liquidity_usd") or 0) < config.MIN_LIQUIDITY_USD:
                continue  # pool below the safety minimum right now (or a missing reading): never buy into it
            for name, p in params.items():
                if self.has_open(name, mint) or self.recently_traded(name, mint, now):
                    continue
                if p.get("tod") and p["tod"] != "all":  # a ladder strategy's trading hours (from its pipeline tests)
                    from .pipeline import window_ok
                    if not window_ok(p, now):
                        continue
                reason = self.news["copy"].get(mint) if name == "copy" else entry_signal(name, p, h)
                if not reason:
                    continue
                signals += 1
                sym = snap.get("symbol") or mint[:6]
                if not config.CRYPTO and config.excluded(mint, sym):  # wSOL, stablecoins, LSTs and their impostors
                    continue
                if not config.CRYPTO and self.dex_of(mint) in self.bad_venues(now):
                    continue  # Jupiter can't price it (FluxBeam): no paper trade or shadow, their P/L would be fiction
                stop = deskstatus.status(self.conn, name, getattr(self, "pf", None), getattr(self, "bench", {}))
                if stop:  # paused, switched off, sidelined (or benched, if BENCH=1): followed as shadow trades only
                    if stop[0] not in ("desk paused", "paused in control centre"):
                        self.skip_once(name, mint, sym, now, stop[1])
                    self.shadow(name, mint, sym, snap, p, stop[0])
                    continue
                db.log_event(self.conn, "strategy", "signal", f"{name} -> {'SHORT' if strategies.is_short(p) else 'BUY'} {sym}: {reason}", mint)
                if self.open_count(name) >= config.MAX_OPEN_PER_STRATEGY:
                    db.log_event(self.conn, "strategy", "skip", f"{name} skipped {sym}: max open positions", mint)
                    self.shadow(name, mint, sym, snap, p, "max open positions")
                    continue
                if self.guard(name, mint, sym, now):
                    self.shadow(name, mint, sym, snap, p, "guardrail")
                    continue
                rug = self.rug_gate(name, mint, sym, snap, now)  # one rug gate: venue, pool age, RugCheck report
                if rug["block"]:
                    self.shadow(name, mint, sym, snap, p, rug["block"])
                    continue
                act = rug["act"]
                mult = self.news_gate(name, mint, sym, snap, now)
                if mult is None:
                    self.shadow(name, mint, sym, snap, p, "news said no")
                    continue
                # time machine: replay the rest of this trade thousands of times on the coin's own past candles
                tm_mult, tm = timemachine.check(self.conn, name, mint, sym, snap, p)
                if tm_mult is None:
                    if tm.get("fresh", True):
                        db.log_event(self.conn, "strategy", "skip",
                                     f"{name} skipped {sym}: time machine odds against (target first {100 * tm['p_target']:.0f}%, "
                                     f"stop first {100 * tm['p_stop']:.0f}%, avg {tm['avg_r']:+.2f}R)", mint)
                        tm["fresh"] = False
                    self.shadow(name, mint, sym, snap, p, "time machine odds against", tm=tm)
                    continue
                # meta-brain: one score from all the brains, learned from how past trades really ended
                st = self.news["coins"].get(self.key(mint)) if self.news else None
                feats = metabrain.features(name, st, tm, self.weights.get(name, {}).get("weight", 1.0), self.regime,
                                           self.rug_of(mint, now))
                pred, meta_mult, meta_on = metabrain.decide(self.conn, feats)
                if meta_on and meta_mult is None:
                    self.skip_once(name, mint, sym, now, f"meta-brain predicts {100 * pred:+.1f}% for this buy")
                    self.shadow(name, mint, sym, snap, p, "meta-brain", tm=tm, feats=feats)
                    continue
                total = meta_mult if meta_on else mult * tm_mult  # once trusted, its score replaces the separate nudges
                total *= rug["mult"]  # the rug gate's "buy half size" verdict
                evi = None
                if config.EV:  # expected value of this buy: skip it when <= 0, size it by how good it is
                    eact, emult, evi = ev.decide(self.conn, name, mint, snap, self.size_for(name, total), act, self.regime,
                                                 (st or {}).get("score", 0.0), getattr(self, "ev_state", None))
                    evi["conf"] = (st or {}).get("confidence")
                    if eact == "skip":
                        self.skip_once(name, mint, sym, now, f"expected value {100 * evi['ev']:+.2f}% "
                                       f"(win {100 * evi['p']:.0f}% x {100 * evi['win']:+.1f}%, loss {100 * evi['loss']:.1f}%, "
                                       f"costs {100 * evi['cost']:.1f}%)")
                        self.shadow(name, mint, sym, snap, p, ev.BLOCK, tm=tm, feats=feats, ev_val=evi["ev"])
                        continue
                    total *= emult
                size = self.size_for(name, total)
                if strategies.is_short(p):  # paper shorts: crypto only, and only up to their share of the exposure cap
                    shorts = self.conn.execute("SELECT COALESCE(SUM(size_sol), 0) FROM trades WHERE status='open' "
                                               "AND side='short'").fetchone()[0]
                    room = config.SHORT_MAX_SHARE * self.risk["cap"]
                    if not config.SHORTS or shorts + size > room + 1e-9:
                        why = "shorts are off" if not config.SHORTS else f"short cap ({shorts:g} + {size:g} > {room:g} {config.UNIT})"
                        self.skip_once(name, mint, sym, now, why)
                        self.shadow(name, mint, sym, snap, p, "short cap", tm=tm, feats=feats)
                        continue
                if not config.CRYPTO and config.SELL_ROUTE_CHECK and not strategies.is_short(p):
                    sr = self.sell_route(mint, size)
                    if sr and not sr["ok"]:
                        self.skip_once(name, mint, sym, now, f"sell-route check: {sr['why']}")
                        self.shadow(name, mint, sym, snap, p, "no sell route", tm=tm, feats=feats)
                        continue
                prio = getattr(self, "promising", {}) if config.PRIORITY else {}
                if prio and name not in prio and self.risk["exposure"] + size > (1 - config.PRIORITY_RESERVE) * self.risk["cap"] + 1e-9:
                    self.skip_once(name, mint, sym, now, f"last {100 * config.PRIORITY_RESERVE:.0f}% of the exposure cap is kept "
                                   f"for promising desks ({', '.join(sorted(prio))})")
                    self.shadow(name, mint, sym, snap, p, "priority reserve", tm=tm, feats=feats)
                    continue
                if self.risk["exposure"] + size > self.risk["cap"] + 1e-9 and not self.make_room(name, sym, size, latest, now):
                    self.skip_once(name, mint, sym, now, f"exposure cap ({self.risk['exposure']:g} + {size:g} "
                                   f"> {self.risk['cap']:g} {config.UNIT} open)")
                    self.shadow(name, mint, sym, snap, p, "exposure cap", tm=tm, feats=feats)
                    continue
                why = concentration.check(self.conn, mint, sym, size, now)
                if why:
                    self.skip_once(name, mint, sym, now, why)
                    self.shadow(name, mint, sym, snap, p, why.split(":")[0], tm=tm, feats=feats)
                    continue
                tid = self.open(name, mint, sym, snap, total, evi)
                metabrain.record(self.conn, tid, name, feats, pred, total, meta_on)
                self.risk["exposure"] += size
                self.risk["held"].append(mint)
                if tm.get("check_id"):
                    self.conn.execute("UPDATE tm_checks SET trade_id=? WHERE id=?", (tid, tm["check_id"]))
        db.beat(self.conn, "strategy", "ok",
                f"{len(params)} strategies, {evaluated} fresh tokens checked, {signals} signals")

        # 3. equity (realized + open positions marked to market)
        for name in params:
            eq = config.START_EQUITY_SOL + self.realized(name)
            for t in self.conn.execute("SELECT * FROM trades WHERE strategy=? AND status='open'", (name,)):
                eq += t["size_sol"] * strategies.gross({"side": t["side"]}, t["entry_price"], t["last_price"] or t["entry_price"])
                eq -= t["fee_sol"] or 0.0  # entry fee paid (trades opened since fees were modelled)
            self.conn.execute("INSERT INTO equity(ts, strategy, equity_sol) VALUES (?,?,?)", (now, name, eq))
        opens = self.conn.execute("SELECT COUNT(*) FROM trades WHERE status='open'").fetchone()[0]
        db.beat(self.conn, "wallet", "ok", f"paper wallet, {opens} open positions")
        self.conn.commit()

    def rug_gate(self, name, mint, sym, snap, now):
        """Every pre-buy rug check in one place (streamline 2026-12-11), cheapest first:
        venue guard (pools on this DEX keep rugging), old-pool guard, then the fresh RugCheck report (rugguard:
        few holders, launch-size pool, sticky block...). The sell-route check needs the trade size, so it stays next to
        the sizing step. -> {"block": shadow label or None, "act": rugguard verdict, "mult": size multiplier}"""
        dex = self.dex_of(mint)
        if getattr(self, "venues", {}).get(dex, {}).get("on"):
            self.skip_once(name, mint, sym, now, f"{dex} pools keep rugging (venue guard)")
            return {"block": "risky venue", "act": None, "mult": 1.0}
        if getattr(self, "oldpool", {}).get("on") and snap.get("pair_created_at") \
                and now - snap["pair_created_at"] > config.OLD_POOL_MIN * 60:
            self.skip_once(name, mint, sym, now, f"pool over {config.OLD_POOL_MIN:g} min old (old-pool guard)")
            return {"block": "old pool", "act": None, "mult": 1.0}
        if config.CRYPTO or not config.RUG_GUARD:
            return {"block": None, "act": None, "mult": 1.0}
        on = {k: v.get("on", k not in rugguard.WATCH_RULES) for k, v in (getattr(self, "rugguard", None) or {}).items()}
        act, rmult, rule, why, _ = rugguard.check(self.conn, self.http, name, mint, on, snap)
        if act == "block":
            if rule != rugguard.STICKY:  # sticky refusals were logged once, when the block was set
                self.skip_once(name, mint, sym, now, f"rug check: {why}")
            return {"block": rugguard.PREFIX + rule, "act": act, "mult": 1.0}
        if act == "shrink":
            self.skip_once(name, mint, sym, now, f"rug check: {why}, buying half size")
            return {"block": None, "act": act, "mult": rmult}
        return {"block": None, "act": act, "mult": 1.0}

    def bad_venues(self, now):
        """Venues with no real price (pipeline.untradeable_venues), refreshed every 10 min. TRADE_SKIP_BAD_VENUES=0
        turns the skip off."""
        if not config._f("TRADE_SKIP_BAD_VENUES", 1):
            return ()
        c = self.__dict__.setdefault("_bad", {"ts": 0, "v": set()})
        if now - c["ts"] > 600:
            from . import pipeline
            c["ts"], c["v"] = now, pipeline.untradeable_venues(self.conn)
        return c["v"]

    def dex_of(self, mint):
        cache = self.__dict__.setdefault("_dex", {})
        if mint not in cache:
            r = self.conn.execute("SELECT dex FROM tokens WHERE mint=?", (mint,)).fetchone()
            cache[mint] = (r[0] if r else None) or "?"
        return cache[mint]

    # ---------------- making room under the exposure cap ----------------
    def desk_quality(self, name):
        w = self.weights.get(name)
        if w and w.get("consistency") is not None and w.get("n", 0) >= 8:
            return w["consistency"]
        try:
            m = consistency.desk(self.conn, name)
            return m["score"] if m["n"] >= consistency.MIN_TRADES and m["score"] is not None else 0
        except Exception:
            return 0

    def make_room(self, name, sym, size, latest, now):
        """Cap full: sell stalled positions from weaker desks so a buy from a consistent desk can go through.
        Each sold position keeps being followed as a shadow trade ('rotated out'), so the Brain tab shows whether
        selling it was right. True if there is room now."""
        if not config.ROTATE:
            return False
        q = self.desk_quality(name)
        prio = getattr(self, "promising", {}) if config.PRIORITY else {}
        star = name in prio
        if not star and (q < config.ROTATE_MIN_CONS or (name.startswith("lab") and name not in getattr(self, "grads", ()))
                         or name == "copy"):
            return False
        self.rotations = [t for t in getattr(self, "rotations", []) if now - t < 3600]
        cands = []
        for t in self.conn.execute("SELECT * FROM trades WHERE status='open'").fetchall():
            snap = latest.get(t["mint"])
            if not snap or not snap.get("price_usd") or t["strategy"] == name:
                continue
            tp = json.loads(t["params"]) if t["params"] else {}
            held = (now - t["entry_ts"]) / 60 / max(1.0, strategies.max_hold(tp))
            ret = strategies.gross(tp, t["entry_price"], snap["price_usd"])
            tq = self.desk_quality(t["strategy"])
            weaker = (t["strategy"] not in prio) if star else (tq < q and t["strategy"] not in prio)
            if (held >= config.ROTATE_MIN_HELD or (star and held >= config.ROTATE_MIN_HELD / 2)) and ret < config.ROTATE_MAX_RET and weaker:
                cands.append((ret + tq / 1000, t, snap, ret, tq))
        cands.sort(key=lambda c: c[0])
        while self.risk["exposure"] + size > self.risk["cap"] + 1e-9 and cands and len(self.rotations) < config.ROTATE_MAX_PER_H:
            _, t, snap, ret, tq = cands.pop(0)
            why = (f"rotated out for promising {name} on {sym}" if star else
                   f"rotated out for {name} on {sym} (consistency {q:.0f} vs {tq:.0f})")
            if not self.close(t, snap["price_usd"], why, snap.get("liquidity_usd")):
                continue  # limit sell not filled: it stays open, try the next one
            self.rotations.append(now)
            self.risk["exposure"] -= t["size_sol"]
            if t["mint"] in self.risk["held"]:
                self.risk["held"].remove(t["mint"])
            try:  # follow what selling it gave up
                tp = json.loads(t["params"]) if t["params"] else {}
                px = strategies.open_fill(tp, snap["price_usd"], t["size_sol"], snap.get("liquidity_usd"))
                self.conn.execute(
                    "INSERT INTO shadow_trades(strategy, mint, symbol, status, blocked_by, entry_ts, entry_price, size, "
                    "peak_price, last_price, params, features, tm_check_id, side) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (t["strategy"], t["mint"], t["symbol"], "open", "rotated out", t["entry_ts"], px, t["size_sol"],
                     strategies.best(tp, t["peak_price"], snap["price_usd"]), snap["price_usd"], t["params"], "{}", None,
                     strategies.side_of(tp)))
            except Exception:
                log.exception("rotation shadow failed")
            db.log_event(self.conn, "strategy", "rotate", f"Sold {t['symbol']} ({t['strategy']}, {100 * ret:+.1f}%) to make room "
                                                          f"for {name} on {sym}", t["mint"])
        return self.risk["exposure"] + size <= self.risk["cap"] + 1e-9

    # ---------------- shadow trades ----------------
    def shadow(self, name, mint, sym, snap, p, why, tm=None, feats=None, ev_val=None):
        """A buy we didn't make: follow it invisibly (same exits, model costs, never in P/L) so the brains still learn."""
        if not config.SHADOW_TRADES or not snap.get("price_usd"):
            return
        now = time.time()
        c = self.conn
        if c.execute("SELECT 1 FROM shadow_trades WHERE strategy=? AND mint=? AND (status='open' OR exit_ts > ?)",
                     (name, mint, now - config.REENTRY_COOLDOWN_MIN * 60)).fetchone():
            return
        if c.execute("SELECT COUNT(*) FROM shadow_trades WHERE status='open'").fetchone()[0] >= config.SHADOW_MAX_OPEN:
            return
        try:
            if tm is None:  # what the time machine would have said (cached 5 min per desk/coin)
                _, tm = timemachine.check(c, name, mint, sym, snap, p)
            if feats is None:
                st = self.news["coins"].get(self.key(mint)) if self.news else None
                feats = metabrain.features(name, st, tm, self.weights.get(name, {}).get("weight", 1.0), self.regime,
                                               self.rug_of(mint, now))
        except Exception:
            log.exception("shadow inputs failed")
            tm, feats = tm or {}, feats or {}
        size = self.size_for(name)
        fill = strategies.open_fill(p, snap["price_usd"], size, snap.get("liquidity_usd"))
        p = exits.apply(p, self.exits.get(name))  # followed with the exits a real buy would have used
        c.execute("INSERT INTO shadow_trades(strategy, mint, symbol, status, blocked_by, entry_ts, entry_price, size, "
                  "peak_price, last_price, params, features, tm_check_id, ev, side) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (name, mint, sym, "open", why, now, fill, size, snap["price_usd"], snap["price_usd"], json.dumps(p),
                   json.dumps(feats), (tm or {}).get("check_id"), ev_val, strategies.side_of(p)))

    def shadow_exits(self, hist, latest, now):
        if not config.SHADOW_TRADES:
            return
        for t in self.conn.execute("SELECT * FROM shadow_trades WHERE status='open'").fetchall():
            tp = json.loads(t["params"])
            held = (now - t["entry_ts"]) / 60
            snap = latest.get(t["mint"])
            if snap:
                hh = hist.get(t["mint"]) or []
                good = next((x for x in reversed(hh[:-1]) if (x.get("liquidity_usd") or 0) > 0), None)
                if good:
                    snap = dict(snap, price_usd=sane_price(good, snap))
            if not snap or not snap.get("price_usd"):
                if held >= strategies.max_hold(tp):
                    self.shadow_close(t, t["last_price"] or t["entry_price"], None, "time exit (no data)")
                continue
            pos = {"entry_ts": t["entry_ts"], "entry_price": t["entry_price"],
                   "peak_price": strategies.best(tp, t["peak_price"] or t["entry_price"], snap["price_usd"])}
            hh = hist.get(t["mint"]) or []
            reason = (("liquidity pulled (pool reads empty)" if strategies.pool_dead(hh) else None)
                      or exit_signal(tp, pos, snap) or ("liquidity draining" if strategies.lp_draining(hh) else None)
                      or ("time exit" if held >= strategies.max_hold(tp) else None))
            if reason:
                self.shadow_close(t, snap["price_usd"], snap.get("liquidity_usd"), reason)
            else:
                self.conn.execute("UPDATE shadow_trades SET last_price=?, peak_price=? WHERE id=?",
                                  (snap["price_usd"], pos["peak_price"], t["id"]))

    def shadow_close(self, t, price, liq, reason):
        tp = json.loads(t["params"]) if t["params"] else {}
        if strategies.is_short(tp):
            px = strategies.close_fill(tp, price, t["size"], liq) if liq else price * (1 + config.FEE)
            ret = strategies.trade_pnl(tp, 1.0, t["entry_price"], px, (time.time() - t["entry_ts"]) / 3600)
        elif reason.startswith("liquidity pulled") and not liq:
            px, ret = 0.0, -1.0  # the pool is empty: nothing to sell into (the old price on the feed is stale)
        else:
            px = fill_price(price, t["size"], liq, "sell") if liq else price * (1 - config.FEE)
            ret = px / t["entry_price"] - 1
        if ret > GLITCH_RET:  # a feed glitch, not a trade: kept out of every brain that learns from shadow trades
            ret, reason = None, "price glitch (ignored)"
        self.conn.execute("UPDATE shadow_trades SET status='closed', exit_ts=?, exit_price=?, ret=?, exit_reason=?, "
                          "last_price=? WHERE id=?", (time.time(), px, ret, reason, price, t["id"]))
        if t["tm_check_id"] and ret is not None:  # the time machine learns how its odds matched what really happened
            out = timemachine.EXIT_MAP.get(reason) or ("neither" if reason.startswith("time exit") else "other")
            self.conn.execute("UPDATE tm_checks SET outcome=?, actual_ret=? WHERE id=? AND outcome IS NULL",
                              (out, ret, t["tm_check_id"]))

    # ---------------- helpers ----------------
    def has_open(self, name, mint):
        return self.conn.execute("SELECT 1 FROM trades WHERE strategy=? AND mint=? AND status='open'",
                                 (name, mint)).fetchone() is not None

    def recently_traded(self, name, mint, now):
        r = self.conn.execute("SELECT MAX(exit_ts) FROM trades WHERE strategy=? AND mint=?", (name, mint)).fetchone()
        return r[0] is not None and now - r[0] < config.REENTRY_COOLDOWN_MIN * 60

    def open_count(self, name):
        return self.conn.execute("SELECT COUNT(*) FROM trades WHERE strategy=? AND status='open'",
                                 (name,)).fetchone()[0]

    @staticmethod
    def key(mint):  # how the news brains name a coin: "BTC" for crypto, the mint address for memecoins
        return mint.removesuffix("USDT") if config.CRYPTO else mint

    @staticmethod
    def label(mint, sym):
        return mint.removesuffix("USDT") if config.CRYPTO else (sym or mint[:6])

    def news_gate(self, name, mint, sym, snap, now):
        """None = don't buy (news says no); otherwise a size multiplier from the news."""
        if not self.news or (not config.CRYPTO and not config.SMART_TRADE):
            return 1.0  # memecoins: smart-money no longer vetoes or sizes buys (retired 2026-12-11)
        coin = self.label(mint, sym)
        key = (name, coin)
        quiet = now - self.news_logged.get(key, 0) < 1800  # record each desk/coin decision at most every 30 min
        if self.news["pause"]:
            if not quiet:
                self.news_logged[key] = now
                db.log_event(self.conn, "strategy", "skip", f"{name} skipped {sym}: {self.news['pause']['why']}", mint)
                newsbrain.record(self.conn, "paused", coin, mint, snap["price_usd"], f"{name}: {self.news['pause']['why']}")
            return None
        st = self.news["coins"].get(self.key(mint))
        if not st:
            return 1.0
        if st["block"]:
            if not quiet:
                self.news_logged[key] = now
                db.log_event(self.conn, "strategy", "skip", f"{name} skipped {sym}: {st['why']}", mint)
                newsbrain.record(self.conn, "blocked", coin, mint, snap["price_usd"], f"{name}: {st['top']['title']}",
                                 st["top"]["id"])
            return None
        if st["mult"] != 1.0:
            newsbrain.record(self.conn, "sized up" if st["mult"] > 1 else "sized down", coin, mint, snap["price_usd"],
                             f"{name} x{st['mult']}: {st['top']['title']}", st["top"]["id"])
        return st["mult"]

    def guard(self, name, mint, sym, now):
        """Account-wide guardrails. True = don't buy."""
        if self.risk["paused"]:
            return self.skip_once(name, mint, sym, now, self.risk["why"])
        if config.ONE_POSITION_PER_COIN and mint in self.risk["held"]:
            return self.skip_once(name, mint, sym, now, "another desk already holds this coin")
        return False

    def skip_once(self, name, mint, sym, now, why):
        key = (name, mint, "risk")
        if now - self.news_logged.get(key, 0) > 1800:  # log each desk/coin guardrail skip at most every 30 min
            self.news_logged[key] = now
            db.log_event(self.conn, "strategy", "skip", f"{name} skipped {sym}: {why}", mint)
        return True

    def weight(self, name, mult=1.0):
        lab = name.startswith("lab") and name not in getattr(self, "grads", ())
        w = config.LAB_SIZE if lab or name == "copy" else self.weights.get(name, {}).get("weight", 1.0)
        pf = getattr(self, "pf", None) if config.PORTFOLIO else None
        if pf and name in pf.get("desks", {}):  # portfolio manager: size from the desk's record, then account brakes
            tier_mult = pf["desks"][name]["mult"]
            if lab or name == "copy":  # unproven desks never bet more than LAB_SIZE (the tier used to override it, up to x1.5)
                tier_mult = min(tier_mult, config.LAB_SIZE)
            w = tier_mult * pf.get("brakes", {}).get("mult", 1.0)
        return w * mult

    def rug_of(self, mint, now):
        """The learned rug model's P(rug) for this coin right now (None without an active model). Cached 60 s."""
        cache = self.__dict__.setdefault("_rug_cache", {})
        hit = cache.get(mint)
        if hit and now - hit[0] < 60:
            return hit[1]
        try:
            from . import learner
            f = learner._entry_features(self.conn, mint, now)
            pr = learner.score(f, now) if f else None
        except Exception:
            log.exception("rug score failed")
            pr = None
        if len(cache) > 2000:
            cache.clear()
        cache[mint] = (now, pr)
        return pr

    def size_for(self, name, mult=1.0):
        if config.RISK_PER_TRADE > 0:
            # Every desk (core, lab, copy) stakes RISK_PER_TRADE of its own equity. Desk-level capital weights and
            # tiers (and the lab half-size) are replaced by that rule; a sidelined desk still doesn't trade at all.
            # Per-trade adjustments (rug check, EV, smart money, time machine) and the account drawdown brakes
            # can still shrink a buy, never grow it past the risk.
            pf = getattr(self, "pf", None) if config.PORTFOLIO else None
            brakes = (pf or {}).get("brakes", {}).get("mult", 1.0)
            return stake(config.START_EQUITY_SOL + self.realized(name), mult * brakes)
        if config.STAKE_SOL > 0:  # fixed stake per trade (same rules: desk weights/tiers don't apply, shrinkers do)
            pf = getattr(self, "pf", None) if config.PORTFOLIO else None
            brakes = (pf or {}).get("brakes", {}).get("mult", 1.0)
            cap = min(config.STAKE_SOL, config.STAKE_MAX_SHARE * max(0.0, config.START_EQUITY_SOL + self.realized(name)))
            return round(cap * min(1.0, max(0.0, mult * brakes)), 4)
        return round(config.POSITION_SOL * self.weight(name, mult), 4)

    @staticmethod
    def model_cost(size, liq):  # what the old estimate charged per side: fee + price impact
        return config.FEE + (0.0 if config.CRYPTO else (min(0.5, size * config.UNIT_USD / liq) if liq and liq > 0 else 0.01))

    def jup(self, mint, side, amount_raw, model=None, liq=None):
        if config.CRYPTO or not config.JUPITER_FILLS or not getattr(self, "http", None):
            return None
        try:
            jq = quotes.jupiter(self.http, mint, side, amount_raw)
        except Exception:
            log.exception("jupiter quote failed")
            return None
        # Sanity: when DexScreener shows a deep pool but Jupiter's cost is huge, Jupiter can't reach the coin's main
        # pool (it routed through some junk pool instead). That quote says nothing about the real market: use the model.
        if jq and model is not None and (liq or 0) >= config.MIN_LIQUIDITY_USD and jq["cost"] > max(0.05, 10 * model):
            log.warning("ignoring Jupiter %s quote for %s: cost %.0f%% but the pool holds $%.0f (route: %s)",
                        side, mint, 100 * jq["cost"], liq, jq["route"])
            return None
        return jq

    def sell_route(self, mint, size):
        """Pre-buy check (memecoins): Jupiter must be able to sell the coins back to SOL with price impact under
        SELL_ROUTE_MAX_IMPACT. API errors never block (logged); results are cached briefly per coin."""
        if not getattr(self, "http", None):
            return None
        try:
            r = quotes.sell_route(self.http, mint, size)
        except Exception:
            log.exception("sell-route check failed")
            return None
        if r["status"] == "error" and time.time() - getattr(self, "sr_err_ts", 0) > 300:
            self.sr_err_ts = time.time()
            log.warning("sell-route check unavailable, not blocking: %s", r["why"])
            db.log_event(self.conn, "strategy", "warn", f"sell-route check unavailable, buys not blocked: {r['why']}", mint)
        return r

    def live_price(self, mint, snap):
        """Buy at the market price right now, not at the snapshot the signal came from (it can be ~20 s old, and
        momentum coins often jump in that time, which made paper buys look cheaper than they could really be)."""
        p = snap["price_usd"]
        try:
            pair = self.conn.execute("SELECT pair_address FROM tokens WHERE mint=?", (mint,)).fetchone()
            q = quotes.fetch(self.http, [mint], {mint: pair[0]} if pair and pair[0] else None).get(mint)
        except Exception:
            q = None
        if q and q[0] and q[0] > 0 and 0.5 < q[0] / p < 2.0:  # ignore glitches
            return q[0]
        return p

    def open(self, name, mint, sym, snap, news_mult=1.0, evi=None):
        if not config.CRYPTO and config.excluded(mint, sym):
            raise ValueError(f"{sym} ({mint}) is wrapped SOL / a stablecoin / an LST, never traded")
        size = self.size_for(name, news_mult)
        full = (config.RISK_PER_TRADE * (config.START_EQUITY_SOL + self.realized(name)) if config.RISK_PER_TRADE > 0
                else min(config.STAKE_SOL, config.STAKE_MAX_SHARE * (config.START_EQUITY_SOL + self.realized(name)))
                if config.STAKE_SOL > 0 else None)
        w = size / max(1e-9, full) if full else self.weight(name, news_mult)  # shown as ×: share of the full stake
        pid, prm = self.versions[name]
        prm = exits.apply(prm, self.exits.get(name))  # learned exits, saved with the trade
        snap = dict(snap, price_usd=self.live_price(mint, snap))
        model = self.model_cost(size, snap.get("liquidity_usd"))
        jq = self.jup(mint, "buy", size * 1e9, model, snap.get("liquidity_usd"))
        short = strategies.is_short(prm)
        fee_in = fees.swap_fee(size, snap.get("pair_created_at"))  # Jupiter platform fee + network fee on the buy
        if jq and not short:  # real cost from Jupiter's router for exactly this size: pool fees + spread + price impact
            fill, slip, src = snap["price_usd"] * (1 + jq["cost"]), jq["cost"], "jupiter"
        else:
            jq = None
            fill, slip, src = strategies.open_fill(prm, snap["price_usd"], size, snap.get("liquidity_usd")), model, "model"
        cur = self.conn.execute(
            "INSERT INTO trades(strategy, mint, symbol, status, entry_ts, entry_price, size_sol, last_price, peak_price, "
            "params_id, params, regime, qty_raw, entry_slip, model_slip, fill_src, ev, ev_detail, side, fee_sol) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (name, mint, sym, "open", time.time(), fill, size, snap["price_usd"], snap["price_usd"],
             pid or None, json.dumps(prm), self.regime, str(jq["out"]) if jq else None, slip, model, src,
             (evi or {}).get("ev"), ev.detail(evi) if evi and evi.get("ev") is not None else None,
             "short" if short else "long", fee_in if not config.CRYPTO else None),
        )
        self.conn.execute("UPDATE tokens SET status='traded' WHERE mint=?", (mint,))
        how = f", Jupiter cost {100 * slip:.2f}%" if jq else ""
        how += f", EV {100 * evi['ev']:+.2f}%" if evi and evi.get("ev") is not None else ""
        how += f", fees {fee_in:.4f}" if not config.CRYPTO else ""
        db.log_event(self.conn, "wallet", "open", f"Paper {'SHORT' if short else 'BUY'} {size:g} {config.UNIT} of {sym} ({name}, ×{w:.2f}{how})", mint)
        return cur.lastrowid

    def close(self, t, price, reason, liquidity, limit=None):
        """Sell an open paper trade. -> False when a limit sell could not fill yet (bot/limits.py), else True."""
        keys = t.keys()
        qty = t["qty_raw"] if "qty_raw" in keys else None
        model = config.FEE + (min(0.5, t["size_sol"] * config.UNIT_USD / liquidity) if liquidity and liquidity > 0 else 0.01)
        tp = json.loads(t["params"]) if t["params"] else {}
        short = strategies.is_short(tp)
        jq = self.jup(t["mint"], "sell", int(qty), model, liquidity) if qty and not short else None
        if short:  # buy the coins back; pay the borrow/funding cost; never lose more than the loss cap
            fill = strategies.close_fill(tp, price, t["size_sol"], liquidity) if liquidity else price * (1 + config.FEE)
            slip, src = None, None
        elif jq:  # what selling the exact coins we bought would really fetch right now, in SOL: the real round trip
            fill, slip, src = t["entry_price"] * (jq["out"] / 1e9) / t["size_sol"], jq["cost"], "jupiter"
        elif reason.startswith("liquidity pulled") and not liquidity:
            fill, slip, src = 0.0, None, None  # the pool is empty: nothing to sell into
        else:
            fill = fill_price(price, t["size_sol"], liquidity, "sell") if liquidity else price
            slip, src = None, None
        if not short and "(no data)" not in reason:  # limit sells: no fill below the limit (no live price: book it)
            ok, reason = limits.check(self.conn, "trades", t["id"], fill, price, reason, limit=limit)
            if not ok:
                self.conn.execute("UPDATE trades SET last_price=? WHERE id=?", (price, t["id"]))
                return False
        if not short and reason.startswith(("take profit", "trailing stop")) and t["entry_price"] and fill / t["entry_price"] - 1 <= -0.5:
            # the "gain" was a price spike on a drained pool (the real sell quote is near zero): a rug, not a profit,
            # and the spiked price is junk (kept out of last_price)
            reason, price = RUG_SPIKE, fill
        pnl = strategies.trade_pnl(tp, t["size_sol"], t["entry_price"], fill, (time.time() - t["entry_ts"]) / 3600)
        fee_sol = t["fee_sol"] if "fee_sol" in keys else None
        if fee_sol is not None and not config.CRYPTO:  # fees modelled for this trade (opened after they were added)
            proceeds = t["size_sol"] + pnl
            pc = self.conn.execute("SELECT pair_created_at FROM tokens WHERE mint=?", (t["mint"],)).fetchone()
            fee_sol += fees.swap_fee(proceeds, pc[0] if pc else None) if proceeds > 0 else config.NETWORK_FEE_SOL
            pnl -= fee_sol
        self.conn.execute(
            "UPDATE trades SET status='closed', exit_ts=?, exit_price=?, pnl_sol=?, exit_reason=?, last_price=?, "
            "exit_slip=?, fill_src=COALESCE(fill_src, ?), fee_sol=? WHERE id=?",
            (time.time(), fill, pnl, reason, price, slip, src, fee_sol, t["id"]),
        )
        how = f", Jupiter cost {100 * slip:.2f}%" if jq else ""
        db.log_event(self.conn, "wallet", "close",
                     f"Paper {'COVER' if short else 'SELL'} {t['symbol']} ({reason}{how}) {'+' if pnl >= 0 else ''}{pnl:.3f} {config.UNIT} "
                     f"{100 * pnl / t['size_sol']:+.1f}%" + (f" · {t['strategy']}" if "strategy" in keys else ""), t["mint"])
        return True

    def fast_exits(self):
        """Between full cycles: fetch live prices for the coins we hold and fire stops / targets right away."""
        opens = self.conn.execute("SELECT * FROM trades WHERE status='open'").fetchall()
        if not opens:
            return
        pairs = {r[0]: r[1] for r in self.conn.execute(
            "SELECT mint, pair_address FROM tokens WHERE mint IN (SELECT mint FROM trades WHERE status='open')")}
        q = quotes.fetch(self.http, [t["mint"] for t in opens], pairs)
        now, n = time.time(), 0
        sells = manual.pending(self.conn, "trades")
        for t in opens:
            if t["mint"] not in q or not t["params"]:
                continue
            price, liq = q[t["mint"]]
            if not price or price <= 0:
                continue
            r = self.conn.execute("SELECT price_usd, liquidity_usd FROM snapshots WHERE mint=? AND liquidity_usd > 0 "
                                  "ORDER BY ts DESC LIMIT 1", (t["mint"],)).fetchone()
            if not liq:  # crypto quotes carry no depth, and memecoin 0s are glitches: use the last snapshot's
                liq = r[1] if r else None
            if r:  # a spike the pool's liquidity doesn't back up is a feed glitch
                price = sane_price({"price_usd": r[0], "liquidity_usd": r[1]}, {"price_usd": price, "liquidity_usd": liq})
            tp = json.loads(t["params"])
            snap = {"price_usd": price, "liquidity_usd": liq, "ts": now}
            pos = {"entry_ts": t["entry_ts"], "entry_price": t["entry_price"],
                   "peak_price": strategies.best(tp, t["peak_price"] or t["entry_price"], price)}
            reason = exit_signal(tp, pos, snap)
            if reason == "time exit":  # time limits stay with the full cycle
                reason = None
            if not reason and t["id"] in sells:
                reason = manual.REASON
            if reason:
                lim = sells[t["id"]]["limit"] if reason == manual.REASON else None
                if self.close(t, price, reason, liq, limit=lim):
                    manual.done(self.conn, "trades", t["id"])
                    n += 1
            else:
                self.conn.execute("UPDATE trades SET last_price=?, peak_price=? WHERE id=?", (price, pos["peak_price"], t["id"]))
        self.conn.commit()
        return n

    def run(self):
        self.http = httpx.Client(headers={"user-agent": "quantling/0.1"})
        while not self.stopped:
            try:
                t0, age = time.time(), time.time() - db.snapshot_round(self.conn)
                self.step()
                log.info("cycle %.1f s, prices %.1f s old at start", time.time() - t0, age)
            except Exception:
                log.exception("trader step failed")
                db.beat(self.conn, "strategy", "error", "step failed, retrying")
                self.conn.commit()
            started, seen = time.time(), db.snapshot_round(self.conn)
            end, next_fast = started + config.TRADER_EVERY, started + config.FAST_EXIT_EVERY
            while not self.stopped and time.time() < end:
                time.sleep(0.25)
                now = time.time()
                if (config.EVENT_DRIVEN and now - started >= config.EVENT_MIN_GAP_S
                        and db.snapshot_round(self.conn) > seen):
                    break  # fresh prices just landed: decide now, not up to 15 s later
                if now >= next_fast and now < end - 1:
                    next_fast = now + config.FAST_EXIT_EVERY
                    try:
                        self.fast_exits()
                    except Exception:
                        log.exception("fast exit check failed")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # the 4-second price checks would flood the log
    conn = db.connect()
    trader = PaperTrader(conn)

    def stop(*_):
        trader.stopped = True
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    log.info("Paper trader running on %s. Ctrl+C to stop.", db.DB_PATH)
    trader.run()


if __name__ == "__main__":
    main()
