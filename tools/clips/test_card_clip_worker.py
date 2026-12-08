"""Tests for card_clip_worker: fakes for subprocess, HTTP and processes; no game, no network.
The one GPU test (skipped without NVENC) encodes a synthetic test pattern, never game footage."""
import hashlib
import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import card_clip_worker as w  # noqa: E402

HERE = Path(__file__).parent
ISO = "D:/discs/secret-vanilla.iso"


# ---- fixtures -----------------------------------------------------------------------------------------------------

@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    (root / "scratch").mkdir(parents=True)
    (root / ".env").write_text(f'export GW_ISO_VANILLA="{ISO}"\nOTHER=1\n')
    exe = tmp_path / "pinned" / "melee.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"pinned engine bytes")
    key = tmp_path / "worker.key"
    key.write_text("cw_" + "ab" * 32 + "\n")
    return SimpleNamespace(root=root, exe=exe, key=key, tmp=tmp_path)


def write_cfg(ws, **over):
    vals = {
        "site": "https://bracket.example", "name": "desktop", "key_file": ws.key.as_posix(),
        "engine_exe": ws.exe.as_posix(), "engine_sha256": hashlib.sha256(ws.exe.read_bytes()).hexdigest(),
        "engine_build": "rust-port test", "workspace": ws.root.as_posix(), "work_dir": (ws.tmp / "work").as_posix(),
    }
    vals.update(over)
    lines = [f"{k} = {json.dumps(v)}" for k, v in vals.items() if v is not None]
    p = ws.tmp / "worker.toml"
    p.write_text("\n".join(lines) + "\n")
    return p


@pytest.fixture
def cfg(ws):
    return w.load_config(write_cfg(ws))


def done(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, out, err)


GOOD_PROBE = json.dumps({
    "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720, "r_frame_rate": "60/1"},
                {"codec_type": "audio", "codec_name": "aac"}],
    "format": {"duration": "3.016"}})


class FakeRun:
    """subprocess.run for nvidia-smi, ffmpeg -encoders, ffprobe and volumedetect."""

    def __init__(self, gpu=True, nvenc=True, probe=GOOD_PROBE, max_db="-6.0"):
        self.gpu, self.nvenc, self.probe, self.max_db, self.calls = gpu, nvenc, probe, max_db, []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        if cmd[0] == "nvidia-smi":
            return done(0, "GPU 0: NVIDIA GeForce RTX 5070 (UUID: GPU-x)\n") if self.gpu else done(9, "", "no devices")
        if "-encoders" in cmd:
            return done(0, " V....D h264_nvenc   NVIDIA NVENC H.264 encoder\n" if self.nvenc else " V....D libx264  x\n")
        if "ffprobe" in cmd[0]:
            return done(0, self.probe)
        if "volumedetect" in cmd:
            return done(0, "", f"[Parsed_volumedetect_0] mean_volume: -20.0 dB\n[Parsed_volumedetect_0] max_volume: {self.max_db} dB\n")
        raise AssertionError(f"unexpected command {cmd}")


class FakeProc:
    def __init__(self, cmd, finish_after=1, rc=0, write=True, on_poll=None):
        self.cmd, self.pid, self.left, self.rc, self.killed = cmd, 4242, finish_after, rc, False
        self.on_poll = on_poll
        if write and rc == 0:
            Path(cmd[cmd.index("--out") + 1]).write_bytes(b"\x00\x00\x00\x18ftypisom fake mp4 body")

    def poll(self):
        if self.on_poll:
            self.on_poll(self)
        if self.killed:
            return -9
        if self.left <= 0:
            return self.rc
        self.left -= 1
        return None

    def wait(self, timeout=None):
        return self.rc


class FakePopen:
    def __init__(self, **kw):
        self.kw, self.procs, self.calls = kw, [], []

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        p = FakeProc(cmd, **self.kw)
        self.procs.append(p)
        return p


def fake_kill(proc):
    proc.killed = True


