"""The Linux platform layer, simulated on any host: the platform is injected (Config.platform / load(platform=...)),
never read from os.name. No game, no cargo, no network.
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

from gdws import buildlock, config as configmod, procs as procsmod, rules  # noqa: E402
from gdws.config import Config  # noqa: E402
from gdws.core import Refused, Workspace, merge_push_command  # noqa: E402
from test_gdws import FakeProcs, touch  # noqa: E402

Usage = namedtuple("Usage", "total used free")
HERE = Path(__file__).resolve().parents[1]

LAPTOP_TOML = """
[gdws]
platform = "linux"
machine = "laptop"
root = "{root}"
game_repo = "{home}/melee_rust"
agents_dir = "{home}/gdws-build/agents"
replays = "{home}/melee_replays"
drives = ["/home", "/"]
build_slots = 3
jobs = 12
default_base = "origin/rust-port"
merge_remote = "origin"
"""


def linux_ws(tmp_path: Path, free_gb: float = 400.0, **kw):
    home = tmp_path / "home" / "gd"
    root = home / "gdws-work"
    (root / "scratch").mkdir(parents=True)
    (home / "melee_rust").mkdir(parents=True)
    (home / "melee_replays" / "set1").mkdir(parents=True)
    cfg = Config(root=root, temp_claude=tmp_path / "tmp" / "claude-1000", bash="/usr/bin/bash", platform="linux",
                 machine="laptop", drives=["/home", "/"], game_repo_dir=home / "melee_rust",
                 agents_root=home / "gdws-build" / "agents", replays_dir=home / "melee_replays", build_slots=3,
                 default_base="origin/rust-port", merge_remote="origin", **kw)
    procs = FakeProcs()
    seen = []

    def usage(p):
        seen.append(str(p))
        return Usage(1000 * 1024 ** 3, 0, int(free_gb * 1024 ** 3))
    ws = Workspace(cfg, procs=procs, disk_usage=usage)
    ws._usage_seen = seen
    return ws, procs, home


def register(ws, name, wt):
    with ws.reg.edit() as data:
        data["lanes"][name] = {"name": name, "worktree": str(wt), "branch": f"port/{name}", "status": "open",
                               "processes": []}


# ======================================================================== config

def test_load_laptop_config_file(tmp_path):
    home = tmp_path / "home" / "gd"
    cf = tmp_path / "config.toml"
    cf.write_text(LAPTOP_TOML.format(root=(home / "gdws-work").as_posix(), home=home.as_posix()))
    cfg = configmod.load(env={"GDWS_CONFIG": str(cf)})
    assert cfg.platform == "linux" and cfg.machine == "laptop" and not cfg.windows
    assert cfg.game_repo == home / "melee_rust"
    assert cfg.agents_dir == home / "gdws-build" / "agents"
    assert cfg.replays == home / "melee_replays"
    assert cfg.state == home / "gdws-work" / "scratch" / "gdws"
    assert cfg.drives == ["/home", "/"] and cfg.build_slots == 3 and cfg.jobs == 12
    assert cfg.lock_mode == "native" and not cfg.owner_play_enabled
    assert cfg.exe_name() == "melee" and cfg.lane_bin("a").name == "melee"
    assert cfg.capabilities == ["linux"]
    assert cfg.default_base == "origin/rust-port" and cfg.merge_remote == "origin"


def test_env_beats_file(tmp_path):
    cf = tmp_path / "config.toml"
    cf.write_text('platform = "linux"\nmax_games = 2\nowner_play = false\n')
    cfg = configmod.load(env={"GDWS_CONFIG": str(cf), "GDWS_MAX_GAMES": "5", "GDWS_OWNER_PLAY": "1",
                              "GDWS_DRIVES": "/data,/"})
    assert cfg.max_games == 5 and cfg.owner_play_enabled and cfg.drives == ["/data", "/"]


def test_linux_defaults_without_a_file(tmp_path):
    cfg = configmod.load(env={"GDWS_CONFIG": str(tmp_path / "none.toml")}, platform="linux")
    assert cfg.drives == ["/home", "/"] and cfg.lock_mode == "native" and not cfg.owner_play_enabled
    assert cfg.bash.endswith("bash") and not cfg.bash.lower().endswith(".exe")
    assert "claude-" in cfg.temp_claude.name


def test_windows_defaults_unchanged(tmp_path):
    cfg = configmod.load(env={"GDWS_CONFIG": str(tmp_path / "none.toml")}, platform="windows")
    assert cfg.root.as_posix() == "E:/Projects/Melee Workspace"
    assert cfg.drives == ["C:", "D:", "E:"] and cfg.lock_mode == "buildlock.sh" and cfg.owner_play_enabled
    assert cfg.lane_bin("a").name == "melee.exe"
    assert cfg.game_repo.as_posix().endswith("Melee Workspace/melee")
    assert cfg.default_base == "pub/rust-port" and cfg.merge_remote == "pub"
    assert cfg.capabilities == ["windows", "iso"]


def test_coordinator_key_from_file(tmp_path):
    kf = tmp_path / "coordinator.key"
    kf.write_text("gdws_testkey\n")
    cfg = configmod.load(env={"GDWS_CONFIG": str(tmp_path / "none.toml"), "GDWS_COORDINATOR_URL": "https://c.example/",
                              "GDWS_COORDINATOR_KEY_FILE": str(kf)}, platform="linux")
    assert cfg.coordinator_url == "https://c.example" and cfg.coordinator_key == "gdws_testkey"


def test_bad_platform_refused():
    with pytest.raises(ValueError):
        Config(root=Path("/x"), temp_claude=Path("/t"), platform="macos")


# ======================================================================== processes

def test_linux_process_names():
    names = ["bash", "melee", "melee-pc", "cargo", "melee.exe", "melee_rust_long"]
    assert procsmod.count_game_names(names, "linux") == 3
    assert procsmod.image_matches(names, "melee.exe", "linux")
    assert procsmod.image_matches(["melee-rs"], "melee", "linux") is False
    assert procsmod.image_matches(["melee-candidate"], "melee-candidate-x86", "linux") is True   # comm cut at 15
    assert procsmod.count_game_names(["melee.exe", "melee", "notepad.exe"], "windows") == 2


def test_priority_kwargs_by_platform():
    lin = procsmod.prio_kwargs("linux", detached=True, nice=10)
    assert callable(lin["preexec_fn"]) and lin["start_new_session"] is True and "creationflags" not in lin
    assert "start_new_session" not in procsmod.prio_kwargs("linux", detached=False)
    win = procsmod.prio_kwargs("windows", detached=False)
    assert win == {"creationflags": procsmod.BELOW_NORMAL}
    assert procsmod.Procs("linux").win is False and procsmod.Procs("windows").win is True


# ======================================================================== tools on Linux

def test_build_on_linux_uses_native_lock_and_no_exe_suffix(tmp_path):
    ws, procs, home = linux_ws(tmp_path)
    wt = ws.cfg.lane_worktree("lin")
    (wt / "rust").mkdir(parents=True)
    register(ws, "lin", wt)

    def fake(cmd, cwd, env):
        touch(Path(env["CARGO_TARGET_DIR"]) / "fast" / "melee", b"ELF....")
    procs.on_run = fake
    res = ws.build("lin")
    assert res["ok"], res
    assert Path(res["bin"]).name == "melee" and Path(res["bin"]).is_file()
    cmd = procs.calls[0]["cmd"]
    assert cmd[1].endswith("buildlock.py") and "run" in cmd and "lin" in cmd
    assert cmd[cmd.index("--dir") + 1] == str(ws.cfg.lock_dir) and cmd[cmd.index("--slots") + 1] == "3"
    assert "buildlock.sh" not in " ".join(cmd)
    assert str(ws.cfg.agents_dir) in procs.calls[0]["env"]["CARGO_TARGET_DIR"]


def test_owner_play_is_desktop_only(tmp_path):
    ws, procs, home = linux_ws(tmp_path)
    with pytest.raises(Refused, match="desktop"):
        ws.owner_play("start", "play.cmd")
    # an owner-play record or lock on this machine does not stop agent work when owner play is off
    ws.cfg.state.mkdir(parents=True, exist_ok=True)
    ws.cfg.owner_file.write_text(json.dumps({"active": True, "exe": "melee.exe"}))
    procs.images.add("melee.exe")
    assert ws.owner_playing() is None and ws.check_owner_exit() is None


def test_owner_play_opt_in_on_linux(tmp_path):
    ws, procs, home = linux_ws(tmp_path, owner_play=True)
    ws.cfg.state.mkdir(parents=True, exist_ok=True)
    ws.cfg.owner_file.write_text(json.dumps({"active": True, "exe": "melee", "started": "x"}))
    procs.images.add("melee")
    assert "owner is playing" in ws.owner_playing()
    wt = ws.cfg.lane_worktree("lin")
    register(ws, "lin", wt)
    with pytest.raises(Refused, match="owner"):
        ws.run_game("lin", "s")


def test_native_lock_holder_counts_as_owner_play(tmp_path):
    ws, procs, home = linux_ws(tmp_path, owner_play=True)
    lk = buildlock.SlotLock(ws.cfg.lock_dir, 1)
    assert lk.try_take("owner-play") == 1
    assert "owner-play" in ws.owner_playing()
    assert ws._lock_holders() == [".cargo-build.lock: owner-play"]


def test_disk_uses_mount_points(tmp_path):
    ws, procs, home = linux_ws(tmp_path, free_gb=22)
    d = ws.disk()
    assert set(d["drives"]) == {"/home", "/"} and d["low"] == ["/home", "/"]
    assert "/home" in ws._usage_seen and "/" in ws._usage_seen
    assert not any(s.endswith("\\") for s in ws._usage_seen)


def test_free_gb_uses_nearest_existing_dir(tmp_path):
    ws, procs, home = linux_ws(tmp_path, free_gb=10)
    with pytest.raises(Refused, match="20 GB"):
        ws._disk_guard()
    assert ws._usage_seen[-1] == str(ws.cfg.root)


def test_run_game_linux_bin_path(tmp_path):
    ws, procs, home = linux_ws(tmp_path)
    wt = ws.cfg.lane_worktree("lin")
    register(ws, "lin", wt)
    touch(ws.cfg.lane_bin("lin"), b"ELF")
    res = ws.run_game("lin", "smoke")
    assert res["ok"] and procs.calls[0]["cmd"][0].endswith(os.sep + "melee")
    assert procs.calls[0]["env"]["MELEE_VOLUME"] == "3"


def test_merge_push_uses_machine_remote():
    assert merge_push_command("origin") == ["push", "origin", "HEAD:refs/heads/rust-port"]
    with pytest.raises(ValueError):
        merge_push_command("+origin")


def test_janitor_on_linux_layout(tmp_path):
    ws, procs, home = linux_ws(tmp_path)
    old = ws.cfg.agents_dir / "oldlane"
    touch(old / "target" / "x.o", b"z" * 100, mtime=time.time() - 30 * 86400)
    os.utime(old / "target", (time.time() - 30 * 86400,) * 2)
    os.utime(old, (time.time() - 30 * 86400,) * 2)
    touch(home / "melee_replays" / "set1" / "Game_1.slp")
    cands = {c["path"]: c for c in ws.janitor_candidates()}
    assert str(old) in cands and "protected" not in cands[str(old)]
    for p in (home / "melee_replays", home / "melee_replays" / "set1", home / "melee_rust", ws.cfg.agents_dir,
              ws.cfg.state, home):
        assert rules.protected_reason(p, ws.cfg) is not None, p
    res = ws.janitor(dry_run=False)
    assert not old.exists() and (home / "melee_replays" / "set1" / "Game_1.slp").exists()
    assert res["freed_bytes"] >= 100


# ======================================================================== the portable build lock

def mk_lock(tmp_path, slots=1, light=2, mem=64 * 1024 * 1024, alive=lambda pid: True, now=None):
    return buildlock.SlotLock(tmp_path / "locks", slots, light, memfree=lambda: mem, alive=alive, host="lap",
                              **({"now": now} if now else {}))


def test_lock_slots_and_release(tmp_path):
    lk = mk_lock(tmp_path, slots=2)
    assert lk.try_take("a") == 1 and lk.try_take("b") == 2 and lk.try_take("c") is None
    assert lk.try_take("a") == 1                       # already ours
    assert not lk.release("c") and lk.holder(1) == "a"
    assert lk.release("a") and lk.holder(1) is None and lk.try_take("c") == 1
    st = {s["slot"]: s["owner"] for s in lk.status()}
    assert st == {"1": "c", "2": "b"}


def test_lock_same_lane_shares(tmp_path):
    lk = mk_lock(tmp_path)
    assert lk.try_take("genoboss") == 1
    assert lk.try_take("genoboss-b") == "genoboss" and lk.try_take("genoboss-2") == "genoboss"
    assert lk.release("genoboss-b") and lk.holder(1) == "genoboss"


def test_lock_memory_gate(tmp_path):
    lk = mk_lock(tmp_path, slots=3, mem=6 * 1024 * 1024)       # 6 GB available: slot 1 only, light ok
    assert lk.try_take("a") == 1 and lk.try_take("b") is None
    assert lk.try_take("c", light=True) == 1
    lk2 = mk_lock(tmp_path / "x", light=2, mem=3 * 1024 * 1024)
    assert lk2.try_take("d", light=True) is None


def test_light_pool_separate(tmp_path):
    lk = mk_lock(tmp_path, slots=1, light=2)
    assert lk.try_take("heavy") == 1
    assert lk.try_take("chk1", light=True) == 1 and lk.try_take("chk2", light=True) == 2
    assert lk.try_take("chk3", light=True) is None
    assert lk.slot_dir(1, True).name == ".cargo-build.lock.L1"


def test_stale_lock_dead_pid_recovered(tmp_path):
    dead = set()
    lk = mk_lock(tmp_path, alive=lambda pid: pid not in dead)
    assert lk.try_take("crashed", pid=999999) == 1
    assert lk.try_take("next") is None
    dead.add(999999)
    assert lk.try_take("next") == 1 and lk.holder(1) == "next"
    assert "recovered" in (lk.dir / "buildslots.log").read_text()


def test_stale_lock_other_host_kept_until_age(tmp_path):
    clock = [1000.0]
    lk = mk_lock(tmp_path, alive=lambda pid: False, now=lambda: clock[0])
    assert lk.try_take("a") == 1
    info = json.loads((lk.slot_dir(1) / "holder.json").read_text())
    info["host"] = "desktop"                              # a pid on another host can't be checked
    (lk.slot_dir(1) / "holder.json").write_text(json.dumps(info))
    assert lk.try_take("b") is None
    clock[0] += 13 * 3600
    assert lk.try_take("b") == 1


def test_half_made_slot_recovered(tmp_path):
    lk = mk_lock(tmp_path, now=lambda: time.time() + 120)
    lk.slot_dir(1).mkdir(parents=True)                    # mkdir happened, the owner file never did
    assert lk.try_take("a") == 1


def test_buildlock_cli_run_releases(tmp_path):
    d = tmp_path / "locks"
    script = HERE / "gdws" / "buildlock.py"
    r = subprocess.run([sys.executable, str(script), "--dir", str(d), "run", "lane1", sys.executable, "-c",
                        "import os,sys; sys.exit(3 if os.path.isdir(sys.argv[1]) else 9)",
                        str(d / ".cargo-build.lock")], capture_output=True, text=True, timeout=60)
    assert r.returncode == 3, r.stderr                    # the command ran inside the lock and its rc came back
    assert not (d / ".cargo-build.lock").exists()
    r = subprocess.run([sys.executable, str(script), "--dir", str(d), "status"], capture_output=True, text=True)
    assert "FREE" in r.stdout


# ======================================================================== systemd units

def test_watcher_units():
    svc = (HERE / "deploy" / "linux" / "gdws-watcher.service").read_text()
    tmr = (HERE / "deploy" / "linux" / "gdws-watcher.timer").read_text()
    assert "watcher.py --once" in svc and "Type=oneshot" in svc and "Nice=" in svc
    assert "OnUnitActiveSec=5min" in tmr and "WantedBy=timers.target" in tmr
    assert "OnBootSec=" in tmr
