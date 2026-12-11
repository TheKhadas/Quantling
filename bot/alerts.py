"""Phone alerts and a daily report for both modes, through ntfy (free push app, no account needed).

Setup on the phone: install the "ntfy" app, tap +, and subscribe to the topic stored in data/notify.json.
The topic is a long random name, so only someone who knows it can read the messages. Paper trading only:
the messages carry paper P/L, never keys or wallet data.

Alerts (tuned to stay rare, ~1 an hour at most on a busy day): big wins and losses, rugs that cost real money,
guardrail pauses, and a process that keeps crashing. Silent day-so-far summaries at DIGEST_HOURS, and a daily
report at REPORT_HOUR local time (also saved to reports/).

Run:  python -m bot.alerts            (the 24/7 keeper runs it)
      python -m bot.alerts --test     send a test message
      python -m bot.alerts --report   send today's report now
"""
import datetime as dt
import json
import os
import logging
import secrets
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
CONF = ROOT / "data" / "notify.json"
STATE = ROOT / "data" / "alerts_state.json"
REPORTS = ROOT / "reports"
SUPERVISOR_LOG = ROOT / "logs" / "supervisor.log"
REPORT_HOUR = 8
DIGEST_HOURS = (14, 20)  # silent "day so far" summaries
JOURNAL_HOUR = 23        # nightly trade journal (lessons from the day's trades)
EVERY = 60
MAX_PER_HOUR = 8
CRASH_QUIET_H = 6  # one crash alert per process per 6 hours
# big = a trade whose profit or loss is at least big_pnl. rug_pnl: a rug exit alerts only if it lost at least this.
MODES = {
    "memecoin": {"db": ROOT / "data" / "bot.db", "unit": "SOL", "dp": 3, "big_pnl": 0.25, "rug_pnl": 0.1,
                 "label": "Memecoins"},
    "crypto": {"db": ROOT / "data" / "crypto.db", "unit": "USDT", "dp": 2, "big_pnl": 3.0, "rug_pnl": 3.0,
               "label": "Crypto"},
}
log = logging.getLogger("alerts")


def conf():
    if CONF.exists():
        return json.loads(CONF.read_text())
    c = {"server": "https://ntfy.sh", "topic": "quantling-" + secrets.token_hex(10), "enabled": True}
    CONF.parent.mkdir(exist_ok=True)
    CONF.write_text(json.dumps(c, indent=2))
    return c


def load_state():
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save_state(s):
    STATE.write_text(json.dumps(s, indent=2))


class Push:
    def __init__(self):
        self.c = conf()
        self.http = httpx.Client(headers={"user-agent": "quantling/0.1"}, timeout=10)
        self.sent = []

    def send(self, title, body, tags="", priority=3):
        if not self.c.get("enabled", True):
            return False
        now = time.time()
        self.sent = [t for t in self.sent if now - t < 3600]
        if len(self.sent) >= MAX_PER_HOUR and priority < 5:
            log.warning("alert limit reached, dropped: %s", title)
            return False
        try:
            r = self.http.post(f"{self.c['server'].rstrip('/')}/{self.c['topic']}", content=body.encode(),
                               headers={"Title": title.encode("utf-8"), "Tags": tags, "Priority": str(priority)})
            ok = r.status_code == 200
        except httpx.HTTPError as e:
            log.warning("push failed: %s", e)
            ok = False
        if ok:
            self.sent.append(now)
        log.info("push %s: %s", "sent" if ok else "FAILED", title)
        return ok