class FakeHttp:
    def __init__(self, jobs=None, replay=b"SLP-bytes", upload=None, hb=None):
        self.jobs = list(jobs or [])
        self.replay_bytes, self.upload_result, self.hb = replay, upload, hb or {}
        self.log = []  # every request, to check what leaves the machine

    def claim(self, engine, slots, caps):
        self.log.append(("claim", {"engine": engine, "slots": slots, "caps": list(caps)}))
        out, self.jobs = self.jobs, []
        return out

    def heartbeat(self, jobs, engine, slots, caps):
        self.log.append(("heartbeat", {"jobs": list(jobs), "engine": engine, "slots": slots, "caps": list(caps)}))
        return self.hb

    def replay(self, moment, dest):
        self.log.append(("replay", moment))
        if isinstance(self.replay_bytes, Exception):
            raise self.replay_bytes
        dest.write_bytes(self.replay_bytes)

    def upload(self, moment, body, sha):
        self.log.append(("upload", {"moment": moment, "sha": sha, "len": len(body)}))
        assert hashlib.sha256(body).hexdigest() == sha
        if isinstance(self.upload_result, Exception):
            raise self.upload_result
        return self.upload_result or {"moment": moment, "state": "ready", "duplicate": False}

    def fail(self, moment, reason):
        self.log.append(("fail", {"moment": moment, "reason": reason}))
        return {"moment": moment, "state": "queued"}

    def kinds(self):
        return [k for k, _ in self.log]


JOB = {"moment": 17, "game_id": 5, "port": 1, "from": -55, "to": 98, "kind": "moment",
       "replay": "/v1/clips/17/replay", "lease_secs": 120, "heartbeat_secs": 30}


def make_worker(cfg, http, run=None, popen=None):
    return w.Worker(cfg, http, Path(ISO), run=run or FakeRun(), popen=popen or FakePopen(), kill=fake_kill,
                    sleep=lambda s: None, render_poll=0, environ={"PATH": "x"})


def owner_lock(ws, text="owner-play"):
    d = ws.root / "scratch" / ".light-run.lock"
    d.mkdir(exist_ok=True)
    if text is not None:
        (d / "owner").write_text(text + "\n")
    return d


# ---- the command and its environment ------------------------------------------------------------------------------

def test_clip_command_is_the_spec_format(cfg):
    cmd = w.clip_command(cfg, Path(ISO), Path("r.slp"), JOB, Path("o.mp4"))
    assert cmd == [str(cfg.engine_exe), "clip", "--iso", str(Path(ISO)), "--replay", "r.slp", "--from", "-55",
                   "--to", "98", "--size", "1280x720", "--fps", "60", "--codec", "h264", "--music", "off",
                   "--out", "o.mp4"]


def test_env_sets_volume_adapter_title_and_lock(cfg, ws):
    env = w.clip_env({"PATH": "x", "MELEE_VOLUME": "100"}, cfg, JOB)
    assert env["MELEE_VOLUME"] == "3"
    assert env["MELEE_PAD_IGNORE_ADAPTER"] == "1"
    assert env["MELEE_WINDOW_TITLE"] == "clip-worker rust-port test moment 17"
    assert Path(env["MELEE_OWNER_PLAY_LOCK"]) == ws.root / "scratch" / ".light-run.lock" / "owner"


def test_iso_comes_from_env_and_is_never_sent(cfg, ws):
    assert w.iso_path(ws.root) == Path(ISO)
    (ws.root / ".env").write_text("GW_ISO_VANILLA=D:/plain.iso\n")
    assert w.iso_path(ws.root) == Path("D:/plain.iso")
    (ws.root / ".env").write_text(f"GW_ISO_VANILLA='{ISO}'\n")
    assert w.iso_path(ws.root) == Path(ISO)
    http = FakeHttp([dict(JOB)])
    make_worker(cfg, http).run_once()
    sent = json.dumps(http.log)
    assert "secret-vanilla" not in sent and "discs" not in sent
    assert ("upload" in http.kinds())


