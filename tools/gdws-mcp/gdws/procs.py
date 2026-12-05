"""Processes and files: spawning at below-normal priority, liveness, sizes, a delete that never follows links."""
from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from pathlib import Path

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None

WIN = os.name == "nt"
BELOW_NORMAL = 0x00004000
NEW_GROUP = 0x00000200
NO_WINDOW = 0x08000000
BREAKAWAY = 0x01000000


class Procs:
    """Everything that touches processes, so tests can replace it.

    `platform` is the machine's ("windows" or "linux"); it decides exe names and how below-normal priority is set
    (BELOW_NORMAL_PRIORITY_CLASS on Windows, nice on Linux). Defaults to the host's.
    """

    def __init__(self, platform: str | None = None, nice: int = 10):
        self.platform = platform or ("windows" if WIN else "linux")
        self.nice = nice

    @property
    def win(self) -> bool:
        return self.platform == "windows"

    def pid_alive(self, pid: int | None) -> bool:
        if not pid:
            return False
        if psutil:
            try:
                p = psutil.Process(int(pid))
                return p.is_running() and p.status() != getattr(psutil, "STATUS_ZOMBIE", "zombie")
            except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
                return False
        try:
            os.kill(int(pid), 0)
            return True
        except OSError:
            return False

    def image_running(self, name: str) -> bool:
        if not name:
            return False
        return image_matches(self._names(), name, self.platform)

    def count_games(self) -> int:
        """melee* game processes on the machine (agent runs, oracles' engines, the owner's game)."""
        return count_game_names(self._names(), self.platform)

    def _names(self) -> list[str]:
        if psutil:
            out = []
            for p in psutil.process_iter(["name"]):
                n = p.info.get("name")
                if n:
                    out.append(n.lower())
            return out
        if WIN:  # pragma: no cover
            r = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True)
            return [ln.split(",")[0].strip('"').lower() for ln in r.stdout.splitlines() if ln]
        try:  # pragma: no cover - Linux without psutil
            return [Path(f"/proc/{d}/comm").read_text().strip().lower() for d in os.listdir("/proc") if d.isdigit()
                    and os.path.exists(f"/proc/{d}/comm")]
        except OSError:
            return []

    def run(self, cmd: list[str], cwd: Path, env: dict, log: Path, timeout: float | None = None) -> int:
        """Run to completion at below-normal priority, output appended to `log`. Returns the exit code (124 on timeout)."""
        log.parent.mkdir(parents=True, exist_ok=True)
        full_env = {**os.environ, **env}
        with open(log, "ab") as f:
            f.write(f"\n$ {' '.join(map(str, cmd))}\n".encode())
            f.flush()
            p = subprocess.Popen(cmd, cwd=str(cwd), env=full_env, stdout=f, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, **prio_kwargs(self.platform, detached=False, nice=self.nice))
            try:
                return p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                kill_tree(p.pid)
                f.write(b"\n[gdws] timed out; process tree killed\n")
                return 124

    def start_split(self, cmd: list[str], cwd: Path, env: dict, out: Path, err: Path) -> Child:
        return start_split(self.platform, cmd, cwd, env, out, err, self.nice)

    def spawn(self, cmd: list[str], cwd: Path, env: dict, log: Path) -> int:
        """Start detached at below-normal priority; returns the pid."""
        log.parent.mkdir(parents=True, exist_ok=True)
        full_env = {**os.environ, **env}
        f = open(log, "ab")
        try:
            kw = prio_kwargs(self.platform, detached=True, nice=self.nice)
            try:
                p = subprocess.Popen(cmd, cwd=str(cwd), env=full_env, stdout=f, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, **kw)
            except OSError:
                if self.win:  # the job object may forbid breakaway
                    kw["creationflags"] &= ~BREAKAWAY
                p = subprocess.Popen(cmd, cwd=str(cwd), env=full_env, stdout=f, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, **kw)
            return p.pid
        finally:
            f.close()


class Child:
    """A started child: poll() / wait() / kill(). Tests substitute their own."""

    def __init__(self, popen: subprocess.Popen):
        self._p = popen
        self.pid = popen.pid

    def poll(self):
        return self._p.poll()

    def kill(self) -> None:
        kill_tree(self.pid)
        try:
            self._p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass


def start_split(platform: str, cmd: list[str], cwd: Path, env: dict, out: Path, err: Path, nice: int = 10) -> Child:
    """Start `cmd` (no shell) at below-normal priority with stdout > out and stderr > err."""
    out.parent.mkdir(parents=True, exist_ok=True)
    err.parent.mkdir(parents=True, exist_ok=True)
    full_env = {**os.environ, **env}
    full_env = {k: v for k, v in full_env.items() if v is not None}      # an env value of None removes the variable
    kw = prio_kwargs(platform, detached=False, nice=nice)
    if platform == "windows":
        kw["creationflags"] = kw.get("creationflags", 0) | NO_WINDOW
    with open(out, "wb") as fo, open(err, "wb") as fe:
        p = subprocess.Popen(cmd, cwd=str(cwd), env=full_env, stdout=fo, stderr=fe, stdin=subprocess.DEVNULL, **kw)
    return Child(p)


