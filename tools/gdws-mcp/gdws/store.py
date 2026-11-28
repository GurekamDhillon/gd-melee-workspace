"""The two state files: the lane registry (JSON) and the append-only event log (JSON lines)."""
from __future__ import annotations

import contextlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from .config import Config


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@contextlib.contextmanager
def file_lock(path: Path, timeout: float = 15.0, stale: float = 60.0):
    """A cross-process lock: an exclusive-create lock file. A lock older than `stale` seconds is broken."""
    lock = Path(str(path) + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > stale:
                    lock.unlink()
                    continue
            except FileNotFoundError:
                continue
            if time.time() - t0 > timeout:
                raise TimeoutError(f"lock busy: {lock}")
            time.sleep(0.05)
    try:
        yield
    finally:
        with contextlib.suppress(FileNotFoundError):
            lock.unlink()


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


class Registry:
    """lanes.json: {"lanes": {name: {worktree, branch, target, bin, status, processes, last_report, ...}}}"""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def load(self) -> dict:
        return read_json(self.cfg.lanes_file, {"lanes": {}})

    @contextlib.contextmanager
    def edit(self):
        with file_lock(self.cfg.lanes_file):
            data = self.load()
            yield data
            write_json(self.cfg.lanes_file, data)

    def get(self, name: str) -> dict | None:
        return self.load()["lanes"].get(name)


class EventLog:
    """events.jsonl, append-only. A line's 1-based index is its seq; `since` takes a seq or an ISO time."""

    def __init__(self, cfg: Config, on_append=None):
        self.cfg = cfg
        self.on_append = on_append      # e.g. the coordinator mirror; called after the local write

    def append(self, kind: str, text: str, level: str = "info", **data) -> dict:
        ev = {"ts": now_iso(), "kind": kind, "level": level, "text": text}
        if data:
            ev["data"] = data
        line = json.dumps(ev, sort_keys=True) + "\n"
        with file_lock(self.cfg.events_file):
            self.cfg.events_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self.cfg.events_file, "a", encoding="utf-8") as f:
                f.write(line)
        if self.on_append:
            self.on_append(ev)
        return ev

    def read(self, since=None, limit: int = 200) -> dict:
        try:
            lines = self.cfg.events_file.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            lines = []
        out = []
        for i, ln in enumerate(lines, 1):
            try:
                ev = json.loads(ln)
            except json.JSONDecodeError:
                continue
            ev["seq"] = i
            out.append(ev)
        if since is None or since == "":
            sel = out[-50:]
        elif isinstance(since, int) or (isinstance(since, str) and since.isdigit()):
            n = int(since)
            sel = [e for e in out if e["seq"] > n]
        else:
            ref = _parse_ts(str(since))
            sel = [e for e in out if _parse_ts(e["ts"]) > ref]
        sel = sel[:limit]
        return {"events": sel, "next": (sel[-1]["seq"] if sel else (out[-1]["seq"] if out else 0)), "total": len(out)}


def _parse_ts(s: str) -> datetime:
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.astimezone()
    return d


def log(cfg: Config, msg: str) -> None:
    cfg.state.mkdir(parents=True, exist_ok=True)
    with open(cfg.log_file, "a", encoding="utf-8") as f:
        f.write(f"{now_iso()} {msg}\n")