def test_the_render_log_is_scrubbed_of_the_iso(tmp_path):
    p = tmp_path / "r.log"
    p.write_bytes(b"booting D:\\discs\\secret-vanilla.iso ok; again D:/discs/secret-vanilla.iso\n")
    w.scrub(p, "D:/discs/secret-vanilla.iso")
    assert b"secret" not in p.read_bytes() and p.read_bytes().count(b"<iso>") == 2


def test_the_key_is_never_shown(ws):
    k = w.read_key(ws.key)
    h = w.Http("https://bracket.example", k)
    assert k not in repr(h) and "hidden" in repr(h)
    bad = ws.tmp / "bad.key"
    bad.write_text("org_secret")
    with pytest.raises(w.ConfigError) as e:
        w.read_key(bad)
    assert "org_secret" not in str(e.value)


def test_http_sends_bearer_and_maps_errors():
    seen = []

    class Resp:
        def __init__(self, body): self.body = body
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return self.body

    def opener(req, timeout):
        seen.append(req)
        if req.full_url.endswith("/fail"):
            import io, urllib.error
            raise urllib.error.HTTPError(req.full_url, 409, "x", {}, io.BytesIO(b'{"code":"lease"}'))
        return Resp(b'{"jobs": [], "moment": 3, "state": "ready", "duplicate": true}')

    h = w.Http("https://s.example/", "cw_" + "0" * 64, opener=opener)
    assert h.claim("a" * 12, 1, ["gpu", "nvenc"]) == []
    assert h.upload(3, b"mp4", "f" * 64)["duplicate"] is True
    with pytest.raises(w.ApiError) as e:
        h.fail(3, "error")
    assert (e.value.status, e.value.code) == (409, "lease")
    assert seen[0].full_url == "https://s.example/v1/clips/claim"
    assert seen[0].get_header("Authorization") == "Bearer cw_" + "0" * 64
    assert json.loads(seen[0].data) == {"engine": "a" * 12, "slots": 1, "caps": ["gpu", "nvenc"]}
    assert seen[1].get_method() == "PUT" and seen[1].get_header("X-clip-sha256") == "f" * 64


# ---- owner play ---------------------------------------------------------------------------------------------------

def test_owner_lock_pauses_and_an_unreadable_lock_counts_as_playing(ws):
    assert not w.owner_playing(ws.root)
    d = owner_lock(ws, "agent-lane-7")
    assert not w.owner_playing(ws.root)  # another holder of the light-run lock is not the owner
    (d / "owner").write_text("owner-play\n")
    assert w.owner_playing(ws.root)
    (d / "owner").unlink()
    assert w.owner_playing(ws.root)  # dir without a readable owner: playing
    (d / "owner").mkdir()  # unreadable as a file
    assert w.owner_playing(ws.root)


def test_owner_playing_means_no_claim(cfg, ws):
    owner_lock(ws)
    http = FakeHttp([dict(JOB)])
    assert make_worker(cfg, http).run_once() == "owner playing"
    assert http.log == []


def test_owner_starting_mid_render_kills_it_and_hands_the_job_back(cfg, ws):
    polls = {"n": 0}

    def lock_at_2(proc):
        polls["n"] += 1
        if polls["n"] == 2:
            owner_lock(ws)

    popen = FakePopen(finish_after=10, on_poll=lock_at_2)
    http = FakeHttp([dict(JOB)])
    make_worker(cfg, http, popen=popen).run_once()
    assert popen.procs[0].killed
    assert ("fail", {"moment": 17, "reason": "paused"}) in http.log
    assert "upload" not in http.kinds()


# ---- exit codes, GPU, engine pin ----------------------------------------------------------------------------------

@pytest.mark.parametrize("rc,reason", [(4, "not_exact"), (5, "encoder"), (6, "error"), (1, "error"), (3, "error")])
def test_exit_codes_map_to_fail_reasons(cfg, rc, reason):
    http = FakeHttp([dict(JOB)])
    make_worker(cfg, http, popen=FakePopen(rc=rc)).run_once()
    assert http.log[-1] == ("fail", {"moment": 17, "reason": reason})
    assert "upload" not in http.kinds()