def connect(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def fmt(x, dp):
    return f"{x:+.{dp}f}"


# ---------------- alerts ----------------
def check_mode(push, mode, m, st):
    if not m["db"].exists():
        return
    c = connect(m["db"])
    key = f"{mode}_trade"
    last = st.get(key)
    if last is None:  # first run: start from now, don't replay history
        st[key] = c.execute("SELECT COALESCE(MAX(exit_ts), 0) FROM trades WHERE status='closed'").fetchone()[0]
        st[f"{mode}_event"] = c.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
        return
    for t in c.execute("SELECT * FROM trades WHERE status='closed' AND exit_ts > ? ORDER BY exit_ts", (last,)):
        st[key] = t["exit_ts"]
        ret = t["pnl_sol"] / t["size_sol"] if t["size_sol"] else 0
        rug = (t["exit_reason"] or "").startswith("liquidity pulled") or ret <= -0.6
        if (rug and -t["pnl_sol"] >= m["rug_pnl"]) or abs(t["pnl_sol"]) >= m["big_pnl"]:
            win = t["pnl_sol"] > 0
            title = (f"{m['label']}: RUG on {t['symbol']}" if rug else
                     f"{m['label']}: {'big win' if win else 'big loss'} on {t['symbol']}")
            body = (f"{fmt(t['pnl_sol'], m['dp'])} {m['unit']} ({100 * ret:+.1f}%) on the {t['strategy']} desk, "
                    f"held {(t['exit_ts'] - t['entry_ts']) / 60:.0f} min, exit: {t['exit_reason']}")
            push.send(title, body, "rotating_light" if rug else ("moneybag" if win else "small_red_triangle_down"),
                      4 if rug else 3)
    ev_key = f"{mode}_event"
    # (rugs on coins we already sold are no longer pushed: nothing to do about them, and it was most of the noise)
    for e in c.execute("SELECT id, stage, kind, message, mint FROM events WHERE id > ? AND "
                       "((stage='strategy' AND kind IN ('risk','bench','unbench')) OR (stage='research' AND kind='graduate')) ORDER BY id",
                       (st.get(ev_key, 0),)):
        st[ev_key] = e["id"]
        if e["kind"] == "graduate":
            push.send(f"{m['label']}: desk graduated", e["message"], "mortar_board", 3)
        elif e["kind"] in ("bench", "unbench"):
            push.send(f"{m['label']}: desk {'benched' if e['kind'] == 'bench' else 'back'}", e["message"],
                      "pause_button" if e["kind"] == "bench" else "arrow_forward", 3)
        elif e["kind"] == "risk":  # once per mode per day (a restart re-logs an active pause)
            dkey = f"{mode}_risk_day"
            day = dt.date.today().isoformat() + ("" if "hit" in e["message"] else "-cleared")
            if st.get(dkey) != day:
                st[dkey] = day
                push.send(f"{m['label']}: guardrail", e["message"], "octagonal_sign", 4)
    st[ev_key] = max(st.get(ev_key, 0), c.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0])
    c.close()


def check_keeper(push, st):
    if not SUPERVISOR_LOG.exists():
        return
    size = SUPERVISOR_LOG.stat().st_size
    pos = st.get("keeper_pos")
    if pos is None or pos > size:
        st["keeper_pos"] = size
        return
    with open(SUPERVISOR_LOG, "rb") as f:
        f.seek(pos)
        new = f.read().decode(errors="ignore")
    st["keeper_pos"] = size
    for line in new.splitlines():
        if "keeps dying" in line:
            msg = line.split(" ERROR ", 1)[-1]
            who = msg.split(" keeps dying")[0]
            quiet = st.setdefault("crash_quiet", {})
            if time.time() - quiet.get(who, 0) >= CRASH_QUIET_H * 3600:
                quiet[who] = time.time()
                push.send("Quantling: a process keeps crashing", msg, "warning", 4)


