"""A portable slot lock with the semantics of the desktop's scratch/buildlock.sh, for machines without it (Linux).

Same layout, so gdws's owner-play and lock-holder checks read both:
  <lock_dir>/.cargo-build.lock, .cargo-build.lock.2 .. .4    heavy slots (N = build_slots, 1..4)
  <lock_dir>/.cargo-build.lock.L1 .. .L4                     light slots (cargo check, single-crate tests)
  each slot dir holds `owner` (the owner name, one line), `since` (epoch seconds) and `holder.json`
  ({owner, pid, host, since}) for stale-lock recovery.

Rules (as buildlock.sh):
  - slot 1 is always available; heavy slots 2+ only while 8 GB of memory is available, light slots while 4 GB is;
  - one heavy slot per lane: owners differing only by a -b / -2 / -b2 suffix share the slot their lane holds;
  - release frees a slot only for its owner; `run` takes, runs the command, and always releases.
Added here: a slot whose holder pid is gone (same host), whose holder is older than `stale_after` seconds, or that
was left half-made (no owner file for a minute) is recovered: renamed aside atomically, then removed.

  python buildlock.py take [--light] <owner> [max_wait_s]
  python buildlock.py release [--light] <owner>
  python buildlock.py status
  python buildlock.py run [--light] <owner> <command...>
  (--dir, --slots, --light-slots, or GDWS_LOCK_DIR / GDWS_BUILD_SLOTS / GDWS_LIGHT_SLOTS)
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

GB_KB = 1024 * 1024
MIN_FREE_HEAVY_KB = 8 * GB_KB
MIN_FREE_LIGHT_KB = 4 * GB_KB
LANE_SUFFIX = re.compile(r"[-_](b|bb|[0-9]+|b[0-9]+)$")


def lane_of(owner: str) -> str:
    return LANE_SUFFIX.sub("", owner)


def mem_available_kb() -> int:
    try:
        import psutil
        return int(psutil.virtual_memory().available // 1024)
    except Exception:  # noqa: BLE001
        pass
    try:
        for ln in open("/proc/meminfo", encoding="ascii"):
            if ln.startswith("MemAvailable:"):
                return int(ln.split()[1])
    except OSError:
        pass
    return 0


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import psutil
        try:
            p = psutil.Process(pid)
            return p.is_running() and p.status() != getattr(psutil, "STATUS_ZOMBIE", "zombie")
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return False
    except ImportError:
        pass
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


class SlotLock:
    def __init__(self, lock_dir: Path, slots: int = 1, light_slots: int = 2, memfree=mem_available_kb,
                 alive=pid_alive, host: str | None = None, now=time.time, stale_after: float = 12 * 3600):
        self.dir = Path(lock_dir)
        self.slots = min(max(int(slots), 1), 4)
        self.light_slots = min(max(int(light_slots), 1), 4)
        self.memfree = memfree
        self.alive = alive
        self.host = host or socket.gethostname()
        self.now = now
        self.stale_after = stale_after

    # ------------------------------------------------------------ layout
    def slot_dir(self, i: int, light: bool = False) -> Path:
        if light:
            return self.dir / f".cargo-build.lock.L{i}"
        return self.dir / (".cargo-build.lock" if i == 1 else f".cargo-build.lock.{i}")

    def holder(self, i: int, light: bool = False) -> str | None:
        try:
            return (self.slot_dir(i, light) / "owner").read_text(encoding="utf-8").strip() or None
        except (FileNotFoundError, NotADirectoryError):
            return None

    def _mine(self, owner: str, light: bool) -> int | None:
        for i in range(1, 5):
            if self.holder(i, light) == owner:
                return i
        return None

    def _lane_holder(self, owner: str) -> str | None:
        for i in range(1, 5):
            h = self.holder(i)
            if h and h != owner and lane_of(h) == lane_of(owner):
                return h
        return None

    # ------------------------------------------------------------ stale recovery
    def stale_reason(self, d: Path) -> str | None:
        try:
            st = d.stat()
        except FileNotFoundError:
            return None
        try:
            info = json.loads((d / "holder.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, NotADirectoryError, json.JSONDecodeError):
            info = None
        if info is None:
            if not (d / "owner").exists() and self.now() - st.st_mtime > 60:
                return "half-made slot (no owner file)"
            if (d / "owner").exists() and self.now() - st.st_mtime > self.stale_after:
                return "no holder record and older than the stale limit"
            return None
        if info.get("host") == self.host and not self.alive(int(info.get("pid") or 0)):
            return f"holder pid {info.get('pid')} is gone"
        if self.now() - float(info.get("since") or 0) > self.stale_after:
            return f"held for more than {self.stale_after / 3600:.0f} h"
        return None

    def recover(self, d: Path) -> str | None:
        why = self.stale_reason(d)
        if not why:
            return None
        aside = d.with_name(f"{d.name}.stale-{uuid.uuid4().hex[:8]}")
        try:
            os.rename(d, aside)           # atomic: exactly one recoverer wins
        except OSError:
            return None
        shutil.rmtree(aside, ignore_errors=True)
        self._note(f"recovered {d.name}: {why}")
        return why

    # ------------------------------------------------------------ take / release
    def try_take(self, owner: str, light: bool = False, pid: int | None = None) -> int | str | None:
        """One attempt. Returns the slot number, the lane holder's name (shared slot), or None (all busy)."""
        if not owner:
            raise ValueError("owner required")
        mine = self._mine(owner, light)
        if mine:
            return mine
        if not light:
            h = self._lane_holder(owner)
            if h:
                return h
        n = self.light_slots if light else self.slots
        need = MIN_FREE_LIGHT_KB if light else MIN_FREE_HEAVY_KB
        self.dir.mkdir(parents=True, exist_ok=True)
        for i in range(1, n + 1):
            if (light or i > 1) and self.memfree() < need:
                break
            d = self.slot_dir(i, light)
            for _attempt in range(2):
                try:
                    os.mkdir(d)
                except FileExistsError:
                    if self.recover(d):
                        continue
                    break
                since = int(self.now())
                info = {"owner": owner, "pid": int(pid or os.getpid()), "host": self.host, "since": since}
                (d / "holder.json").write_text(json.dumps(info), encoding="utf-8")
                (d / "since").write_text(f"{since}\n", encoding="utf-8")
                (d / "owner").write_text(owner + "\n", encoding="utf-8")
                self._note(f"take {'light=' if light else 'slot='}{i} owner={owner}")
                return i
        return None

    def take(self, owner: str, light: bool = False, max_wait: float = 7200, poll: float | None = None,
             pid: int | None = None) -> int | str | None:
        poll = poll if poll is not None else (5 if light else 10)
        t0 = self.now()
        while True:
            got = self.try_take(owner, light, pid)
            if got is not None:
                return got
            if self.now() - t0 >= max_wait:
                return None
            time.sleep(poll)

    def release(self, owner: str, light: bool = False) -> bool:
        i = self._mine(owner, light)
        if i:
            d = self.slot_dir(i, light)
            aside = d.with_name(f"{d.name}.rel-{uuid.uuid4().hex[:8]}")
            try:
                os.rename(d, aside)
                shutil.rmtree(aside, ignore_errors=True)
            except OSError:
                shutil.rmtree(d, ignore_errors=True)
            self._note(f"release {'light=' if light else 'slot='}{i} owner={owner}")
            return True
        if not light and self._lane_holder(owner):
            return True               # we shared our lane's slot; its holder releases it
        return not self.slot_dir(1, light).exists()

    def status(self) -> list[dict]:
        out = []
        for light in (False, True):
            for i in range(1, 5):
                d = self.slot_dir(i, light)
                if d.is_dir():
                    try:
                        since = float((d / "since").read_text().strip())
                    except (OSError, ValueError):
                        since = self.now()
                    out.append({"slot": f"L{i}" if light else str(i), "owner": self.holder(i, light),
                                "held_s": int(self.now() - since), "stale": self.stale_reason(d)})
        return out

    def _note(self, msg: str) -> None:
        try:
            with open(self.dir / "buildslots.log", "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%F %T')} {msg} memfree_mb={self.memfree() // 1024}\n")
        except OSError:
            pass