def test_render_runs_below_normal_without_a_window(cfg):
    popen = FakePopen()
    make_worker(cfg, FakeHttp([dict(JOB)]), popen=popen).run_once()
    _, kw = popen.calls[0]
    if sys.platform == "win32":
        assert kw["creationflags"] & w.BELOW_NORMAL_PRIORITY_CLASS
        assert kw["creationflags"] & w.CREATE_NO_WINDOW


@pytest.mark.parametrize("gpu,nvenc", [(False, True), (True, False)])
def test_no_gpu_or_no_nvenc_means_no_claim(cfg, gpu, nvenc):
    http = FakeHttp([dict(JOB)])
    out = make_worker(cfg, http, run=FakeRun(gpu=gpu, nvenc=nvenc)).run_once()
    assert "claim" not in http.kinds()
    assert ("GPU" in out) if not gpu else ("h264_nvenc" in out)


def test_gpu_ready_needs_both():
    assert w.gpu_ready(FakeRun())[0]
    assert not w.gpu_ready(FakeRun(gpu=False))[0]
    assert not w.gpu_ready(FakeRun(nvenc=False))[0]

    def missing(cmd, **kw):
        raise FileNotFoundError(cmd[0])
    assert not w.gpu_ready(missing)[0]


def test_engine_must_match_its_pin(ws, cfg):
    assert w.engine_ok(cfg)[0]
    ws.exe.write_bytes(b"a different build")
    ok, why = w.engine_ok(cfg)
    assert not ok and "pinned" in why
    http = FakeHttp([dict(JOB)])
    assert "pinned" in make_worker(cfg, http).run_once()
    assert http.log == []
    with pytest.raises(w.ConfigError):
        w.load_config(write_cfg(ws, engine_sha256=None))
    lane = ws.root / "worktrees" / "lane1" / "melee.exe"
    with pytest.raises(w.ConfigError, match="lane build"):
        w.load_config(write_cfg(ws, engine_exe=lane.as_posix()))
    with pytest.raises(w.ConfigError, match="lane build"):
        w.load_config(write_cfg(ws, engine_exe=(ws.root / "_build" / "agents" / "x" / "melee.exe").as_posix()))
    with pytest.raises(w.ConfigError, match="https"):
        w.load_config(write_cfg(ws, site="http://bracket.example"))


def test_engine_replaced_after_the_claim_hands_the_job_back(ws, cfg):
    http = FakeHttp([dict(JOB)])
    wk = make_worker(cfg, http)
    real_replay = http.replay

    def replay_then_swap(m, dest):
        real_replay(m, dest)
        ws.exe.write_bytes(b"swapped mid-job")
    http.replay = replay_then_swap
    wk.run_once()
    assert http.log[-1] == ("fail", {"moment": 17, "reason": "paused"})


# ---- the clip check -----------------------------------------------------------------------------------------------

def probe(**over):
    d = json.loads(GOOD_PROBE)
    d["streams"][0].update({k: v for k, v in over.items() if k != "duration" and k != "audio"})
    if "duration" in over:
        d["format"]["duration"] = over["duration"]
    if over.get("audio") is False:
        d["streams"] = d["streams"][:1]
    return json.dumps(d)


