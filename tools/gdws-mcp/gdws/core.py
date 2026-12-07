"""The workspace tools. Each public method is one MCP tool and returns a JSON-able dict.

Refusals raise Refused (the server turns it into a tool error with the reason); the rules are in rules.py.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

from . import coord as coordmod
from . import discord, rules
from .review import ReviewRefused, Reviewer
from .config import Config, check_lane
from .procs import Procs, git, newest_mtime, python_exe, remove_tree, tree_size, walk_no_links
from .store import EventLog, Registry, log, now_iso, read_json, write_json


def _cargo_env(env: dict) -> dict:
    """The worktree's rust-toolchain.toml pins a nightly (cargo-features in rust/Cargo.toml since 41514489a), which
    only rustup's cargo honours: on a machine whose PATH reaches a system cargo first (the Linux laptop), put rustup's
    ~/.cargo/bin first for every cargo / gate run. A no-op on Windows and where ~/.cargo/bin/cargo is missing."""
    rb = Path.home() / ".cargo" / "bin"
    if os.name != "nt" and (rb / "cargo").exists():
        env = {**env, "PATH": f"{rb}{os.pathsep}{env.get('PATH', os.environ.get('PATH', ''))}"}
    return env

GB = 1024 ** 3
WIP_RE = re.compile(r"\(NOT merge-ready\)|NOT MERGE-READY|^[0-9a-f]+ (WIP|DO NOT MERGE)( |:|$)")
OWNER_EXE_RE = re.compile(r"melee[-A-Za-z0-9_]*\.exe", re.I)   # same pattern as owner-play.sh
ERROR_RE = re.compile(r"^error(\[[A-Z]\d+\])?:(?! could not compile| aborting due to)")  # not the summary lines
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
FAIL_LOG_MAX = 6000     # chars; fits the coordinator's 16 KB body with the event around it (MIRROR_MAX)
MIRROR_MAX = 12 * 1024  # bytes of JSON per mirrored event; the coordinator refuses bodies over 16 KB


class Refused(Exception):
    """A workspace rule said no. The message says which rule and what to do instead."""


def _ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-")[:40] or "run"


def _tail(path: Path, n: int = 30) -> str:
    try:
        data = path.read_bytes()[-20000:].decode("utf-8", "replace")
    except FileNotFoundError:
        return ""
    return "\n".join(data.splitlines()[-n:])


def _fail_log(path: Path, errors: int = 12, context: int = 6, n: int = 30, max_len: int = FAIL_LOG_MAX) -> str:
    """A failed build's log for its event: the first compiler errors, each with its ` --> file:line` and snippet,
    then the tail. Cargo prints the errors first and pages of warnings after, so the tail alone loses them."""
    try:
        data = path.read_bytes()[:8_000_000].decode("utf-8", "replace")
    except FileNotFoundError:
        return ""
    lines = ANSI_RE.sub("", data).splitlines()
    keep: list[int] = []
    found = 0
    for i, line in enumerate(lines):
        if not ERROR_RE.match(line):
            continue
        found += 1
        if found > errors:
            continue
        keep.append(i)
        for j in range(i + 1, min(i + 1 + context, len(lines))):
            if not lines[j].strip() or ERROR_RE.match(lines[j]) or lines[j].startswith("warning"):
                break
            keep.append(j)
    if not keep:
        return _tail(path, n)
    out, prev = [], -1
    for i in keep:
        if prev >= 0 and i != prev + 1:
            out.append("")      # a blank line between error blocks, as cargo prints them
        out.append(lines[i])
        prev = i
    if found > errors:
        out.append(f"... {found - errors} more error(s) not shown")
    head = "\n".join(out)
    if len(head) > max_len * 2 // 3:    # cut at a line end: a cut mid-line could split a tag from its #number
        head = head[: max_len * 2 // 3].rsplit("\n", 1)[0]
    # the tail gets what is left, newest lines first; lines already shown above are not repeated
    tail: list[str] = []
    room = max_len - len(head) - 5
    for i in range(len(lines) - 1, max(len(lines) - n, keep[-1]), -1):
        room -= len(lines[i]) + 1
        if room < 0:
            break
        tail.insert(0, lines[i])
    return head + ("\n...\n" + "\n".join(tail) if tail else "")


class Workspace:
    def __init__(self, cfg: Config, procs: Procs | None = None, disk_usage=shutil.disk_usage,
                 coord: "coordmod.CoordClient | None | bool" = True):
        self.cfg = cfg
        self.procs = procs or Procs(cfg.platform)
        self.reg = Registry(cfg)
        # coord=True: from the config (None when no coordinator_url); a client or None to inject one in tests
        self.coord = coordmod.from_config(cfg) if coord is True else (coord or None)
        self.ev = EventLog(cfg, on_append=self._mirror_event if self.coord else None)
        self.disk_usage = disk_usage

    # ------------------------------------------------------------ shared checks

    def owner_playing(self) -> str | None:
        """Why the machine belongs to the owner right now (owner-play-quiet-machine), or None.
        Only on machines where the owner plays (owner_play; on by default on Windows only)."""
        if not self.cfg.owner_play_enabled:
            return None
        st = read_json(self.cfg.owner_file, {})
        if st.get("active") and self.procs.image_running(st.get("exe", "")):
            return f"the owner is playing ({st.get('exe')}, since {st.get('started')})"
        for d in sorted(self.cfg.lock_dir.glob(".cargo-build.lock*")) + [self.cfg.lock_dir / ".light-run.lock"]:
            try:
                if (d / "owner").read_text(encoding="utf-8").strip() == "owner-play":
                    return f"the build lock {d.name} is held by owner-play"
            except (FileNotFoundError, NotADirectoryError):
                continue
        return None

    def _free_gb(self, path: Path) -> float:
        if self.cfg.windows:
            anchor = Path(path).anchor or str(path)
        else:   # the filesystem the path is on: its nearest existing ancestor
            p = Path(path)
            while not p.exists() and p.parent != p:
                p = p.parent
            anchor = str(p)
        return self.disk_usage(anchor).free / GB

    def trim_targets(self) -> dict:
        """agent-disk-hygiene: under disk_keep_gb free, delete the oldest idle lane targets (only those) until it is met."""
        freed, gone = 0, []
        for c in self.janitor_candidates():
            if not c["rule"].startswith("lane target") or c.get("protected"):
                continue
            p = Path(c["path"])
            if _protected_inside(p, self.cfg):
                continue
            size = tree_size(p)
            try:
                remove_tree(p)
            except OSError:
                continue
            freed += size
            gone.append(str(p))
        if gone:
            log(self.cfg, f"trim_targets freed {freed} bytes: {gone}")
            self.ev.append("janitor", f"trimmed {len(gone)} old lane target(s), {freed / GB:.1f} GB", freed=freed)
        return {"freed_bytes": freed, "deleted": gone}

    def _disk_guard(self) -> None:
        if self._free_gb(self.cfg.root) < self.cfg.disk_keep_gb:
            self.trim_targets()
        free = self._free_gb(self.cfg.root)
        if free < self.cfg.disk_stop_gb:
            raise Refused(f"only {free:.1f} GB free on the workspace drive (stop under {self.cfg.disk_stop_gb:.0f} GB, "
                          "agent-disk-hygiene): run janitor() and close finished lanes first")

    def _lane(self, name: str) -> dict:
        check_lane(name)
        lane = self.reg.get(name)
        if not lane or lane.get("status") != "open":
            raise Refused(f"lane {name!r} is not open: lane_open(name, branch) first")
        return lane

    def _buildlock(self, owner: str, cmd: list[str], light: bool = False) -> list[str]:
        """Wrap cmd in the machine's build lock: scratch/buildlock.sh on the desktop, gdws's own slot lock elsewhere."""
        if self.cfg.lock_mode == "native":
            script = Path(__file__).resolve().parent / "buildlock.py"
            return [self.cfg.python or python_exe(), str(script), "--dir", str(self.cfg.lock_dir),
                    "--slots", str(self.cfg.build_slots), "--light-slots", str(self.cfg.light_slots),
                    "run", *(["--light"] if light else []), owner, *cmd]
        if not self.cfg.buildlock.exists():
            raise Refused(f"buildlock.sh missing at {self.cfg.buildlock}")
        return [self.cfg.bash, str(self.cfg.buildlock).replace("\\", "/"), "run", *(["--light"] if light else []), owner, *cmd]

    def _add_process(self, lane: str, entry: dict) -> None:
        with self.reg.edit() as data:
            data["lanes"][lane].setdefault("processes", []).append(entry)

    def _set_report(self, lane: str, report: dict) -> None:
        with self.reg.edit() as data:
            if lane in data["lanes"]:
                data["lanes"][lane]["last_report"] = report

    def _background(self, lane: str, tool: str, args: dict) -> dict:
        """Run a tool as a detached `cli.py job` (survives this session); it posts an event when done."""
        job = f"{tool}-{_ts()}"
        logp = self.cfg.lane_dir(lane) / "jobs" / f"{job}.log"
        cli = Path(__file__).resolve().parent.parent / "cli.py"
        payload = json.dumps({**args, "wait": True})
        pid = self.procs.spawn([self.cfg.python or python_exe(), str(cli), "job", lane, job, tool, payload],
                               cwd=self.cfg.root, env={"GDWS_ROOT": str(self.cfg.root)}, log=logp)
        self._add_process(lane, {"pid": pid, "kind": tool, "job": job, "started": now_iso(), "log": str(logp),
                                 "done": False})
        self.ensure_watcher()
        return {"started": True, "job": job, "pid": pid, "log": str(logp),
                "note": "poll events() for its 'job finished' event"}

    def finish_job(self, lane: str, job: str, result: dict) -> None:
        ok = bool(result.get("ok"))
        with self.reg.edit() as data:
            for p in data["lanes"].get(lane, {}).get("processes", []):
                if p.get("job") == job:
                    p["done"] = True
                    p["ended"] = now_iso()
                    p["ok"] = ok
        tool = job.rsplit("-", 2)[0]
        text = f"lane {lane}: {tool} {'finished' if ok else 'FAILED'}"
        keep = ("ok", "error", "exe", "size", "pushed", "steps") + (() if ok else ("tail",))  # a failure's errors
        self.ev.append("lane finished", text, "ok" if ok else "error", lane=lane, job=job,
                       result={k: v for k, v in result.items() if k in keep})
        self.notify(text, "ok" if ok else "error")

    # ------------------------------------------------------------ 1. build

    def build(self, lane: str, kind: str = "agent", features: list[str] | None = None, wait: bool = True,
              profile: str | None = None) -> dict:
        """candidate-exe-own-target, owner-builds-real-net, pc-memory-limits, agent-disk-hygiene."""
        ln = self._lane(lane)
        args, profile, feats = rules.build_command(kind, features, jobs=self.cfg.jobs, profile=profile)
        why = self.owner_playing()
        if why:
            raise Refused(f"{why}; builds wait until the game exits (owner-play-quiet-machine)")
        self._disk_guard()
        if not wait:
            return self._background(lane, "build", {"lane": lane, "kind": kind, "features": features or [],
                                                    "profile": profile if kind == "agent" else None})
        wt = Path(ln["worktree"])
        # agent builds link with rust-lld (see Config.cargo_env); owner builds keep the default linker in a target of
        # their own, because a linker change makes cargo rebuild every build script and everything above it
        target = self.cfg.lane_target(lane) if kind == "agent" else self.cfg.lane_dir(lane) / "target-owner"
        target.mkdir(parents=True, exist_ok=True)
        fast = wt / "tools" / "rust-port" / "cargo_fast.sh"
        cargo = [self.cfg.bash, str(fast).replace("\\", "/"), *args] if fast.exists() else ["cargo", *args]
        env = _cargo_env({"CARGO_TARGET_DIR": str(target), "ALLOW_SHARED_TARGET": "1",
                          "CARGO_BUILD_JOBS": str(self.cfg.jobs), **self.cfg.cargo_env(agent=(kind == "agent"))})
        logp = self.cfg.lane_dir(lane) / "logs" / f"build-{_ts()}.log"
        t0 = time.time()
        rc = self.procs.run(self._buildlock(lane, cargo), cwd=wt / "rust" if (wt / "rust").is_dir() else wt,
                            env=env, log=logp)
        exe = target / profile / self.cfg.exe_name()
        res = {"ok": False, "lane": lane, "kind": kind, "profile": profile, "features": feats, "rc": rc,
               "log": str(logp), "seconds": round(time.time() - t0)}
        if rc != 0 or not exe.exists():
            res["error"] = "build failed" if rc else "build produced no exe"
            res["tail"] = _fail_log(logp)
            self._set_report(lane, {"tool": "build", "at": now_iso(), "ok": False, "error": res["error"]})
            return res
        data = exe.read_bytes()
        if kind == "owner" and rules.exe_lacks_real_net(data):
            res["error"] = ("exe contains 'wss: needs a build with': real-net is not in it; "
                            "do not hand it to the owner (owner-builds-real-net)")
            self._set_report(lane, {"tool": "build", "at": now_iso(), "ok": False, "error": res["error"]})
            return res
        head = git(wt, "rev-parse", "--short=9", "HEAD").stdout.strip()
        res.update(ok=True, exe=str(exe), size=len(data), head=head,
                   head_in_exe=bool(head) and head.encode() in data)
        # one fixed exe path per lane (firewall-prompt-loopback): copy over it, never a new path per run
        binp = self.cfg.lane_bin(lane)
        binp.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(exe, binp)
            res["bin"] = str(binp)
            res["snapmask"] = self._lane_snapmask(exe, binp)
        except PermissionError:
            res["bin_error"] = "lane bin exe is in use (a run is going); not replaced"
        if kind == "owner":
            res["real_net_checked"] = True
        self._set_report(lane, {"tool": "build", "at": now_iso(), "ok": True, "kind": kind, "size": len(data),
                                "head": head})
        return res

    def _lane_snapmask(self, exe: Path, binp: Path) -> str:
        """Windows: the copied exe has no .pdb beside it, and without the host page mask (snapmask.rs) a
        rollback run keeps GX decode in the tick (and MELEE_SNAP_CHECK compares every statics page). Write the
        .snapmask sidecar beside the lane bin the way tools/rust-port/launcher/package.sh does: the PDB next to
        the exe for one `--write-snapmask`, then removed."""
        pdb = exe.with_suffix(".pdb")
        if not self.cfg.windows or not pdb.exists():
            return "n/a"
        tmp_pdb = binp.with_suffix(".pdb")
        try:
            shutil.copy2(pdb, tmp_pdb)
            r = subprocess.run([str(binp), "--write-snapmask"], cwd=str(binp.parent), capture_output=True,
                               timeout=300)
            ok = r.returncode == 0 and binp.with_suffix(".snapmask").exists()
            return "written" if ok else f"failed (rc {r.returncode})"
        except (OSError, subprocess.SubprocessError) as e:
            return f"failed ({type(e).__name__})"
        finally:
            try:
                tmp_pdb.unlink()
            except OSError:
                pass

    # ------------------------------------------------------------ 2. run_game

    def run_game(self, lane: str, scenario: str, args: list[str] | None = None, net: str = "none",
                 env: dict | None = None, timeout_s: int = 900, wait: bool = True) -> dict:
        """no-os-input-in-tests, name-test-windows, test-volume-3pct, agent-runs-ignore-adapter,
        firewall-prompt-loopback, owner-play-quiet-machine, pc-memory-limits."""
        self._lane(lane)
        args = [str(a) for a in (args or [])]
        why = self.owner_playing()
        if why:
            raise Refused(f"{why}; agent game runs wait until the game exits (owner-play-quiet-machine)")
        genv = rules.game_env(lane, scenario, env)
        rules.check_net(net, args, env or {})
        n = self.procs.count_games()
        if n >= self.cfg.max_games:
            raise Refused(f"{n} melee processes already running (cap {self.cfg.max_games}); wait for one to end")
        exe = self.cfg.lane_bin(lane)
        if not exe.exists():
            raise Refused(f"no exe at the lane's fixed path {exe}: build(lane) first")
        rund = self.cfg.lane_dir(lane) / "runs" / f"{_ts()}-{_slug(scenario)}"
        rund.mkdir(parents=True, exist_ok=True)
        logp = rund / "stdout.log"
        cmd = [str(exe), *args]
        if not wait:
            pid = self.procs.spawn(cmd, cwd=rund, env=genv, log=logp)
            self._add_process(lane, {"pid": pid, "kind": "run_game", "scenario": scenario, "started": now_iso(),
                                     "log": str(logp), "done": False})
            self.ensure_watcher()
            return {"started": True, "pid": pid, "run_dir": str(rund), "title": genv["MELEE_WINDOW_TITLE"]}
        t0 = time.time()
        rc = self.procs.run(cmd, cwd=rund, env=genv, log=logp, timeout=timeout_s)
        res = {"ok": rc == 0, "rc": rc, "run_dir": str(rund), "seconds": round(time.time() - t0),
               "title": genv["MELEE_WINDOW_TITLE"], "tail": _tail(logp)}
        self._set_report(lane, {"tool": "run_game", "at": now_iso(), "scenario": scenario, "ok": rc == 0, "rc": rc})
        return res

    # ------------------------------------------------------------ 3. owner_play

    def owner_play(self, action: str = "status", launcher: str | None = None) -> dict:
        """owner-play-quiet-machine: wraps scratch/owner-play.sh, records start/exit, posts an event on exit."""
        if action == "status":
            self.check_owner_exit()
            st = read_json(self.cfg.owner_file, {})
            return {"state": st, "running": bool(st.get("active")) and self.procs.image_running(st.get("exe", "")),
                    "owner_playing": self.owner_playing(), "locks": self._lock_holders()}
        if action != "start":
            raise ValueError("action must be 'start' or 'status'")
        if not self.cfg.owner_play_enabled:
            raise Refused(f"owner play is off on this machine ({self.cfg.machine}, {self.cfg.platform}): the owner "
                          "plays on the desktop. A machine opts in with owner_play = true in its gdws config")
        if not launcher:
            raise ValueError("launcher is required for start")
        lp = Path(launcher)
        if not lp.is_file():
            lp = self.cfg.root / "scratch" / "envoy-demo" / launcher
        if not lp.is_file():
            raise Refused(f"launcher not found: {launcher}")
        names = OWNER_EXE_RE.findall(lp.read_text(encoding="utf-8", errors="replace"))
        if not names:
            raise Refused("no melee exe named in the launcher")
        exe = names[-1]
        busy = self._lock_holders()
        logp = self.cfg.state / "owner-play.log"
        rc = self.procs.run([self.cfg.bash, str(self.cfg.owner_play_sh).replace("\\", "/"), str(lp).replace("\\", "/")],
                            cwd=self.cfg.root, env={}, log=logp, timeout=90)
        if rc != 0:
            return {"ok": False, "rc": rc, "tail": _tail(logp)}
        st = {"active": True, "launcher": lp.name, "exe": exe, "started": now_iso(), "exited": None}
        write_json(self.cfg.owner_file, st)
        self.ev.append("owner game started", f"owner game started ({lp.name})", exe=exe)
        self.ensure_watcher()
        return {"ok": True, "state": st, "heavy_work_running_before": busy}

    def check_owner_exit(self) -> dict | None:
        if not self.cfg.owner_play_enabled:
            return None
        st = read_json(self.cfg.owner_file, {})
        if not st.get("active") or self.procs.image_running(st.get("exe", "")):
            return None
        st.update(active=False, exited=now_iso())
        write_json(self.cfg.owner_file, st)
        ev = self.ev.append("game exited", f"owner game exited ({st.get('launcher')})", exe=st.get("exe"),
                            started=st.get("started"))
        self.notify("the owner's game exited; agents may resume heavy work", "info")
        return ev

    def _lock_holders(self) -> list[str]:
        out = []
        for d in sorted(self.cfg.lock_dir.glob(".cargo-build.lock*")) + [self.cfg.lock_dir / ".light-run.lock"]:
            try:
                out.append(f"{d.name}: {(d / 'owner').read_text(encoding='utf-8').strip()}")
            except (FileNotFoundError, NotADirectoryError):
                pass
        return out

    # ------------------------------------------------------------ 4. lanes

    def lanes(self) -> dict:
        data = self.reg.load()
        for ln in data["lanes"].values():
            for p in ln.get("processes", []):
                p["alive"] = (not p.get("done")) and self.procs.pid_alive(p.get("pid"))
        return data

    def lane_open(self, name: str, branch: str | None = None, base: str | None = None) -> dict:
        check_lane(name)
        base = base or self.cfg.default_base
        cur = self.reg.get(name)
        if cur and cur.get("status") == "open":
            return {"lane": cur, "note": "already open"}
        self._disk_guard()
        wt = self.cfg.lane_worktree(name)
        repo = self.cfg.game_repo
        if wt.exists():
            have = git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
            if branch and have != branch:
                raise Refused(f"{wt} exists on branch {have!r}, not {branch!r}")
            branch, adopted = have, True
        else:
            if not branch:
                raise ValueError("branch is required for a new lane")
            git(repo, "fetch", "-q", base.split("/", 1)[0], timeout=600)
            exists = git(repo, "rev-parse", "-q", "--verify", f"refs/heads/{branch}").returncode == 0
            r = (git(repo, "worktree", "add", str(wt), branch) if exists
                 else git(repo, "worktree", "add", "-b", branch, str(wt), base))
            if r.returncode != 0:
                raise Refused(f"git worktree add failed: {r.stderr.strip()}")
            adopted = False
        lane = {"name": name, "worktree": str(wt), "branch": branch, "target": str(self.cfg.lane_target(name)),
                "bin": str(self.cfg.lane_bin(name)), "status": "open", "opened": now_iso(), "adopted": adopted,
                "processes": [], "last_report": None}
        with self.reg.edit() as data:
            data["lanes"][name] = lane
        self.ev.append("lane opened", f"lane {name} opened on {branch}", lane=name)
        out = {"lane": lane}
        if self.coord:
            out["coordinator"] = self._mirror_lane(name, branch, "open")
        return out

    def lane_close(self, name: str) -> dict:
        """agent-disk-hygiene: delete the lane's build output; remove the worktree only if clean and pushed."""
        check_lane(name)
        lane = self.reg.get(name)
        if not lane:
            raise Refused(f"lane {name!r} is not registered")
        live = [p for p in lane.get("processes", []) if not p.get("done") and self.procs.pid_alive(p.get("pid"))]
        if live:
            raise Refused(f"lane {name} has live processes {[p['pid'] for p in live]}; wait for them")
        wt = Path(lane["worktree"])
        dirs = [self.cfg.lane_dir(name), wt / "build", wt / "rust" / "target"]
        freed, removed = 0, []
        if self._free_gb(self.cfg.root) >= self.cfg.disk_keep_gb:
            # agent-disk-hygiene: the private target stays (a re-link, not a rebuild, next time); the janitor trims
            # the oldest targets once the drive is under disk_keep_gb. Everything else of the lane still goes.
            tgt = self.cfg.lane_target(name)
            ld = self.cfg.lane_dir(name)
            dirs = ([c for c in ld.iterdir() if c != tgt] if ld.is_dir() else []) + dirs[1:]
            removed.append({"path": str(tgt), "kept": f"drive has >= {self.cfg.disk_keep_gb:.0f} GB free"})
        for d in dirs:
            if d.exists():
                hit = _protected_inside(d, self.cfg)
                if hit:
                    removed.append({"path": str(d), "skipped": hit})
                    continue
                size = tree_size(d)
                remove_tree(d)
                freed += size
                removed.append({"path": str(d), "bytes": size})
        worktree = {"path": str(wt), "removed": False}
        if wt.exists():
            dirty = git(wt, "status", "--porcelain").stdout.strip()
            unpushed = git(wt, "rev-list", "--count", "HEAD", "--not", "--remotes").stdout.strip()
            if dirty:
                worktree["kept"] = "uncommitted changes"
            elif unpushed not in ("0", ""):
                worktree["kept"] = f"{unpushed} commit(s) not on any remote"
            elif unpushed == "":
                worktree["kept"] = "could not read push state"
            else:
                size = tree_size(wt)
                r = git(self.cfg.game_repo, "worktree", "remove", str(wt))
                if r.returncode == 0:
                    worktree.update(removed=True, bytes=size)
                    freed += size
                else:
                    worktree["kept"] = f"git worktree remove failed: {r.stderr.strip()}"
        with self.reg.edit() as data:
            ln = data["lanes"][name]
            ln.update(status="closed", closed=now_iso(), freed_bytes=freed)
        self.ev.append("lane closed", f"lane {name} closed, {freed / GB:.1f} GB freed", lane=name)
        out = {"lane": name, "freed_bytes": freed, "freed_gb": round(freed / GB, 2), "deleted": removed,
               "worktree": worktree}
        if self.coord:
            out["coordinator"] = self._mirror_lane(name, lane.get("branch") or "", "closed")
        return out

    # ------------------------------------------------------------ 5. disk + janitor

    def disk(self) -> dict:
        out, low = {}, []
        for d in self.cfg.drives:
            try:
                if self.cfg.windows:
                    u = self.disk_usage(d if d.endswith(("\\", "/")) else d + "\\")
                else:   # mount points (/home, /)
                    u = self.disk_usage(d)
            except (FileNotFoundError, OSError):
                continue
            out[d] = {"free_gb": round(u.free / GB, 1), "total_gb": round(u.total / GB, 1)}
            if u.free / GB < self.cfg.disk_warn_gb:
                low.append(d)
        return {"drives": out, "low": low, "warn_under_gb": self.cfg.disk_warn_gb, "stop_under_gb": self.cfg.disk_stop_gb}

    def janitor_candidates(self, older_than_days: int | None = None) -> list[dict]:
        days = self.cfg.janitor_days if older_than_days is None else older_than_days
        now = time.time()
        cands: list[dict] = []
        lanes = self.reg.load()["lanes"]
        open_lanes = {n for n, l in lanes.items() if l.get("status") == "open"}
        wt_names = {p.name for p in self.cfg.worktrees.iterdir()} if self.cfg.worktrees.is_dir() else set()
        lock_owners = {h.split(": ", 1)[1] for h in self._lock_holders() if ": " in h}
        live = open_lanes | wt_names | lock_owners

        def add(p: Path, rule: str):
            if not p.exists() or any(c["path"] == str(p) for c in cands):
                return
            why = rules.protected_reason(p, self.cfg)
            cands.append({"path": str(p), "rule": rule, **({"protected": why} if why else {})})

        low = self._free_gb(self.cfg.root) < self.cfg.disk_keep_gb
        # rule 1: closed lanes' build output (their private target only while the drive is under disk_keep_gb)
        for n, l in lanes.items():
            if l.get("status") == "closed" and n not in open_lanes:
                if low:
                    add(self.cfg.agents_dir / n, "closed lane")
                else:
                    ld = self.cfg.agents_dir / n
                    for c in (ld.iterdir() if ld.is_dir() else []):
                        if c != self.cfg.lane_target(n):
                            add(c, "closed lane (target kept: plenty of disk)")
                if l.get("worktree"):
                    add(Path(l["worktree"]) / "build", "closed lane")
        # rule 2: _build/agents/* older than N days with no live lane
        if self.cfg.agents_dir.is_dir():
            for p in self.cfg.agents_dir.iterdir():
                if p.is_dir() and p.name not in live and now - newest_mtime(p) > days * 86400:
                    add(p, f"_build/agents older than {days} days, no live lane")
        # rule 2b: under disk_keep_gb free, the oldest lane targets go first (sccache is on C:, so a lane only re-links)
        if low:
            busy = lock_owners | {n for n, l in lanes.items()
                                  if any(not p.get("done") and self.procs.pid_alive(p.get("pid")) for p in l.get("processes", []))}
            ranked = []
            if self.cfg.agents_dir.is_dir():
                for d in self.cfg.agents_dir.iterdir():
                    t = d / "target"
                    if d.is_dir() and t.is_dir() and d.name not in busy and not any(c["path"] == str(d) for c in cands):
                        m = newest_mtime(t, depth=1)
                        if now - m > 1800:          # touched in the last 30 min: a build is probably running
                            ranked.append((m, t))
            need = (self.cfg.disk_keep_gb - self._free_gb(self.cfg.root)) * GB
            for m, t in sorted(ranked):
                if need <= 0:
                    break
                add(t, "lane target, oldest first (drive under disk_keep_gb free)")
                add(t.parent / "target-owner", "lane target, oldest first (drive under disk_keep_gb free)")
                need -= tree_size(t)
        # rule 3: Claude temp session dirs older than a day, except live sessions and dirs holding a git worktree
        tc = self.cfg.temp_claude
        if tc.is_dir():
            keep = set(self.cfg.live_sessions)
            for proj in tc.iterdir():
                if not proj.is_dir():
                    continue
                for sess in proj.iterdir():
                    if not sess.is_dir() or sess.name in keep:
                        continue
                    if now - newest_mtime(sess, depth=3) <= 86400:
                        continue
                    if _holds_git_worktree(sess):
                        continue
                    add(sess, "Claude temp session older than a day")
        return cands

    def janitor(self, dry_run: bool = True, older_than_days: int | None = None) -> dict:
        cands = self.janitor_candidates(older_than_days)
        results, freed = [], 0
        for c in cands:
            p = Path(c["path"])
            if c.get("protected"):
                results.append({**c, "action": "kept"})
                continue
            inside = _protected_inside(p, self.cfg)
            if inside:
                results.append({**c, "action": "kept", "protected": inside})
                continue
            size = tree_size(p)
            if dry_run:
                results.append({**c, "action": "would delete", "bytes": size})
                continue
            try:
                remove_tree(p)
                results.append({**c, "action": "deleted", "bytes": size})
                freed += size
            except OSError as e:
                results.append({**c, "action": "error", "error": str(e)})
        if not dry_run:
            log(self.cfg, f"janitor freed {freed} bytes: {[r['path'] for r in results if r['action'] == 'deleted']}")
            if freed:
                self.ev.append("janitor", f"janitor freed {freed / GB:.1f} GB", freed=freed)
        would = sum(r.get("bytes", 0) for r in results if r["action"] == "would delete")
        return {"dry_run": dry_run, "candidates": results, "freed_bytes": freed,
                "would_free_gb": round(would / GB, 2), "freed_gb": round(freed / GB, 2)}

    # ------------------------------------------------------------ 6. merge

    def merge(self, lane: str, dry_run: bool = False, wait: bool = True) -> dict:
        """owner-builds-real-net, merge-to-rust-port-often: checks, then a fast-forward push to pub rust-port."""
        ln = self._lane(lane)
        # coach-live-private: coach lanes live on the private gd-melee-coach repo; pub (GurekamDhillon/melee) is
        # PUBLIC. Refuse any merge of them, dry runs included, so the tool can never push coach code to pub.
        branch = str(ln.get("branch") or "")
        if lane.startswith("coach") or branch.startswith("coach/"):
            raise Refused("coach lanes never merge to pub rust-port (coach-live-private); push the lane's branch "
                          "to the private 'coach' remote instead")
        why = self.owner_playing()
        if why:
            raise Refused(f"{why}; merges wait until the game exits")
        self._disk_guard()
        if not wait:
            return self._background(lane, "merge", {"lane": lane, "dry_run": dry_run})
        if dry_run or not self.coord:
            return self._merge(lane, ln, dry_run)
        # several machines merge into one rust-port: take the coordinator's merge lock first. Fail closed.
        try:
            got = self.coord.call("POST", "/v1/merge-lock/acquire", {"lane": lane, "ttl_s": 3600})
        except coordmod.CoordError as e:
            raise Refused(f"no merge without the coordinator's merge lock ({e}); a coordinator is configured, so "
                          "merges fail closed. Try again when it is reachable") from None
        if not got.get("ok"):
            h = got.get("holder") or {}
            raise Refused(f"the merge lock is held by {h.get('machine')} for lane {h.get('lane')} until "
                          f"{h.get('expires')}; wait for its 'lane merged' event")
        try:
            return self._merge(lane, ln, dry_run)
        finally:
            try:
                self.coord.call("POST", "/v1/merge-lock/release", {"lane": lane})
            except coordmod.CoordError as e:
                log(self.cfg, f"merge lock release failed ({e}); it expires by its TTL")

    def _merge(self, lane: str, ln: dict, dry_run: bool) -> dict:
        remote = self.cfg.merge_remote
        upstream = f"{remote}/rust-port"
        wt = Path(ln["worktree"])
        logp = self.cfg.lane_dir(lane) / "logs" / f"merge-{_ts()}.log"
        steps: list[dict] = []
        res = {"ok": False, "lane": lane, "pushed": False, "steps": steps, "log": str(logp)}

        def fail(step: str, msg: str):
            steps.append({"step": step, "ok": False, "detail": msg})
            res["error"] = f"{step}: {msg}"
            self._set_report(lane, {"tool": "merge", "at": now_iso(), "ok": False, "error": res["error"]})
            self.ev.append("lane finished", f"lane {lane}: merge stopped at {step}", "error", lane=lane,
                           **({"tail": res["tail"]} if res.get("tail") else {}))
            return res

        r = git(wt, "fetch", "-q", remote, "rust-port", timeout=600)
        if r.returncode != 0:
            return fail("fetch", r.stderr.strip())
        if git(wt, "merge-base", "--is-ancestor", upstream, "HEAD").returncode != 0:
            return fail("fast-forward", f"{upstream} is not in this branch: `git merge {upstream}` in the lane "
                                        "(a merge, never a rebase), re-run the checks, then merge(lane) again")
        steps.append({"step": "fast-forward", "ok": True})
        env = _cargo_env({"CARGO_TARGET_DIR": str(self.cfg.lane_target(lane)), "ALLOW_SHARED_TARGET": "1",
                          "CARGO_BUILD_JOBS": str(self.cfg.jobs), **self.cfg.cargo_env(agent=True)})
        rust = wt / "rust" if (wt / "rust").is_dir() else wt
        rc = self.procs.run(self._buildlock(lane, ["cargo", "check", "-p", "melee", "--features", "real-net",
                                                   "-j", str(self.cfg.jobs)], light=True), cwd=rust, env=env, log=logp)
        if rc != 0:
            res["tail"] = _fail_log(logp)
            return fail("cargo check real-net", f"rc={rc}")
        steps.append({"step": "cargo check real-net", "ok": True})
        gate = wt / "tools" / "rust-port" / "gate.sh"
        rc = self.procs.run(self._buildlock(lane, [self.cfg.bash, str(gate).replace("\\", "/")]), cwd=wt,
                            env={**env, "RELEASE": "1"}, log=logp)
        if rc != 0:
            res["tail"] = _fail_log(logp)
            return fail("gate", f"RELEASE=1 gate.sh rc={rc}")
        steps.append({"step": "gate", "ok": True})
        wip = [l for l in git(wt, "log", "--format=%h %s", f"{upstream}..HEAD").stdout.splitlines() if WIP_RE.search(l)]
        if wip:
            return fail("wip", "commits marked not merge-ready: " + "; ".join(wip[:5]))
        steps.append({"step": "wip", "ok": True})
        hexlines = [l for l in git(wt, "diff", f"{upstream}...HEAD").stdout.splitlines()
                    if l.startswith("+") and not l.startswith("+++") and "0x" in l]
        steps.append({"step": "hex diff review", "ok": True, "detail": f"{len(hexlines)} added line(s) with 0x",
                      "lines": hexlines[:20]})
        ahead = git(wt, "rev-list", "--count", f"{upstream}..HEAD").stdout.strip()
        res["ahead"] = int(ahead or 0)
        if dry_run:
            res.update(ok=True, note="dry run: checks passed, nothing pushed")
            self._set_report(lane, {"tool": "merge", "at": now_iso(), "ok": True, "dry_run": True})
            return res
        push = merge_push_command(remote)
        r = git(wt, *push, timeout=600)
        if r.returncode != 0:
            return fail("push", (r.stderr.strip() or r.stdout.strip())[-500:])
        steps.append({"step": "push", "ok": True})
        res.update(ok=True, pushed=True)
        self._set_report(lane, {"tool": "merge", "at": now_iso(), "ok": True, "pushed": True, "ahead": res["ahead"]})
        self.ev.append("lane merged", f"lane {lane} merged into rust-port ({res['ahead']} commits)", "ok", lane=lane)
        self.notify(f"lane {lane} merged into rust-port ({res['ahead']} commits)", "ok")
        return res

    # ------------------------------------------------------------ 7. events + notify

    def events(self, since=None, limit: int = 200) -> dict:
        return self.ev.read(since, limit)

    def ask(self, question: str, options: list[str] | None = None) -> dict:
        """A question in the owner's Discord channel answered by reaction; the listener turns the answer into an
        owner_answer event (kind owner_answer, data: question id, emoji, option)."""
        r = discord.ask(self.cfg, question, options)
        if r.get("sent"):
            qf = self.cfg.state / "questions.json"
            try:
                qs = json.loads(qf.read_text(encoding="utf-8"))
            except (FileNotFoundError, ValueError):
                qs = {}
            qs[r["id"]] = {"question": rules.sanitize(question), "emojis": r["emojis"], "options": r["options"]}
            qf.parent.mkdir(parents=True, exist_ok=True)
            qf.write_text(json.dumps(qs, ensure_ascii=False, indent=1), encoding="utf-8")
            self.ev.append("owner_question", rules.sanitize(question), level="action", question_id=r["id"], options=r["options"])
        return r

    def notify(self, text: str, level: str = "info") -> dict:
        if self.coord:      # the coordinator holds the Discord settings; this machine needs no Discord secret
            body = {"text": rules.sanitize(text), "level": level if level in discord.LEVELS else "info"}
            r = self.coord.mirror("POST", "/v1/notify", body)
            r["via"] = "coordinator"
            r["text"] = body["text"]
            if not r.get("sent"):
                log(self.cfg, f"notify via coordinator not sent ({r.get('reason') or r.get('rejected')}): {body['text']}")
            return r
        r = discord.post(self.cfg, text, level)
        if not r["sent"]:
            log(self.cfg, f"notify not sent ({r.get('reason')}): {r['text']}")
        return r

    # ------------------------------------------------------------ 8. coordinator (shared queue, machines)

    def _need_coord(self):
        if not self.coord:
            raise Refused("no coordinator configured on this machine (coordinator_url + key in the gdws config); "
                          "the shared queue needs one")
        return self.coord

    def _mirror_event(self, ev: dict) -> None:
        """EventLog hook: every local event also goes to the coordinator (or its outbox). Text only, scrubbed;
        the local `data` (paths, exe names, upstream lines) stays local except the lane name and a failure's
        error digest (`tail`, scrubbed like the rest)."""
        body = {"kind": ev["kind"], "level": ev.get("level", "info"), "text": rules.sanitize(ev.get("text", ""), 300),
                "ts": ev.get("ts")}
        data = ev.get("data") or {}
        lane = data.get("lane")
        if isinstance(lane, str):
            body["data"] = {"lane": lane}
        tail = data.get("tail") or (data.get("result") or {}).get("tail")
        if isinstance(tail, str) and tail:
            body.setdefault("data", {})["tail"] = tail
            # a 413 would drop the whole event: cut the digest from the end (the errors come first) until it fits,
            # at line ends so no tag loses its #number before the scrub
            while len(json.dumps(rules.scrub(body))) > MIRROR_MAX and body["data"]["tail"]:
                t = body["data"]["tail"]
                body["data"]["tail"] = t[: len(t) // 2].rsplit("\n", 1)[0] if "\n" in t[: len(t) // 2] else ""
        try:
            self.coord.mirror("POST", "/v1/events", body)
        except Exception as e:  # noqa: BLE001 - a mirror never breaks local work
            log(self.cfg, f"event mirror failed: {type(e).__name__}")

    def _mirror_lane(self, name: str, branch: str, status: str) -> dict:
        return self.coord.mirror("POST", "/v1/lanes", {"name": name, "branch": branch, "status": status})

    def heartbeat(self) -> dict:
        """Tell the coordinator this machine is alive: load, free disk, running jobs, capacity."""
        c = self._need_coord()
        load1 = _load1()
        running = sum(1 for ln in self.reg.load()["lanes"].values() for p in ln.get("processes", [])
                      if not p.get("done") and self.procs.pid_alive(p.get("pid")))
        body = {"load": load1, "free_gb": round(self._free_gb(self.cfg.agents_dir), 1), "running_jobs": running,
                "capacity": {"heavy": self.cfg.build_slots if self.cfg.lock_mode == "native" else 1,
                             "light": self.cfg.light_slots},
                "caps": self.cfg.capabilities, "platform": self.cfg.platform,
                "owner_playing": bool(self.owner_playing())}
        try:
            c.flush()
            return c.call("POST", "/v1/heartbeat", body)
        except coordmod.CoordError as e:
            return {"ok": False, "error": str(e), "pending": c.pending()}

    def queue_add(self, kind: str, spec: dict | None = None, needs: list[str] | None = None,
                  weight: str = "heavy", note: str = "") -> dict:
        """Put a job on the shared queue. needs: capabilities a machine must have (windows, linux, iso, ...)."""
        c = self._need_coord()
        try:
            return c.call("POST", "/v1/jobs", {"kind": kind, "spec": spec or {}, "needs": needs or [],
                                              "weight": weight, "note": note})
        except coordmod.CoordError as e:
            raise Refused(f"queue_add failed: {e}") from None

    def queue_claim(self, weight: str | None = None) -> dict:
        """Claim the oldest queued job this machine can run (by capability and free capacity). Atomic: two machines
        never get the same job."""
        c = self._need_coord()
        if self.owner_playing():
            return {"job": None, "reason": "the owner is playing on this machine"}
        self.heartbeat()
        try:
            return c.call("POST", "/v1/jobs/claim", {"weight": weight} if weight else {})
        except coordmod.CoordError as e:
            raise Refused(f"queue_claim failed: {e}") from None

    def queue_update(self, job_id: int, state: str, note: str = "", result: dict | None = None) -> dict:
        """Report on a claimed job: state progress|finish|fail."""
        c = self._need_coord()
        if state not in ("progress", "finish", "fail"):
            raise ValueError("state must be progress, finish or fail")
        try:
            return c.call("POST", f"/v1/jobs/{int(job_id)}/{state}", {"note": note, "result": result or {}})
        except coordmod.CoordError as e:
            raise Refused(f"queue_update failed: {e}") from None

    def queue_status(self, state: str | None = None, limit: int = 50) -> dict:
        c = self._need_coord()
        try:
            out = c.call("GET", "/v1/jobs", query={"state": state, "limit": limit})
        except coordmod.CoordError as e:
            raise Refused(f"queue_status failed: {e}") from None
        out["outbox_pending"] = c.pending()
        return out

    def machines(self) -> dict:
        c = self._need_coord()
        try:
            out = c.call("GET", "/v1/machines")
        except coordmod.CoordError as e:
            return {"ok": False, "error": str(e), "outbox_pending": c.pending()}
        out["self"] = self.cfg.machine
        return out

    # ------------------------------------------------------------ 9. agy review (docs/review.md)

    @property
    def reviewer(self) -> Reviewer:
        if getattr(self, "_reviewer", None) is None:
            self._reviewer = Reviewer(self)
        return self._reviewer

    def _rv(self, fn, *a):
        try:
            return fn(*a)
        except ReviewRefused as e:
            raise Refused(str(e)) from None

    def review(self, target: str, kind: str, focus: str = "") -> dict:
        """Ask agy for a review (kind code|risky|plan) or a plan (write-plan; `focus` is the brief). Returns the id."""
        return self._rv(self.reviewer.request, target, kind, focus)

    def review_status(self, id: str) -> dict:
        return self._rv(self.reviewer.status, id)

    def review_result(self, id: str) -> dict:
        return self._rv(self.reviewer.result, id)

    def review_work(self) -> dict:
        """Claim review requests this machine may run and start their runners (the watcher calls it every pass)."""
        return self._rv(self.reviewer.work)

    def review_run(self, id: str) -> dict:
        """Internal: drive one request to the end (a detached `cli.py review_run`)."""
        return self._rv(self.reviewer.run, id)

    # ------------------------------------------------------------ watcher

    def ensure_watcher(self) -> dict:
        try:
            pid = int(self.cfg.watcher_pid.read_text().strip())
        except (FileNotFoundError, ValueError):
            pid = 0
        if self.procs.pid_alive(pid):
            return {"watcher": pid, "started": False}
        w = Path(__file__).resolve().parent.parent / "watcher.py"
        pid = self.procs.spawn([self.cfg.python or python_exe(), str(w), "--until-idle"], cwd=self.cfg.root,
                               env={"GDWS_ROOT": str(self.cfg.root)}, log=self.cfg.state / "watcher.log")
        return {"watcher": pid, "started": True}

    def watch_once(self) -> list[dict]:
        """One watcher pass: owner game exit, disk under the warn line, upstream news, lane processes ending."""
        out = []
        ev = self.check_owner_exit()
        if ev:
            out.append(ev)
        ws = read_json(self.cfg.watch_state, {})
        low = set(self.disk()["low"])
        for d in sorted(low - set(ws.get("low", []))):
            free = self.disk()["drives"][d]["free_gb"]
            out.append(self.ev.append("disk low", f"{d} under {self.cfg.disk_warn_gb:.0f} GB free ({free} GB)", "warn",
                                      drive=d))
            self.notify(f"disk {d} under {self.cfg.disk_warn_gb:.0f} GB free ({free} GB)", "warn")
        ws["low"] = sorted(low)
        try:
            lines = [l for l in self.cfg.upstream_news.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
        except FileNotFoundError:
            lines = []
        seen = ws.get("upstream_lines", 0)
        if len(lines) < seen:          # the file was read and cleared by a session
            seen = 0
        if len(lines) > seen:
            new = lines[seen:]
            out.append(self.ev.append("upstream news", f"{len(new)} new upstream item(s) in NEW-GAMEPLAY.txt", "info",
                                      lines=new[-10:]))
            self.notify(f"upstream check: {len(new)} new item(s) for the Rust port", "info")
        ws["upstream_lines"] = len(lines)
        write_json(self.cfg.watch_state, ws)
        with self.reg.edit() as data:
            for name, ln in data["lanes"].items():
                for p in ln.get("processes", []):
                    if p.get("done") or self.procs.pid_alive(p.get("pid")):
                        continue
                    p.update(done=True, ended=now_iso())
                    if p.get("kind") == "run_game":
                        txt = f"lane {name}: game run '{p.get('scenario')}' ended"
                        out.append(self.ev.append("lane finished", txt, "info", lane=name, pid=p.get("pid")))
                    else:     # a job that died before cli.py reported it
                        txt = f"lane {name}: {p.get('kind')} job ended without a report"
                        out.append(self.ev.append("lane finished", txt, "error", lane=name, pid=p.get("pid")))
                        self.notify(txt, "error")
        if "review" in self.cfg.capabilities or not self.coord:     # agy requests: claim and start runners
            try:
                started = self.review_work().get("started") or []
                for rid in started:
                    out.append({"text": f"review {rid} started"})
            except Exception as e:  # noqa: BLE001 - the watcher keeps watching
                log(self.cfg, f"review_work failed: {type(e).__name__}")
        if self.coord:      # keep this machine alive in the coordinator and send what the outbox holds
            try:
                self.heartbeat()
            except Exception as e:  # noqa: BLE001 - the watcher keeps watching
                log(self.cfg, f"heartbeat failed: {type(e).__name__}")
        return out

    def busy(self) -> bool:
        if read_json(self.cfg.owner_file, {}).get("active"):
            return True
        for ln in self.reg.load()["lanes"].values():
            for p in ln.get("processes", []):
                if not p.get("done"):
                    return True
        return False


def _load1() -> float:
    """1-minute load average (Linux), or busy CPUs as a stand-in on Windows."""
    if hasattr(os, "getloadavg"):
        try:
            return round(os.getloadavg()[0], 2)
        except OSError:
            pass
    try:
        import psutil
        return round(psutil.cpu_percent(interval=None) / 100 * (psutil.cpu_count() or 1), 2)
    except Exception:  # noqa: BLE001
        return 0.0


def merge_push_command(remote: str = "pub") -> list[str]:
    """The only push merge() makes: fast-forward to <remote> rust-port. Never a force push, never a '+' refspec."""
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,40}$", remote):
        raise ValueError(f"bad remote name {remote!r}")
    cmd = ["push", remote, "HEAD:refs/heads/rust-port"]
    assert not any(a.startswith("+") or a.startswith("--force") or a == "-f" for a in cmd)
    return cmd


def _protected_inside(root: Path, cfg: Config) -> str | None:
    """A protected file or dir anywhere under root (a disc image, a replay, a secrets file) keeps the whole tree."""
    why = rules.protected_reason(root, cfg)
    if why:
        return why
    for p, _st in walk_no_links(root):
        r = rules.name_protected(Path(p).name)
        if r:
            return f"{r}: {p.removeprefix(chr(92) * 2 + '?' + chr(92))}"
    return None


def _holds_git_worktree(sess: Path) -> bool:
    """A session dir that holds a git worktree (a `.git` file) is kept: it may carry uncommitted work."""
    for p, _st in walk_no_links(sess):
        if Path(p).name == ".git":
            return True
    return False