def from_env(argv_dir: str | None = None, slots: str | None = None, light: str | None = None) -> SlotLock:
    env = os.environ
    d = argv_dir or env.get("GDWS_LOCK_DIR")
    if not d:
        raise SystemExit("buildlock: --dir or GDWS_LOCK_DIR is required")
    return SlotLock(Path(d), int(slots or env.get("GDWS_BUILD_SLOTS", 1)), int(light or env.get("GDWS_LIGHT_SLOTS", 2)))


def main(argv: list[str]) -> int:
    opts = {"--dir": None, "--slots": None, "--light-slots": None}
    args = list(argv)
    while args and args[0] in opts:
        opts[args[0]] = args[1]
        args = args[2:]
    if not args:
        print(__doc__)
        return 2
    cmd, rest = args[0], args[1:]
    light = bool(rest) and rest[0] == "--light"
    if light:
        rest = rest[1:]
    lk = from_env(opts["--dir"], opts["--slots"], opts["--light-slots"])
    if cmd == "status":
        st = lk.status()
        for s in st:
            print(f"slot {s['slot']} held by {s['owner']} for {s['held_s']}s" + (f" (stale: {s['stale']})" if s["stale"] else ""))
        if not st:
            print("FREE")
        print(f"slots allowed: {lk.slots}, light: {lk.light_slots}, available memory: {mem_available_kb() // 1024} MB")
        return 0
    if not rest:
        print("owner required", file=sys.stderr)
        return 2
    owner = rest[0]
    if cmd == "take":
        got = lk.take(owner, light, float(rest[1]) if len(rest) > 1 else 7200, pid=os.getppid())
        if got is None:
            print("buildlock: timed out waiting", file=sys.stderr)
            return 1
        if isinstance(got, str):
            print(f"buildlock: '{owner}' shares the slot of '{got}' (same lane)", file=sys.stderr)
        return 0
    if cmd == "release":
        if lk.release(owner, light):
            return 0
        print(f"buildlock: not released, '{owner}' holds no slot", file=sys.stderr)
        return 1
    if cmd == "run":
        command = rest[1:]
        if not command:
            print("command required", file=sys.stderr)
            return 2
        got = lk.take(owner, light, 7200)
        if got is None:
            print("buildlock: timed out waiting", file=sys.stderr)
            return 1
        child = None

        def stop(signum, _frame):
            if child and child.poll() is None:
                child.terminate()
            raise SystemExit(128 + signum)

        for s in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):
            if s is not None:
                signal.signal(s, stop)
        rc = 1
        try:
            child = subprocess.Popen(command)
            rc = child.wait()
        finally:
            if isinstance(got, int):
                lk.release(owner, light)
        return rc
    print("usage: buildlock.py take|release|status|run [--light] <owner> ...", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