def test_a_quiet_or_wrong_clip_is_not_uploaded(cfg):
    assert w.parse_probe(GOOD_PROBE)[0]
    assert not w.parse_probe(probe(width=1920, height=1080))[0]
    assert not w.parse_probe(probe(codec_name="hevc"))[0]
    assert not w.parse_probe(probe(r_frame_rate="30/1"))[0]
    assert not w.parse_probe(probe(audio=False))[0]
    assert not w.parse_probe(probe(duration="8.5"))[0]
    assert w.parse_max_volume("max_volume: -60.0 dB") == -60.0
    assert w.parse_max_volume("max_volume: -inf dB") == float("-inf")
    assert w.parse_max_volume("nothing") is None
    assert not w.check_clip("ffprobe", "ffmpeg", Path("x.mp4"), FakeRun(max_db="-60.0"))[0]
    assert not w.check_clip("ffprobe", "ffmpeg", Path("x.mp4"), FakeRun(max_db="-inf"))[0]
    assert w.check_clip("ffprobe", "ffmpeg", Path("x.mp4"), FakeRun())[0]
    for run in (FakeRun(max_db="-60.0"), FakeRun(probe=probe(width=1920, height=1080))):
        http = FakeHttp([dict(JOB)])
        make_worker(cfg, http, run=run).run_once()
        assert "upload" not in http.kinds() and http.kinds()[-1] == "fail"


# ---- local files, leases, uploads ---------------------------------------------------------------------------------

def outcomes():
    return {
        "ok": dict(),
        "not_exact": dict(popen=FakePopen(rc=4)),
        "quiet": dict(run=FakeRun(max_db="-80")),
        "dup": dict(http=FakeHttp([dict(JOB)], upload={"moment": 17, "state": "ready", "duplicate": True})),
        "lease409": dict(http=FakeHttp([dict(JOB)], upload=w.ApiError(409, "lease"))),
        "replay404": dict(http=FakeHttp([dict(JOB)], replay=w.ApiError(404))),
        "upload500": dict(http=FakeHttp([dict(JOB)], upload=w.ApiError(500))),
    }


@pytest.mark.parametrize("name", list(outcomes()))
def test_local_files_are_deleted_after_every_outcome(cfg, name):
    o = outcomes()[name]
    http = o.get("http") or FakeHttp([dict(JOB)])
    wk = make_worker(cfg, http, run=o.get("run"), popen=o.get("popen"))
    wk.run_once()
    left = [p.name for p in cfg.work_dir.iterdir() if p.suffix in (".slp", ".mp4")]
    assert left == []
    assert wk.held == set() and wk.lost == set()


def test_a_lost_upload_or_replay_posts_no_fail(cfg):
    for http in (FakeHttp([dict(JOB)], upload=w.ApiError(409, "lease")), FakeHttp([dict(JOB)], replay=w.ApiError(409))):
        make_worker(cfg, http).run_once()
        assert "fail" not in http.kinds()


def test_a_good_clip_is_uploaded_with_its_sha(cfg):
    http = FakeHttp([dict(JOB)])
    assert make_worker(cfg, http).run_once() == "done"
    assert http.kinds() == ["claim", "replay", "upload"]
    up = http.log[-1][1]
    assert up["sha"] == hashlib.sha256(b"\x00\x00\x00\x18ftypisom fake mp4 body").hexdigest()


def test_claims_advertise_slots_and_caps(ws):
    cfg = w.load_config(write_cfg(ws, slots=2))
    http = FakeHttp()
    wk = make_worker(cfg, http)
    assert wk.advert() == (0, [])  # before any GPU check: nothing advertised
    assert wk.run_once() == "idle"
    assert http.log[0] == ("claim", {"engine": cfg.engine_sha256[:12], "slots": 2, "caps": ["gpu", "nvenc"]})
    http2 = FakeHttp()
    wk2 = make_worker(cfg, http2, run=FakeRun(nvenc=False))
    wk2.run_once()
    wk2.beat()
    assert http2.log == [("heartbeat", {"jobs": [], "engine": cfg.engine_id, "slots": 0, "caps": []})]
    owner_lock(ws)
    wk.run_once()
    wk.beat()
    assert http.log[-1][1]["slots"] == 0 and http.log[-1][1]["caps"] == ["gpu", "nvenc"]


