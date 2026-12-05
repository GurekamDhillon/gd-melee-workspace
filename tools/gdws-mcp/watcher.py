"""The event watcher: appends to scratch/gdws/events.jsonl (and posts to Discord when configured).

It notices: the owner's game exiting, a drive under 25 GB free, new lines in scratch/slippi-upstream/NEW-GAMEPLAY.txt
(daily.sh), and lane processes (background builds/merges/game runs) ending.

  python tools/gdws-mcp/watcher.py --once          one pass (for a scheduled task every 5 minutes)
  python tools/gdws-mcp/watcher.py --until-idle    loop until no owner game and no lane process runs (owner_play and
                                                   wait=false tools start this one themselves)
  python tools/gdws-mcp/watcher.py                 loop forever
  --interval SECONDS (default 30)
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gdws.config import load  # noqa: E402
from gdws.core import Workspace  # noqa: E402
from gdws.store import log  # noqa: E402


def tunnel_health(ws) -> str:
    """The coordinator link: a tailcat forward hangs instead of exiting when the VPS side restarts (seen Nov 28), so
    after two failed heartbeats in a row the forward is restarted. The address is a secret kept in the per-machine
    config dir (coordinator.tcaddr); it is never logged. Windows only here: the laptop has its own systemd health
    check. Returns what it did, for the watcher log."""
    if not ws.cfg.coordinator_url or os.name != "nt":
        return "skip"
    import subprocess
    cfgdir = Path(os.environ.get("APPDATA", "")) / "gdws"
    addr_file, fails_file = cfgdir / "coordinator.tcaddr", ws.cfg.state / "tunnel_fails"
    try:
        ok = bool(ws.heartbeat().get("ok"))
    except Exception:  # noqa: BLE001 - any failure counts as a failed heartbeat
        ok = False
    if ok:
        fails_file.unlink(missing_ok=True)
        return "ok"
    try:
        fails = int(fails_file.read_text().strip()) + 1
    except (FileNotFoundError, ValueError):
        fails = 1
    fails_file.parent.mkdir(parents=True, exist_ok=True)
    fails_file.write_text(str(fails))
    if fails < 2 or not addr_file.is_file():
        return f"heartbeat failed ({fails})"
    tailcat = Path(os.environ.get("LOCALAPPDATA", "")) / "tailcat" / "tailcat.exe"
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Get-CimInstance Win32_Process -Filter \"Name='tailcat.exe'\" | Where-Object { $_.CommandLine -match ' forward ' } | "
                    "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"], capture_output=True, timeout=30)
    port = ws.cfg.coordinator_url.rsplit(":", 1)[-1].strip("/")
    subprocess.Popen([str(tailcat), "forward", addr_file.read_text().strip(), port],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                     creationflags=0x08000000 | 0x00000008)   # no window, detached
    fails_file.unlink(missing_ok=True)
    return "coordinator tunnel restarted after 2 failed heartbeats"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--until-idle", action="store_true")
    ap.add_argument("--interval", type=float, default=30.0)
    a = ap.parse_args()
    ws = Workspace(load())
    if a.once:
        for ev in ws.watch_once():
            print(ev.get("text"))
        r = tunnel_health(ws)
        if r not in ("ok", "skip"):
            log(ws.cfg, f"watcher: {r}")
        return 0
    pidf = ws.cfg.watcher_pid
    try:
        other = int(pidf.read_text().strip())
    except (FileNotFoundError, ValueError):
        other = 0
    if other and other != os.getpid() and ws.procs.pid_alive(other):
        print(f"watcher already running (pid {other})")
        return 0
    pidf.parent.mkdir(parents=True, exist_ok=True)
    pidf.write_text(str(os.getpid()))
    log(ws.cfg, f"watcher start pid={os.getpid()} until_idle={a.until_idle}")
    try:
        idle_passes = 0
        while True:
            try:
                ws.watch_once()
            except Exception as e:  # noqa: BLE001 - keep watching
                log(ws.cfg, f"watcher pass failed: {type(e).__name__}: {e}")
            if a.until_idle:
                idle_passes = 0 if ws.busy() else idle_passes + 1
                if idle_passes >= 2:
                    break
            time.sleep(a.interval)
    finally:
        try:
            if pidf.read_text().strip() == str(os.getpid()):
                pidf.unlink()
        except FileNotFoundError:
            pass
        log(ws.cfg, f"watcher stop pid={os.getpid()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