# ---------------- daily report ----------------
def mode_report(mode, m, t0, t1):
    if not m["db"].exists():
        return None
    c = connect(m["db"])
    u, dp = m["unit"], m["dp"]
    tr = c.execute("SELECT * FROM trades WHERE status='closed' AND exit_ts >= ? AND exit_ts < ?", (t0, t1)).fetchall()
    pnl = sum(t["pnl_sol"] for t in tr)
    wins = sum(t["pnl_sol"] > 0 for t in tr)
    lines = [f"{m['label']}: {fmt(pnl, dp)} {u} on {len(tr)} trades" + (f", {wins} won ({100 * wins / len(tr):.0f}%)" if tr else "")]
    if tr:
        best = max(tr, key=lambda t: t["pnl_sol"])
        worst = min(tr, key=lambda t: t["pnl_sol"])
        lines.append(f"  best {best['symbol']} {fmt(best['pnl_sol'], dp)} · worst {worst['symbol']} {fmt(worst['pnl_sol'], dp)}")
        desks = {}
        for t in tr:
            d = desks.setdefault(t["strategy"], [0, 0.0])
            d[0] += 1
            d[1] += t["pnl_sol"]
        lines.append("  desks: " + ", ".join(f"{k} {fmt(v[1], dp)} ({v[0]})" for k, v in
                                              sorted(desks.items(), key=lambda kv: -kv[1][1])))
    all_pnl = c.execute("SELECT COALESCE(SUM(pnl_sol), 0), COUNT(*) FROM trades WHERE status='closed'").fetchone()
    opens = c.execute("SELECT COUNT(*), COALESCE(SUM(size_sol), 0) FROM trades WHERE status='open'").fetchone()
    lines.append(f"  all time {fmt(all_pnl[0], dp)} {u} on {all_pnl[1]} trades · {opens[0]} open ({opens[1]:.{dp}f} {u})")
    meta = c.execute("SELECT value FROM kv WHERE key='meta_brain'").fetchone()
    if meta:
        lines.append(f"  meta-brain: {json.loads(meta[0]).get('why', '')}")
    c.close()
    return "\n".join(lines)


def digest(push):
    """Silent summary of the day so far (no sound, no vibration)."""
    t0 = dt.datetime.combine(dt.date.today(), dt.time()).timestamp()
    parts = [p for p in (mode_report(k, m, t0, time.time()) for k, m in MODES.items()) if p]
    push.send(f"Quantling · today so far ({dt.datetime.now():%H:%M})", "\n\n".join(parts) or "No data.", "chart_with_upwards_trend", 2)


def daily_report(push, day=None):
    """Report for the local day before `day` (default: yesterday)."""
    today = day or dt.date.today()
    t1 = dt.datetime.combine(today, dt.time()).timestamp()
    t0 = t1 - 86400
    label = (today - dt.timedelta(days=1)).isoformat()
    parts = [p for p in (mode_report(k, m, t0, t1) for k, m in MODES.items()) if p]
    body = "\n\n".join(parts) or "No data."
    REPORTS.mkdir(exist_ok=True)
    (REPORTS / f"{label}.md").write_text(f"# Quantling daily report, {label} (paper trading)\n\n" +
                                          "\n\n".join(f"```\n{p}\n```" for p in parts) + "\n")
    push.send(f"Quantling daily report · {label}", body, "bar_chart", 3)
    return body


def journal(push):
    """Nightly trade journal for both modes (bot/journal.py, run per mode so each uses its own settings)."""
    import subprocess
    parts = []
    for mode, m in MODES.items():
        if not m["db"].exists():
            continue
        env = dict(os.environ, BOT_DB=str(m["db"]), **({"BOT_MARKET": "crypto"} if mode == "crypto" else {}))
        env.pop("BOT_MARKET", None) if mode != "crypto" else None
        try:
            out = subprocess.run([sys.executable, "-m", "bot.journal"], cwd=str(ROOT), env=env, capture_output=True,
                                 text=True, timeout=300).stdout.strip()
        except Exception:
            log.exception("journal failed for %s", mode)
            continue
        if out:
            parts.append(out)
    body = "\n\n".join(parts) or "No trades today."
    REPORTS.mkdir(exist_ok=True)
    (REPORTS / f"journal-{dt.date.today().isoformat()}.md").write_text(
        f"# Quantling trade journal, {dt.date.today().isoformat()} (paper trading)\n\n" + body + "\n")
    push.send(f"Quantling journal · {dt.date.today():%a %d %b}", body[:3800], "notebook", 3)
    return body