def test_a_lost_lease_kills_the_render_without_a_fail(cfg):
    http = FakeHttp([dict(JOB)], hb={"held": [], "lost": [17]})
    holder = {}

    def beat_on_poll(proc):
        holder["w"].beat()  # the heartbeat thread's beat lands while the render runs

    popen = FakePopen(finish_after=10, on_poll=beat_on_poll)
    wk = make_worker(cfg, http, popen=popen)
    holder["w"] = wk
    wk.run_once()
    assert popen.procs[0].killed
    assert "fail" not in http.kinds() and "upload" not in http.kinds()
    assert ("heartbeat", {"jobs": [17], "engine": cfg.engine_id, "slots": 1, "caps": ["gpu", "nvenc"]}) in http.log


def test_heartbeat_errors_do_not_kill_the_worker(cfg):
    class Down(FakeHttp):
        def heartbeat(self, *a):
            raise OSError("network down")
    make_worker(cfg, Down()).beat()


def test_heartbeat_thread_beats_on_its_interval(cfg):
    http = FakeHttp()
    wk = make_worker(cfg, http)
    stop = threading.Event()
    t = threading.Thread(target=w.heartbeat_loop, args=(wk, stop, 0.01))
    t.start()
    import time
    time.sleep(0.1)
    stop.set()
    t.join(2)
    assert http.kinds().count("heartbeat") >= 2


def test_bad_jobs_are_refused(cfg):
    for bad in ({"moment": 9, "from": 10, "to": 5}, {"moment": 9, "from": 0, "to": 600},
                {"moment": 9, "from": -200, "to": 5}, {"moment": "9", "from": 0, "to": 5}):
        http = FakeHttp([bad])
        make_worker(cfg, http).run_once()
        assert "replay" not in http.kinds()


def test_a_hung_render_is_killed(cfg):
    t = iter(range(0, 10000, 100))
    p = FakeProc(["x", "--out", str(cfg.work_dir / "never.mp4")], finish_after=10 ** 6, write=False)
    res = w.render(["x"], {}, lambda: None, popen=lambda *a, **k: p, kill=fake_kill, clock=lambda: next(t),
                   sleep=lambda s: None, timeout=500)
    assert res == "error" and p.killed


def test_a_missing_engine_binary_is_an_error_not_a_crash(cfg):
    def nope(*a, **k):
        raise FileNotFoundError("melee.exe")
    assert w.render(["x"], {}, lambda: None, popen=nope) == "error"


# ---- a real NVENC file through the real check (synthetic test pattern; no game) ----------------------------------

def nvenc_here():
    return shutil.which("ffmpeg") and shutil.which("ffprobe") and w.gpu_ready()[0]


@pytest.mark.skipif(not nvenc_here(), reason="needs an NVIDIA GPU and ffmpeg with h264_nvenc")
@pytest.mark.parametrize("quiet", [False, True])
def test_fake_renderer_nvenc_end_to_end(cfg, quiet, monkeypatch):
    """The worker's real render() + check_clip on an h264_nvenc file from the fake exe (testsrc + sine)."""
    def popen(cmd, **kw):
        env = dict(kw.pop("env"))
        if quiet:
            env["FAKE_CLIP_QUIET"] = "1"
        return subprocess.Popen([sys.executable, str(HERE / "fake_clip_exe.py")] + cmd[1:], env=env, **kw)

    http = FakeHttp([dict(JOB, **{"from": 1000, "to": 1179})])
    wk = w.Worker(cfg, http, Path(ISO), popen=popen, render_poll=0.05)
    wk.run_once()
    if quiet:
        assert "upload" not in http.kinds() and http.kinds()[-1] == "fail"
    else:
        assert http.kinds() == ["claim", "replay", "upload"], http.log
        assert http.log[-1][1]["len"] > 1000


# ---- review fixes -------------------------------------------------------------------------------------------------

def test_a_replay_the_site_lacks_is_failed_not_left_to_expire(cfg):
    http = FakeHttp([dict(JOB)], replay=w.ApiError(404))
    make_worker(cfg, http).run_once()
    assert http.log[-1] == ("fail", {"moment": 17, "reason": "error"})


