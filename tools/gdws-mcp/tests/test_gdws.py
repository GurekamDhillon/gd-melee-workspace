"""Rule tests against a fake workspace root. No game, no cargo, no network.

  python -m pytest tools/gdws-mcp/tests -q
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections import namedtuple
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gdws import discord, rules  # noqa: E402
from gdws.config import Config  # noqa: E402
from gdws.core import Refused, Workspace, merge_push_command  # noqa: E402

Usage = namedtuple("Usage", "total used free")
OLD = time.time() - 30 * 86400


class FakeProcs:
    def __init__(self):
        self.images: set[str] = set()
        self.games = 0
        self.alive: set[int] = set()
        self.calls: list[dict] = []
        self.rc = 0
        self.on_run = None
        self.next_pid = 4000

    def pid_alive(self, pid):
        return pid in self.alive

    def image_running(self, name):
        n = (name or "").lower()
        return n in self.images or (n + ".exe") in self.images

    def count_games(self):
        return self.games

    def run(self, cmd, cwd, env, log, timeout=None):
        self.calls.append({"cmd": [str(c) for c in cmd], "cwd": str(cwd), "env": dict(env), "log": str(log)})
        Path(log).parent.mkdir(parents=True, exist_ok=True)
        Path(log).write_text("fake run\n")
        if self.on_run:
            self.on_run(cmd, cwd, env)
        return self.rc

    def spawn(self, cmd, cwd, env, log):
        self.calls.append({"cmd": [str(c) for c in cmd], "cwd": str(cwd), "env": dict(env), "spawn": True})
        self.next_pid += 1
        self.alive.add(self.next_pid)
        return self.next_pid


def make_ws(tmp_path: Path, free_gb: float = 400.0):
    root = tmp_path / "ws"
    (root / "scratch").mkdir(parents=True)
    (root / "scratch" / "buildlock.sh").write_text("#!/bin/bash\n")
    (root / "scratch" / "owner-play.sh").write_text("#!/bin/bash\n")
    (root / "_build" / "agents").mkdir(parents=True)
    (root / "worktrees").mkdir()
    cfg = Config(root=root, temp_claude=tmp_path / "Temp" / "claude", bash="bash", drives=["C:", "E:"],
                 live_sessions=["live-session"])
    procs = FakeProcs()
    usage = lambda _p: Usage(1000 * 1024 ** 3, 0, int(free_gb * 1024 ** 3))  # noqa: E731
    return Workspace(cfg, procs=procs, disk_usage=usage), procs


def touch(p: Path, data: bytes = b"x" * 100, mtime: float | None = None) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    if mtime:
        os.utime(p, (mtime, mtime))
    return p


def age_tree(p: Path, mtime: float = OLD) -> None:
    for d, dirs, files in os.walk(p):
        for f in files:
            os.utime(Path(d) / f, (mtime, mtime))
    for d, dirs, files in sorted(os.walk(p), key=lambda t: -len(t[0])):
        os.utime(d, (mtime, mtime))


def register_lane(ws: Workspace, name: str, wt: Path, status: str = "open"):
    with ws.reg.edit() as data:
        data["lanes"][name] = {"name": name, "worktree": str(wt), "branch": f"port/{name}", "status": status,
                               "processes": []}


# ======================================================================== janitor: protected paths

PROTECTED_REL = [
    "_build/replays", "_build/replays/hero-2026-11-06/a.slp", "_build/dolphin-oracle", "_build/dolphin-oracle/x",
    "_build/dolphin-peer/user", "_build/sccache", "_build/sccache/ab/cd", "scratch/slippiplay",
    "scratch/slippiplay/melee.exe", "scratch/replays-ext/x.slp", "melee", "melee/rust", ".env", "_build", "scratch",
    "", "worktrees/herolog", "_build/agents/oldlane/disc/game.iso", "_build/agents/oldlane/x.rvz",
    "_build/agents/oldlane/replay-out", "_build/agents/lane/sccache-dir", "Gang-Steals/a",
]


@pytest.mark.parametrize("rel", PROTECTED_REL)
def test_protected_paths_are_protected(tmp_path, rel):
    ws, _ = make_ws(tmp_path)
    assert rules.protected_reason(ws.cfg.root / rel, ws.cfg) is not None


@pytest.mark.parametrize("p", ["outside", "C:/Windows", "D:/melee-archive-2026-11-28"])
def test_outside_workspace_is_protected(tmp_path, p):
    ws, _ = make_ws(tmp_path)
    target = tmp_path / p if p == "outside" else Path(p)
    assert rules.protected_reason(target, ws.cfg) is not None


def test_deletable_paths(tmp_path):
    ws, _ = make_ws(tmp_path)
    for rel in ["_build/agents/oldlane", "_build/agents/oldlane/target", "worktrees/foo/build"]:
        assert rules.protected_reason(ws.cfg.root / rel, ws.cfg) is None, rel
    assert rules.protected_reason(ws.cfg.temp_claude / "proj" / "sess", ws.cfg) is None
    assert rules.protected_reason(ws.cfg.temp_claude / "proj", ws.cfg) is not None
    assert rules.protected_reason(ws.cfg.temp_claude, ws.cfg) is not None


def build_fake_tree(ws: Workspace):
    r, tc = ws.cfg.root, ws.cfg.temp_claude
    protected = [
        touch(r / "_build/replays/hero/a.slp"), touch(r / "_build/dolphin-oracle/User/x.ini"),
        touch(r / "_build/dolphin-peer/User/y.ini"), touch(r / "_build/sccache/aa/bb"),
        touch(r / "scratch/slippiplay/melee.exe"), touch(r / "discs/vanilla.iso"), touch(r / ".env"),
        touch(r / "scratch/replays-ext/b.slp"),
        touch(r / "_build/agents/hasdisc/target/x.o"), touch(r / "_build/agents/hasdisc/game.gcm"),
        touch(r / "_build/agents/herolog/target/y.o"),       # a worktree exists for it: a live lane
        touch(r / "_build/agents/fresh/target/z.o"),         # too new
        touch(tc / "proj/live-session/scratchpad/f"),        # listed live session
        touch(tc / "proj/recent/scratchpad/f"),              # touched today
        touch(tc / "proj/withwt/scratchpad/repo/.git"),      # holds a git worktree
        touch(tc.parent / "other.txt"),                      # outside the claude dir
    ]
    (r / "worktrees" / "herolog").mkdir()
    doomed = [touch(r / "_build/agents/oldlane/target/release/melee.exe", b"x" * 5000),
              touch(tc / "proj/oldsession/scratchpad/big.bin", b"y" * 3000)]
    for d in ["_build/agents/hasdisc", "_build/agents/herolog", "_build/agents/oldlane"]:
        age_tree(r / d)
    for d in ["proj/live-session", "proj/withwt", "proj/oldsession"]:
        age_tree(tc / d)
    for p in [r / "_build/replays", r / "_build/dolphin-oracle", r / "_build/sccache", r / "scratch/slippiplay"]:
        age_tree(p)
    return protected, doomed


def test_janitor_dry_run_proposes_only_rule_matches(tmp_path):
    ws, _ = make_ws(tmp_path)
    protected, doomed = build_fake_tree(ws)
    res = ws.janitor(dry_run=True)
    would = {Path(c["path"]) for c in res["candidates"] if c["action"] == "would delete"}
    assert would == {ws.cfg.root / "_build/agents/oldlane", ws.cfg.temp_claude / "proj/oldsession"}
    kept = {Path(c["path"]): c for c in res["candidates"] if c["action"] == "kept"}
    assert ws.cfg.root / "_build/agents/hasdisc" in kept       # a disc image inside keeps the whole tree
    assert all(p.exists() for p in protected + doomed)          # dry run deletes nothing


def test_janitor_delete_never_touches_protected(tmp_path):
    ws, _ = make_ws(tmp_path)
    protected, doomed = build_fake_tree(ws)
    res = ws.janitor(dry_run=False)
    assert res["freed_bytes"] == 8000
    assert all(p.exists() for p in protected), [str(p) for p in protected if not p.exists()]
    assert not any(p.exists() for p in doomed)
    assert ws.events()["events"][-1]["kind"] == "janitor"


def test_janitor_closed_lane_dirs(tmp_path):
    ws, _ = make_ws(tmp_path, free_gb=30.0)                      # under disk_keep_gb: the target goes too
    touch(ws.cfg.root / "_build/agents/done/target/a.o")        # new, but the lane is closed
    register_lane(ws, "done", ws.cfg.root / "worktrees" / "gone", status="closed")
    res = ws.janitor(dry_run=True)
    assert [c["rule"] for c in res["candidates"] if c["action"] == "would delete"] == ["closed lane"]


def test_janitor_closed_lane_keeps_target_with_plenty_of_disk(tmp_path):
    ws, _ = make_ws(tmp_path)
    touch(ws.cfg.root / "_build/agents/done/target/a.o")
    touch(ws.cfg.root / "_build/agents/done/runs/r.log")
    register_lane(ws, "done", ws.cfg.root / "worktrees" / "gone", status="closed")
    rules = [(Path(c["path"]).name, c["rule"]) for c in ws.janitor(dry_run=True)["candidates"] if c["action"] == "would delete"]
    assert [n for n, _ in rules] == ["runs"]


def test_janitor_trims_oldest_idle_lane_targets_under_keep(tmp_path):
    ws, _ = make_ws(tmp_path, free_gb=30.0)
    for n in ("old", "older"):
        touch(ws.cfg.root / f"_build/agents/{n}/target/a.o", b"x" * 100)
        register_lane(ws, n, ws.cfg.root / "worktrees" / n)
    age_tree(ws.cfg.root / "_build/agents/older", time.time() - 9 * 86400)
    age_tree(ws.cfg.root / "_build/agents/old", time.time() - 3 * 86400)
    touch(ws.cfg.root / "_build/agents/fresh/target/a.o")          # touched just now: a build may be running
    register_lane(ws, "fresh", ws.cfg.root / "worktrees" / "fresh")
    res = ws.trim_targets()
    assert any("older" in p and p.endswith("target") for p in res["deleted"])
    assert (ws.cfg.root / "_build/agents/fresh/target").exists()


def test_janitor_open_lane_never_matched(tmp_path):
    ws, _ = make_ws(tmp_path)
    touch(ws.cfg.root / "_build/agents/busy/target/a.o")
    age_tree(ws.cfg.root / "_build/agents/busy")
    register_lane(ws, "busy", ws.cfg.root / "worktrees" / "busy")
    assert ws.janitor(dry_run=True)["candidates"] == []


@pytest.mark.skipif(os.name != "nt", reason="junctions are Windows-only")
def test_delete_does_not_follow_junctions(tmp_path):
    ws, _ = make_ws(tmp_path)
    precious = touch(tmp_path / "precious" / "keep.txt")
    lane = ws.cfg.root / "_build/agents/linky"
    touch(lane / "target/a.o")
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(lane / "target" / "j"), str(tmp_path / "precious")],
                       capture_output=True)
    if r.returncode != 0:
        pytest.skip("mklink /J not available")
    time.sleep(0.05)
    ws.janitor(dry_run=False, older_than_days=0)   # utime cannot age the junction itself on Windows
    assert not lane.exists()
    assert precious.exists()


# ======================================================================== build: owner always real-net

@pytest.mark.parametrize("feats", [None, [], ["foo"], ["real-net"], ["foo,bar"], ["real-net", "foo"]])
@pytest.mark.parametrize("profile", [None, "fast", "perf"])
def test_owner_build_always_real_net_release(feats, profile):
    args, prof, out = rules.build_command("owner", feats, profile=profile)
    assert prof == "release" and "--release" in args
    i = args.index("--features")
    assert "real-net" in args[i + 1].split(",")
    assert out.count("real-net") == 1
    assert args[args.index("-j") + 1] == "8"


def test_agent_build_defaults_fast_and_keeps_features():
    args, prof, out = rules.build_command("agent", ["foo"])
    assert prof == "fast" and args[args.index("--profile") + 1] == "fast"
    assert out == ["foo"] and "real-net" not in args[args.index("--features") + 1]
    args, _, _ = rules.build_command("agent", [])
    assert "--features" not in args


def test_bad_feature_and_kind_refused():
    with pytest.raises(ValueError):
        rules.build_command("agent", ["foo; rm -rf /"])
    with pytest.raises(ValueError):
        rules.build_command("candidate", [])


def lane_with_worktree(ws, name="lane1"):
    wt = ws.cfg.root / "worktrees" / name
    (wt / "rust").mkdir(parents=True)
    register_lane(ws, name, wt)
    return wt


def fake_cargo(ws, procs, lane, profile, content: bytes):
    def on_run(cmd, cwd, env):
        exe = Path(env["CARGO_TARGET_DIR"]) / profile / "melee.exe"
        touch(exe, content)
    procs.on_run = on_run


def test_owner_build_command_and_private_target(tmp_path):
    ws, procs = make_ws(tmp_path)
    lane_with_worktree(ws)
    fake_cargo(ws, procs, "lane1", "release", b"MZ good exe")
    res = ws.build("lane1", kind="owner", features=[])
    assert res["ok"], res
    call = procs.calls[-1]
    assert call["cmd"][1].endswith("buildlock.sh") and call["cmd"][2:4] == ["run", "lane1"]
    assert "--features" in call["cmd"] and "real-net" in call["cmd"][call["cmd"].index("--features") + 1]
    assert Path(call["env"]["CARGO_TARGET_DIR"]) == ws.cfg.root / "_build/agents/lane1/target-owner"
    assert "CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER" not in call["env"]       # owner builds: the default linker
    assert call["env"]["SCCACHE_DIR"] == str(ws.cfg.sccache_dir) and call["env"]["RUSTC_WRAPPER"] == "sccache"
    assert res["size"] == len(b"MZ good exe")
    assert Path(res["bin"]) == ws.cfg.lane_bin("lane1") and Path(res["bin"]).exists()


def test_owner_build_fails_when_exe_lacks_real_net(tmp_path):
    ws, procs = make_ws(tmp_path)
    lane_with_worktree(ws)
    fake_cargo(ws, procs, "lane1", "release", b"MZ ... wss: needs a build with the melee real-net feature ...")
    res = ws.build("lane1", kind="owner")
    assert not res["ok"] and "real-net" in res["error"]
    assert not ws.cfg.lane_bin("lane1").exists()


def test_build_refused_low_disk_and_owner_play(tmp_path):
    ws, procs = make_ws(tmp_path, free_gb=12)
    lane_with_worktree(ws)
    with pytest.raises(Refused, match="GB free"):
        ws.build("lane1")
    ws2, procs2 = make_ws(tmp_path / "b")
    lane_with_worktree(ws2)
    start_owner_play(ws2, procs2)
    with pytest.raises(Refused, match="owner"):
        ws2.build("lane1")
    assert procs2.calls == []


# ======================================================================== run_game

def start_owner_play(ws, procs, exe="melee-candidate12.exe"):
    (ws.cfg.state).mkdir(parents=True, exist_ok=True)
    ws.cfg.owner_file.write_text(json.dumps({"active": True, "exe": exe, "launcher": "play.cmd",
                                             "started": "2026-11-28T10:00:00"}))
    procs.images.add(exe)


def ready_lane(ws):
    lane_with_worktree(ws)
    touch(ws.cfg.lane_bin("lane1"), b"MZ")


def test_run_game_refuses_during_owner_play(tmp_path):
    ws, procs = make_ws(tmp_path)
    ready_lane(ws)
    start_owner_play(ws, procs)
    with pytest.raises(Refused, match="owner is playing"):
        ws.run_game("lane1", "fd fox")
    assert procs.calls == []


def test_run_game_refuses_while_owner_play_holds_lock(tmp_path):
    ws, procs = make_ws(tmp_path)
    ready_lane(ws)
    touch(ws.cfg.lock_dir / ".cargo-build.lock.2" / "owner", b"owner-play\n")
    with pytest.raises(Refused, match="owner-play"):
        ws.run_game("lane1", "fd fox")


def test_run_game_after_owner_exits_and_env(tmp_path):
    ws, procs = make_ws(tmp_path)
    ready_lane(ws)
    start_owner_play(ws, procs)
    procs.images.clear()                       # the owner closed the game
    res = ws.run_game("lane1", "fd fox", args=["--scenario", "x"])
    assert res["ok"]
    env = procs.calls[-1]["env"]
    assert env["MELEE_INPUT"] == "n" and env["MELEE_PAD_IGNORE_ADAPTER"] == "1"
    assert env["MELEE_WINDOW_HIDDEN"] == "1" and env["MELEE_WINDOW_UNFOCUSED"] == "1" and env["MELEE_VOLUME"] == "3"
    assert env["MELEE_WINDOW_TITLE"] == "lane1 agent: fd fox"
    assert env["MELEE_WINDOW_OFFSCREEN"] == "1"         # hidden runs present offscreen (warmhide2)
    assert procs.calls[-1]["cmd"][0] == str(ws.cfg.lane_bin("lane1"))   # the fixed exe path
    kinds = [e["kind"] for e in ws.events()["events"]]
    assert "game exited" not in kinds          # run_game does not consume the exit; status/watcher do


def test_game_env_offscreen_default_and_override():
    from gdws.rules import game_env
    assert game_env("lane1", "x")["MELEE_WINDOW_OFFSCREEN"] == "1"
    env = game_env("lane1", "x", {"MELEE_WINDOW_OFFSCREEN": "0"})   # a run that measures presenting
    assert env["MELEE_WINDOW_OFFSCREEN"] == "0" and env["MELEE_WINDOW_HIDDEN"] == "1"

def test_run_game_env_overrides_refused(tmp_path):
    ws, _ = make_ws(tmp_path)
    ready_lane(ws)
    for bad in ({"MELEE_VOLUME": "100"}, {"MELEE_INPUT": "d"}, {"MELEE_WINDOW_TITLE": "x"}, {"PATH": "x"}):
        with pytest.raises(ValueError):
            ws.run_game("lane1", "s", env=bad)


def test_run_game_net_rules(tmp_path):
    ws, procs = make_ws(tmp_path)
    ready_lane(ws)
    with pytest.raises(ValueError):
        ws.run_game("lane1", "s", args=["--mm", "ws://127.0.0.1:5000"], net="none")
    with pytest.raises(ValueError):
        ws.run_game("lane1", "s", env={"MELEE_SLIPPI_MM_URL": "wss://mm.slippi.gg"}, net="loopback")
    with pytest.raises(ValueError):
        ws.run_game("lane1", "s", args=["--mm-real"], net="loopback")
    with pytest.raises(ValueError):
        ws.run_game("lane1", "s", net="internet")
    assert ws.run_game("lane1", "s", env={"MELEE_SLIPPI_MM_URL": "ws://127.0.0.1:5000"}, net="loopback")["ok"]


def test_run_game_cap(tmp_path):
    ws, procs = make_ws(tmp_path)
    ready_lane(ws)
    procs.games = 3
    with pytest.raises(Refused, match="cap"):
        ws.run_game("lane1", "s")


def test_run_game_needs_open_lane_and_exe(tmp_path):
    ws, _ = make_ws(tmp_path)
    with pytest.raises(Refused):
        ws.run_game("nolane", "s")
    lane_with_worktree(ws)
    with pytest.raises(Refused, match="build"):
        ws.run_game("lane1", "s")


# ======================================================================== owner_play exit event, watcher

def test_owner_exit_posts_event_once(tmp_path):
    ws, procs = make_ws(tmp_path)
    start_owner_play(ws, procs)
    assert ws.watch_once() == []
    procs.images.clear()
    evs = ws.watch_once()
    assert [e["kind"] for e in evs] == ["game exited"]
    assert ws.watch_once() == []
    assert ws.owner_play("status")["state"]["active"] is False


def test_watcher_disk_low_and_upstream(tmp_path):
    ws, procs = make_ws(tmp_path, free_gb=10)
    touch(ws.cfg.upstream_news, b"2026-11-28 09:00 slippi: 1 gameplay commit\n")
    kinds = [e["kind"] for e in ws.watch_once()]
    assert kinds.count("disk low") == 2 and kinds.count("upstream news") == 1
    assert ws.watch_once() == []               # no repeats
    with open(ws.cfg.upstream_news, "a") as f:
        f.write("2026-11-29 09:00 doldecomp: 2 new\n")
    assert [e["kind"] for e in ws.watch_once()] == ["upstream news"]


def test_watcher_lane_process_end(tmp_path):
    ws, procs = make_ws(tmp_path)
    ready_lane(ws)
    r = ws.run_game("lane1", "bg", wait=False)
    assert ws.busy()
    procs.alive.discard(r["pid"])
    evs = [e for e in ws.watch_once() if e["kind"] == "lane finished"]
    assert len(evs) == 1 and "bg" in evs[0]["text"]
    assert not ws.busy()


# ======================================================================== events + notify

def test_events_since_cursor(tmp_path):
    ws, _ = make_ws(tmp_path)
    for i in range(5):
        ws.ev.append("t", f"e{i}")
    r = ws.events()
    assert r["next"] == 5 and len(r["events"]) == 5
    r2 = ws.events(since="3")
    assert [e["text"] for e in r2["events"]] == ["e3", "e4"]
    assert ws.events(since=r2["next"])["events"] == []


def test_notify_unconfigured_is_noop(tmp_path):
    ws, _ = make_ws(tmp_path)
    r = ws.notify("hello")
    assert r["sent"] is False and r["reason"] == "discord not configured"
    assert "discord not configured" in ws.cfg.log_file.read_text()


def test_notify_configured_posts_sanitized(tmp_path):
    ws, _ = make_ws(tmp_path)
    touch(ws.cfg.env_discord, b"DISCORD_BOT_TOKEN=abc\nDISCORD_CHANNEL_ID=123\n")
    seen = {}

    class Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def opener(req, timeout):
        seen["url"], seen["body"], seen["auth"] = req.full_url, json.loads(req.data), req.get_header("Authorization")
        return Resp()

    r = discord.post(ws.cfg, r"built C:\Users\Gurek\x\melee.exe for GURE#123 @everyone", "ok", opener=opener)
    assert r["sent"] and seen["url"].endswith("/channels/123/messages") and seen["auth"] == "Bot abc"
    c = seen["body"]["content"]
    assert "Gurek" not in c and "GURE#123" not in c and "C:\\" not in c and "@everyone" not in c
    assert seen["body"]["allowed_mentions"] == {"parse": []}


def test_sanitize_short_single_line():
    s = rules.sanitize("a\nb " + "z" * 500)
    assert "\n" not in s and len(s) <= 180
    assert "<path>" in rules.sanitize("log at /home/gd/melee_rust/build.log")


# ======================================================================== merge + lanes with real git

def git(cwd, *a):
    r = subprocess.run(["git", "-C", str(cwd), *a], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def git_ws(tmp_path):
    """A fake root whose melee/ is a clone of a bare 'pub' remote that has rust-port."""
    ws, procs = make_ws(tmp_path)
    pub = tmp_path / "pub.git"
    subprocess.run(["git", "init", "-q", "--bare", str(pub)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "-b", "rust-port", str(seed)], check=True)
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        git(seed, "config", k, v)
    touch(seed / "rust" / "Cargo.toml", b"[workspace]\n")
    git(seed, "add", ".")
    git(seed, "commit", "-q", "-m", "base")
    git(seed, "push", "-q", str(pub), "rust-port")
    repo = ws.cfg.game_repo
    subprocess.run(["git", "clone", "-q", "-o", "pub", "-b", "rust-port", str(pub), str(repo)], check=True)
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        git(repo, "config", k, v)
    return ws, procs, pub


def commit(wt, name, msg):
    touch(Path(wt) / name, msg.encode())
    git(wt, "add", ".")
    git(wt, "commit", "-q", "-m", msg)


def test_lane_open_close_frees_and_removes_clean_pushed(tmp_path):
    ws, procs, pub = git_ws(tmp_path)
    lane = ws.lane_open("feat", "port/feat")["lane"]
    wt = Path(lane["worktree"])
    assert wt.is_dir() and ws.lanes()["lanes"]["feat"]["status"] == "open"
    touch(ws.cfg.lane_target("feat") / "release" / "melee.exe", b"x" * 1000)
    touch(wt / "build" / "cargo" / "a.o", b"y" * 500)
    res = ws.lane_close("feat")
    assert res["worktree"]["removed"] is True
    assert res["freed_bytes"] >= 500 and not wt.exists()
    assert (ws.cfg.lane_target("feat") / "release" / "melee.exe").exists()      # plenty of disk: target kept
    assert ws.lanes()["lanes"]["feat"]["status"] == "closed"


def test_lane_close_keeps_dirty_or_unpushed_worktree(tmp_path):
    ws, procs, pub = git_ws(tmp_path)
    wt = Path(ws.lane_open("dirty", "port/dirty")["lane"]["worktree"])
    touch(wt / "new.txt")
    r = ws.lane_close("dirty")
    assert r["worktree"]["removed"] is False and "uncommitted" in r["worktree"]["kept"] and wt.exists()
    wt2 = Path(ws.lane_open("ahead", "port/ahead")["lane"]["worktree"])
    commit(wt2, "f.txt", "local only")
    r = ws.lane_close("ahead")
    assert r["worktree"]["removed"] is False and "not on any remote" in r["worktree"]["kept"]


def test_lane_close_refuses_live_process(tmp_path):
    ws, procs = make_ws(tmp_path)
    ready_lane(ws)
    ws.run_game("lane1", "bg", wait=False)
    with pytest.raises(Refused, match="live"):
        ws.lane_close("lane1")


def test_merge_fast_forward_push_and_checks(tmp_path):
    ws, procs, pub = git_ws(tmp_path)
    wt = Path(ws.lane_open("m", "port/m")["lane"]["worktree"])
    commit(wt, "a.txt", "feature: thing")
    res = ws.merge("m")
    assert res["ok"] and res["pushed"], res
    cmds = [" ".join(c["cmd"]) for c in procs.calls]
    assert any("cargo check -p melee --features real-net -j 8" in c and "--light" in c for c in cmds)
    gate = [c for c in procs.calls if c["cmd"][-1].endswith("gate.sh")]
    assert gate and gate[0]["env"]["RELEASE"] == "1"
    assert git(pub, "rev-parse", "rust-port") == git(wt, "rev-parse", "HEAD")
    assert [e["kind"] for e in ws.events()["events"]][-1] == "lane merged"


def test_merge_refuses_non_fast_forward_and_wip(tmp_path):
    ws, procs, pub = git_ws(tmp_path)
    wt = Path(ws.lane_open("nf", "port/nf")["lane"]["worktree"])
    commit(wt, "a.txt", "lane work")
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", "-b", "rust-port", str(pub), str(other)], check=True)
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        git(other, "config", k, v)
    commit(other, "b.txt", "someone else")
    git(other, "push", "-q", "origin", "rust-port")
    before = git(pub, "rev-parse", "rust-port")
    res = ws.merge("nf")
    assert not res["ok"] and "fast-forward" in res["error"] and procs.calls == []
    assert git(pub, "rev-parse", "rust-port") == before
    wt2 = Path(ws.lane_open("wip", "port/wip")["lane"]["worktree"])
    git(wt2, "merge", "-q", "pub/rust-port")
    commit(wt2, "w.txt", "WIP: half done")
    res = ws.merge("wip")
    assert not res["ok"] and res["error"].startswith("wip") and not res["pushed"]
    assert git(pub, "rev-parse", "rust-port") == before


def test_merge_stops_when_gate_fails(tmp_path):
    ws, procs, pub = git_ws(tmp_path)
    wt = Path(ws.lane_open("g", "port/g")["lane"]["worktree"])
    commit(wt, "a.txt", "work")
    procs.rc = 1
    before = git(pub, "rev-parse", "rust-port")
    res = ws.merge("g")
    assert not res["ok"] and "real-net" in res["error"]
    assert git(pub, "rev-parse", "rust-port") == before


def test_push_command_never_forces():
    cmd = merge_push_command()
    assert cmd == ["push", "pub", "HEAD:refs/heads/rust-port"]
    assert not any("force" in a or a == "-f" or a.startswith("+") for a in cmd)


def test_discord_action_pings_only_the_owner(tmp_path):
    """Nov 28: the owner wants a ping when something needs him; only his id may be mentioned, info stays silent."""
    import json as _json
    from types import SimpleNamespace
    from gdws import discord as dc
    envf = tmp_path / ".env-discord"
    envf.write_text("DISCORD_BOT_TOKEN=t\nDISCORD_CHANNEL_ID=123\nDISCORD_OWNER_ID=42\n")
    cfg = SimpleNamespace(env_discord=envf)
    sent = []

    class R:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def opener(req, timeout=10):
        sent.append(_json.loads(req.data))
        return R()
    dc.post(cfg, "laptop needs you @everyone", "action", opener=opener)
    dc.post(cfg, "lane merged", "info", opener=opener)
    a, i = sent
    assert a["content"].startswith("<@42> ") and a["allowed_mentions"] == {"parse": [], "users": ["42"]}
    assert "@everyone" not in a["content"]
    assert "<@" not in i["content"] and i["allowed_mentions"] == {"parse": []}


def test_owner_messages_only_owner_after_start(tmp_path):
    import json as _json
    from types import SimpleNamespace
    from gdws import discord as dc
    envf = tmp_path / ".env-discord"
    envf.write_text("DISCORD_BOT_TOKEN=t\nDISCORD_CHANNEL_ID=123\nDISCORD_OWNER_ID=42\n")
    cfg = SimpleNamespace(env_discord=envf)
    pages = [[{"id": "100", "author": {"id": "9"}, "content": "x"}],
             [{"id": "102", "author": {"id": "42"}, "content": "<@777> yes do it", "message_reference": {"message_id": "101"}},
              {"id": "101", "author": {"id": "9"}, "content": "bot alert"},
              {"id": "103", "author": {"id": "42"}, "content": ""}]]

    class R:
        def __init__(self, b): self.b = b
        def read(self): return _json.dumps(self.b).encode()
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def opener(req, timeout=10):
        return R(pages.pop(0))
    first, newest = dc.owner_messages(cfg, None, opener=opener)
    assert first == [] and newest == "100"           # nothing before the listener started counts
    msgs, newest = dc.owner_messages(cfg, newest, opener=opener)
    assert newest == "103" and [m["id"] for m in msgs] == ["102", "103"]
    assert msgs[0]["text"] == "yes do it" and msgs[0]["reply_to"] == "101" and not msgs[0]["hidden"]
    assert msgs[1]["hidden"]


def test_ask_posts_options_and_reads_only_owner_reaction(tmp_path):
    import json as _json
    from types import SimpleNamespace
    from gdws import discord as dc
    envf = tmp_path / ".env-discord"
    envf.write_text("DISCORD_BOT_TOKEN=t\nDISCORD_CHANNEL_ID=123\nDISCORD_OWNER_ID=42\n")
    cfg = SimpleNamespace(env_discord=envf)
    calls = []

    class R:
        def __init__(self, b=None): self.b = b
        def read(self): return _json.dumps(self.b).encode()
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def opener(req, timeout=10):
        calls.append((req.get_method(), req.full_url, req.data and _json.loads(req.data)))
        if req.get_method() == "POST":
            return R({"id": "555"})
        if req.get_method() == "GET":
            return R([{"id": "9"}] if "1%EF%B8%8F" in req.full_url else [{"id": "42"}])
        return R()
    r = dc.ask(cfg, "Merge it?", ["merge", "skip"], opener=opener)
    assert r["sent"] and r["id"] == "555" and r["options"] == ["merge", "skip"]
    post = calls[0][2]
    assert post["content"].startswith("<@42> ") and "merge" in post["content"] and post["allowed_mentions"]["users"] == ["42"]
    assert sum(1 for c in calls if c[0] == "PUT") == 2           # one reaction per option
    # option 1 was reacted by someone else only; option 2 by the owner
    assert dc.owner_reaction(cfg, "555", r["emojis"], opener=opener) == r["emojis"][1]