STATUS_EVERY = 1800  # seconds between status summaries (Khadas: "run a check every 30 mins and report to me")


def _ro(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def status_summary(since):
    """-> (title, body, priority). Read-only snapshot of both bots, problems first."""
    now = time.time()
    probs, lines = [], []
    try:
        txt = subprocess.run(["ps", "axeww"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        txt = ""
    from .supervisor import MODES as SM
    for mode, m in SM.items():
        for w in m["workers"] + ["dashboard"]:
            mod = "dashboard.app" if w == "dashboard" else "bot." + w
            ok = any(f"-m {mod}" in l and (("BOT_MARKET=crypto" in l) == (mode == "crypto")) for l in txt.splitlines())
            if not ok:
                probs.append(f"{mode} {w} not running")
    b = _ro(ROOT / "data" / "bot.db")
    for r in b.execute("SELECT stage, status, ts, detail FROM heartbeat WHERE stage IN ('collector','strategy','executor')"):
        if r["stage"] != "executor" and now - r["ts"] > 180:
            probs.append(f"{r['stage']} heartbeat {(now - r['ts']) / 60:.0f} min old")
    x = _ro(ROOT / "data" / "exec.db")
    lv = x.execute("SELECT value FROM kv WHERE key='live_state'").fetchone()
    lv = json.loads(lv[0]) if lv else {}
    if lv.get("reasons"):
        probs.append("live HALTED: " + "; ".join(lv["reasons"])[:160])
    stuck = x.execute("SELECT COUNT(*) FROM orders WHERE mode='live' AND state IN ('intent','quoted','signed','sent') "
                      "AND ts_intent < ?", (now - 60,)).fetchone()[0]
    if stuck:
        probs.append(f"{stuck} live order(s) stuck")
    live = [r[0] for r in x.execute("SELECT strategy FROM exec_modes WHERE mode='live'")]
    lines.append(f"Live desks: {', '.join(live) or 'none'} · wallet {lv.get('sol') or 0:.4f} SOL · "
                 f"{lv.get('open', 0)} open · today {lv.get('day_pnl') or 0:+.4f} SOL")
    tr = x.execute("SELECT symbol, strategy, pnl_sol FROM orders WHERE mode='live' AND side='sell' AND pnl_sol IS NOT NULL "
                   "AND COALESCE(ts_done, ts_intent) >= ?", (since,)).fetchall()
    lines.append("Live trades since last: " + (", ".join(f"{r['symbol']} ({r['strategy']}) {r['pnl_sol']:+.4f}" for r in tr)
                                               if tr else "none"))
    top = b.execute("SELECT strategy, COUNT(*) n, SUM(pnl_sol) p FROM trades WHERE status='closed' AND exit_ts>=? "
                    "GROUP BY strategy ORDER BY p DESC", (since,)).fetchall()
    if top:
        lines.append("Paper 30 min: " + ", ".join(f"{r['strategy']} {r['p']:+.3f} ({r['n']})" for r in top[:3]) +
                     (f" · worst {top[-1]['strategy']} {top[-1]['p']:+.3f}" if len(top) > 3 else ""))
    ret = [r[0] for r in b.execute("SELECT message FROM events WHERE stage='research' AND kind='lab' AND ts>=? "
                                    "AND message LIKE '%retired%'", (since,))]
    if ret:
        lines.append("Retired: " + "; ".join(m.split(";")[0] for m in ret)[:200])
    errs = 0
    for f in (ROOT / "logs").glob("*.log"):
        try:
            if f.stat().st_mtime < since:
                continue
            now_s = time.localtime()
            now_sod, span, recent = now_s.tm_hour * 3600 + now_s.tm_min * 60 + now_s.tm_sec, time.time() - since, False
            for l in f.read_text(errors="ignore").splitlines()[-2000:]:
                if len(l) > 9 and l[2] == ":" and l[5] == ":" and l[8] == " " and l[:2].isdigit():
                    sod = int(l[:2]) * 3600 + int(l[3:5]) * 60 + int(l[6:8])
                    recent = (now_sod - sod) % 86400 <= span  # wraps past midnight correctly
                elif recent and l.startswith("Traceback"):
                    errs += 1
        except OSError:
            pass
    if errs:
        lines.append(f"Errors in recent logs: {errs} traceback(s)")
    try:
        cr = _ro(ROOT / "data" / "crypto.db")
        c = cr.execute("SELECT COUNT(*), COALESCE(SUM(pnl_sol), 0) FROM trades WHERE status='closed' AND exit_ts>=?", (since,)).fetchone()
        lines.append(f"Crypto paper 30 min: {c[0]} trades, {c[1]:+.2f} USDT")
        cr.close()
    except Exception:
        pass
    b.close()
    x.close()
    head = ("PROBLEMS: " + "; ".join(probs)) if probs else "All healthy"
    return (f"Quantling {dt.datetime.now():%H:%M} · " + ("needs attention" if probs else "all healthy"),
            head + "\n" + "\n".join(lines), 4 if probs else 2)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    push = Push()
    if "--test" in sys.argv:
        ok = push.send("Quantling alerts connected", "You'll get: big wins and losses (0.25 SOL / 3 USDT or more), "
                       "rugs that cost 0.1 SOL or more, guardrail pauses, crashes, silent summaries at 14:00 and 20:00, "
                       "and the daily report at 08:00.", "white_check_mark", 4)
        print("sent" if ok else "failed", "· topic:", push.c["topic"])
        return
    if "--status" in sys.argv:
        t, body, pr = status_summary(time.time() - STATUS_EVERY)
        print(t, body, sep="\n")
        if "--send" in sys.argv:
            push.send(t, body, "clipboard", pr)
        return
    if "--journal" in sys.argv:
        print(journal(push))
        return
    if "--report" in sys.argv:
        print(daily_report(push, dt.date.today() + dt.timedelta(days=1)))  # today so far
        return
    stopped = False

    def stop(*_):
        nonlocal stopped
        stopped = True
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    log.info("alerts running, topic %s (subscribe in the ntfy app)", push.c["topic"])
    while not stopped:
        st = load_state()
        try:
            for k, m in MODES.items():
                check_mode(push, k, m, st)
            check_keeper(push, st)
            now = dt.datetime.now()
            if now.hour >= REPORT_HOUR and st.get("report_day") != now.date().isoformat():
                if "report_day" in st:  # not on the very first run
                    daily_report(push)
                st["report_day"] = now.date().isoformat()
            if now.hour >= JOURNAL_HOUR and st.get("journal_day") != now.date().isoformat():
                if "journal_day" in st or now.hour == JOURNAL_HOUR:
                    journal(push)
                st["journal_day"] = now.date().isoformat()
            if time.time() - st.get("status_ts", 0) >= STATUS_EVERY:
                t, body, pr = status_summary(st.get("status_ts") or time.time() - STATUS_EVERY)
                push.send(t, body, "clipboard", pr)
                st["status_ts"] = time.time()
            slot = max((h for h in DIGEST_HOURS if now.hour >= h), default=None)
            if slot is not None and st.get("digest") != f"{now.date()}-{slot}":
                if "digest" in st:  # not on the very first run
                    digest(push)
                st["digest"] = f"{now.date()}-{slot}"
        except Exception:
            log.exception("alert check failed")
        save_state(st)
        end = time.time() + EVERY
        while not stopped and time.time() < end:
            time.sleep(1)


if __name__ == "__main__":
    main()