def test_a_local_error_never_strands_a_lease(ws):
    cfg = w.load_config(write_cfg(ws, slots=2))
    jobs = [dict(JOB), dict(JOB, moment=18)]
    http = FakeHttp(jobs)

    def boom(*a, **k):
        raise PermissionError("log file locked")
    wk = make_worker(cfg, http, popen=boom)
    wk.render_poll = 0
    real = w.render
    try:
        w.render = lambda *a, **k: (_ for _ in ()).throw(PermissionError("locked"))
        wk.run_once()
    finally:
        w.render = real
    assert wk.held == set()
    assert ("fail", {"moment": 17, "reason": "error"}) in http.log
    assert ("fail", {"moment": 18, "reason": "error"}) in http.log


def test_owner_playing_between_jobs_hands_the_next_back_untouched(ws):
    cfg = w.load_config(write_cfg(ws, slots=2))
    http = FakeHttp([dict(JOB), dict(JOB, moment=18)])
    wk = make_worker(cfg, http)
    real = http.upload

    def upload_then_owner(*a):
        owner_lock(ws)
        return real(*a)
    http.upload = upload_then_owner
    wk.run_once()
    assert http.kinds() == ["claim", "replay", "upload", "fail"]
    assert http.log[-1] == ("fail", {"moment": 18, "reason": "paused"})


def test_killed_render_partials_are_deleted(cfg):
    part = cfg.work_dir / ".partial"

    def popen(cmd, **kw):
        part.mkdir(parents=True, exist_ok=True)
        for ext in ("mp4", "wav", "mux"):
            (part / f"17.mp4.{ext}.part").write_bytes(b"x")
        (part / "99.mp4.mp4.part").write_bytes(b"someone else's")
        return FakeProc(cmd, finish_after=10, on_poll=lambda p: setattr(p, "rc", p.rc), rc=0, write=False)

    http = FakeHttp([dict(JOB)], hb={"lost": [17]})
    wk = make_worker(cfg, http, popen=popen)
    wk.held.add(17)
    wk.beat()
    wk.run_once()
    assert sorted(p.name for p in part.iterdir()) == ["99.mp4.mp4.part"]
    assert [p.name for p in w.partials(cfg.work_dir)] == ["99.mp4.mp4.part"]


def test_render_kills_the_exe_when_the_worker_is_interrupted():
    p = FakeProc(["x"], finish_after=10 ** 6, write=False)

    def stop():
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        w.render(["x"], {}, stop, popen=lambda *a, **k: p, kill=fake_kill, sleep=lambda s: None)
    assert p.killed


def test_redirects_are_refused_and_the_key_is_not_carried():
    import urllib.request
    h = w.Http("https://s.example", "cw_" + "0" * 64)
    handler = w._NoRedirect()
    req = urllib.request.Request("https://s.example/v1/clips/claim")
    assert handler.redirect_request(req, None, 302, "Found", {}, "http://evil.example/") is None
    seen = []

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b"{}"
    h2 = w.Http("https://s.example", "cw_" + "1" * 64, opener=lambda r, timeout: seen.append(r) or Resp())
    h2.fail(1, "error")
    assert "Authorization" not in seen[0].headers and seen[0].unredirected_hdrs["Authorization"].startswith("Bearer ")


def test_caps_in_the_config_are_checked(ws):
    for bad in (["GPU", "nvenc"], ["gpu"], ["x"] * 3 + [f"c{i}" for i in range(16)] + ["gpu", "nvenc"]):
        with pytest.raises(w.ConfigError, match="caps"):
            w.load_config(write_cfg(ws, caps=bad))
    assert w.load_config(write_cfg(ws, caps=["gpu", "nvenc", "gpu", "big-vram"])).caps == ("gpu", "nvenc", "big-vram")


def test_a_full_length_window_passes_the_duration_check():
    d = json.loads(GOOD_PROBE)
    d["streams"][0]["duration"] = "8.016667"
    d["format"]["duration"] = "8.064000"  # AAC padding past the video
    assert w.parse_probe(json.dumps(d))[0]
    d["streams"][0]["duration"] = "8.5"
    assert not w.parse_probe(json.dumps(d))[0]
