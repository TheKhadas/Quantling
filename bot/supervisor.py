"""24/7 keeper: keeps the Mac awake and restarts any Quantling process that dies.

Watches all workers of both modes (memecoins on :8050, crypto on :8051). Processes that are already running
(started by start.sh or by hand) are adopted, not restarted. Paper trading only, like everything else.

Run:  python -m bot.supervisor        (or ./start.sh 247 to also start it at login)
Stop: ./start.sh stop                 (stops the keeper first so it does not bring things back)
Pause one mode: touch data/HOLD-memecoin or data/HOLD-crypto (the keeper leaves that mode alone).
"""
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = str(ROOT / ".venv" / "bin" / "python")
CHECK_EVERY = 30          # seconds between checks
GRACE = 20                # a process must be missing for this long before it is restarted (no double starts)
MAX_RESTARTS = 5          # restarts of one process inside WINDOW before backing off
WINDOW = 600
BACKOFF = 900             # seconds to wait after a crash loop before trying again

MODES = {
    "memecoin": {
        "env": {"BOT_DB": str(ROOT / "data" / "bot.db")},
        "log": "",
        "workers": ["collector", "rescreen", "trader", "optimizer", "research", "tracker", "smartmoney",
                    "timemachine", "alerts", "backfill", "rugwatch", "executor", "pipeline"],  # alerts covers both modes
    },
    "crypto": {
        "env": {"BOT_DB": str(ROOT / "data" / "crypto.db"), "BOT_MARKET": "crypto", "BOT_PORT": "8051"},
        "log": "crypto-",
        "workers": ["crypto", "trader", "optimizer", "research", "news", "timemachine"],
    },
}

log = logging.getLogger("supervisor")


def jobs():
    for mode, m in MODES.items():
        for w in m["workers"]:
            yield (mode, "bot." + w), m, f"{m['log']}{w}.log"
        yield (mode, "dashboard.app"), m, f"{m['log']}dashboard.log"


def running():
    """{(mode, module): pid} for every Quantling process alive now. One `ps` call (env included, to tell modes apart)."""
    out = {}
    try:
        txt = subprocess.run(["ps", "axeww"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        log.exception("ps failed")
        return None
    for line in txt.splitlines()[1:]:
        parts = line.strip().split(None, 1)
        if len(parts) < 2 or not parts[0].isdigit() or " -m " not in parts[1] or "python" not in parts[1].lower():
            continue
        cmd = parts[1]
        mod = cmd.split(" -m ", 1)[1].split()[0]
        if not (mod.startswith("bot.") or mod == "dashboard.app") or mod in ("bot.supervisor", "bot.demo"):
            continue
        if "BOT_DB=" in cmd and "demo.db" in cmd:
            continue
        mode = "crypto" if "BOT_MARKET=crypto" in cmd else "memecoin"
        out[(mode, mod)] = int(parts[0])
    return out


def start(mode, mod, m, logname):
    env = dict(os.environ)
    env.pop("BOT_MARKET", None)
    env.pop("BOT_PORT", None)
    env.update(m["env"])
    (ROOT / "logs").mkdir(exist_ok=True)
    fh = open(ROOT / "logs" / logname, "ab")
    p = subprocess.Popen([PY, "-m", mod], cwd=ROOT, env=env, stdout=fh, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, start_new_session=True)  # keeps running if the keeper stops
    fh.close()
    return p.pid


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    # keep the Mac awake (system, idle and disk sleep) for as long as this keeper runs; the screen may still sleep
    awake = subprocess.Popen(["/usr/bin/caffeinate", "-ims", "-w", str(os.getpid())])
    stopped = False

    def stop(*_):
        nonlocal stopped
        stopped = True
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    missing_since, restarts, hold_until = {}, {}, {}
    log.info("keeper running: %d processes watched, Mac kept awake (caffeinate pid %d)",
             sum(1 for _ in jobs()), awake.pid)
    while not stopped:
        alive = running()
        now = time.time()
        if alive is not None:
            for (mode, mod), m, logname in jobs():
                key = (mode, mod)
                if key in alive:
                    missing_since.pop(key, None)
                    continue
                if (ROOT / "data" / f"HOLD-{mode}").exists() or now < hold_until.get(key, 0):
                    continue
                first = missing_since.setdefault(key, now)
                if now - first < GRACE:
                    continue
                recent = [t for t in restarts.get(key, []) if now - t < WINDOW]
                if len(recent) >= MAX_RESTARTS:
                    log.error("%s %s keeps dying (%d restarts in %d min): waiting %d min, see logs/%s",
                              mode, mod, len(recent), WINDOW // 60, BACKOFF // 60, logname)
                    hold_until[key] = now + BACKOFF
                    restarts[key] = []
                    continue
                pid = start(mode, mod, m, logname)
                restarts[key] = recent + [now]
                missing_since.pop(key, None)
                log.warning("%s %s was not running: restarted (pid %d)", mode, mod, pid)
        if awake.poll() is not None:  # caffeinate ended for some reason: start it again
            awake = subprocess.Popen(["/usr/bin/caffeinate", "-ims", "-w", str(os.getpid())])
        end = time.time() + CHECK_EVERY
        while not stopped and time.time() < end:
            time.sleep(1)
    awake.terminate()
    log.info("keeper stopped (workers keep running)")


if __name__ == "__main__":
    sys.exit(main())