def prio_kwargs(platform: str, detached: bool, nice: int = 10) -> dict:
    """Popen kwargs for a below-normal child: a priority class on Windows, os.nice(n) in the child on Linux."""
    if platform == "windows":
        flags = BELOW_NORMAL
        if detached:
            flags |= NEW_GROUP | NO_WINDOW | BREAKAWAY
        return {"creationflags": flags}
    kw = {"preexec_fn": _nicer(nice)}
    if detached:
        kw["start_new_session"] = True
    return kw


def _nicer(n: int):
    def f():  # runs in the child between fork and exec
        try:
            os.nice(n)
        except OSError:
            pass
        # No core dumps from agent children: systemd-coredump keeps them on the system partition
        # (/var/lib/systemd/coredump), and the laptop's / filled with 4 GB of agent cores nobody read (owner, Nov 28:
        # "dont use the system partition"). Crash triage uses the game's own crashlogs instead.
        try:
            import resource
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        except (ImportError, OSError, ValueError):
            pass
    return f


def image_matches(names: list[str], want: str, platform: str) -> bool:
    """Whether a process image `want` (with or without .exe) is among `names` (lower case)."""
    if not want:
        return False
    w = want.lower()
    stem = w[:-4] if w.endswith(".exe") else w
    if platform == "windows":
        return any(n in (stem, stem + ".exe") for n in names)
    # Linux: comm is the file name without an extension, cut to 15 characters
    return any(n in (stem, w) or (len(stem) > 15 and n == stem[:15]) for n in names)


def count_game_names(names: list[str], platform: str) -> int:
    if platform == "windows":
        return sum(1 for n in names if n.startswith("melee") and (n.endswith(".exe") or "." not in n))
    return sum(1 for n in names if n.startswith("melee") and "." not in n)


def kill_tree(pid: int) -> None:
    if psutil:
        try:
            parent = psutil.Process(pid)
            for c in parent.children(recursive=True):
                try:
                    c.kill()
                except psutil.Error:
                    pass
            parent.kill()
        except psutil.Error:
            pass


def git(repo: Path, *args: str, check: bool = False, timeout: float = 300) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=timeout,
                       stdin=subprocess.DEVNULL)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.strip() or r.stdout.strip()}")
    return r


# ---------------------------------------------------------------- files

def _ext(p: str) -> str:
    """Windows extended-length path so deep cargo trees (> 260 chars) can be removed."""
    if WIN and not p.startswith("\\\\?\\"):
        return "\\\\?\\" + os.path.abspath(p)
    return p


def _is_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)  # reparse point


def walk_no_links(root: Path):
    """Yield (path, lstat) for everything under root (root included); links/junctions are yielded, not entered."""
    stack = [_ext(str(root))]
    while stack:
        p = stack.pop()
        try:
            st = os.lstat(p)
        except OSError:
            continue
        yield p, st
        if stat.S_ISDIR(st.st_mode) and not _is_link(st):
            try:
                with os.scandir(p) as it:
                    stack.extend(e.path for e in it)
            except OSError:
                continue


def tree_size(root: Path) -> int:
    if not os.path.lexists(_ext(str(root))):
        return 0
    return sum(st.st_size for _, st in walk_no_links(root) if not stat.S_ISDIR(st.st_mode) and not _is_link(st))


def newest_mtime(root: Path, depth: int = 2) -> float:
    """Newest mtime of root and its entries down to `depth` levels (cheap enough for 18 GB cargo trees)."""
    best = 0.0
    level = [str(root)]
    for d in range(depth + 1):
        nxt = []
        for p in level:
            try:
                st = os.lstat(p)
            except OSError:
                continue
            best = max(best, st.st_mtime)
            if d < depth and stat.S_ISDIR(st.st_mode) and not _is_link(st):
                try:
                    with os.scandir(p) as it:
                        nxt.extend(e.path for e in it)
                except OSError:
                    pass
        level = nxt
    return best


def remove_tree(root: Path) -> None:
    """Delete root without ever following a symlink or junction (a link is removed, its target is not touched)."""
    p = _ext(str(root))
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return
    _rm(p, st)


def _rm(p: str, st: os.stat_result) -> None:
    if _is_link(st):
        try:
            os.unlink(p)
        except (IsADirectoryError, PermissionError, OSError):
            os.rmdir(p)  # a directory junction/symlink: rmdir removes the link only
        return
    if stat.S_ISDIR(st.st_mode):
        with os.scandir(p) as it:
            entries = [(e.path, e.stat(follow_symlinks=False)) for e in it]
        for ep, est in entries:
            _rm(ep, est)
        for _ in range(3):
            try:
                os.rmdir(p)
                return
            except OSError:
                time.sleep(0.2)
        os.rmdir(p)
        return
    try:
        os.unlink(p)
    except PermissionError:
        os.chmod(p, stat.S_IWRITE)
        os.unlink(p)


def python_exe() -> str:
    return sys.executable
