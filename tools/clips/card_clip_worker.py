#!/usr/bin/env python3
"""Card clip render worker: claims moment-card clip jobs from the site, renders them on the GPU, uploads them.

One loop: claim (advertising `slots` and `caps`) -> fetch the game's .slp -> `melee.exe clip --from F --to T`
(headless wgpu on the NVIDIA GPU, encoded by h264_nvenc; the exe has no software fallback) -> check the mp4 ->
PUT it with its SHA-256, or POST /fail with a reason. A heartbeat thread renews the leases every 30 s; a lease
the server says is lost kills that render and nothing more is sent for it.

House rules it keeps:
- GPU + NVENC only: no claim unless `nvidia-smi -L` lists a GPU and `ffmpeg -encoders` lists h264_nvenc.
- The engine is the pinned exe named in the config, checked by SHA-256 before every render; never a lane build.
- Below-normal priority (the worker and every child). While the owner plays (scratch/.light-run.lock/owner
  reads `owner-play`, or the lock dir exists and `owner` cannot be read) it claims nothing, and a running render
  is killed and the job handed back as `paused`.
- Every exe run gets MELEE_VOLUME=3, MELEE_PAD_IGNORE_ADAPTER=1, MELEE_WINDOW_TITLE and MELEE_OWNER_PLAY_LOCK.
  (The clip's audio is the engine's capture of the mix, which the master volume does not scale; check_clip's
  level check proves it on every clip.)
- The vanilla ISO path comes from the workspace .env (GW_ISO_VANILLA); it is only ever passed to the local exe,
  never sent to the site and never written to a log (the render log is scrubbed of it).
- The worker key is read from `key_file`; it is never printed or logged.

Stdlib only (Python 3.11+, tomllib). Usage:
    pythonw tools/clips/card_clip_worker.py --config scratch/clips/worker.toml          # the worker
    python  tools/clips/card_clip_worker.py --config scratch/clips/worker.toml --check  # preflight, no network
    python  tools/clips/card_clip_worker.py --config ... --render-local GAME.slp --from F --to T --out OUT.mp4
"""
from __future__ import annotations

import argparse
import ctypes
import dataclasses
import hashlib
import json
import logging
import logging.handlers
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Iterable

log = logging.getLogger("clip-worker")

BELOW_NORMAL_PRIORITY_CLASS = 0x4000
CREATE_NO_WINDOW = 0x08000000
NEEDS = ("gpu", "nvenc")
MAX_SPAN = 480  # frames (8 s); the server caps the window there too
RENDER_TIMEOUT = 600.0  # seconds of wall time before a render counts as hung
MIN_FREE_BYTES = 20 << 30  # disk hygiene: claim nothing under 20 GB free
QUIET_DB = -40.0
MAX_VIDEO_SECS = (MAX_SPAN + 1) / 60 + 0.05  # 481 frames at 60 fps, plus rounding  # a clip whose loudest sample is below this is treated as silent

# melee clip exit codes (rust/melee/src/clip.rs): 0 ok, 3 nothing (auto only), 4 not exact, 5 encoder stall, 6 CPU game
EXIT_REASONS = {0: "ok", 4: "not_exact", 5: "encoder"}


# ---- config -------------------------------------------------------------------------------------------------------

@dataclasses.dataclass
class Config:
    site: str
    name: str
    key_file: Path
    engine_exe: Path
    engine_sha256: str
    workspace: Path
    work_dir: Path
    engine_build: str = ""
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    poll_secs: float = 60.0
    slots: int = 1
    caps: tuple[str, ...] = NEEDS

    @property
    def engine_id(self) -> str:
        return self.engine_sha256[:12]

    @property
    def lock_owner(self) -> Path:
        return self.workspace / "scratch" / ".light-run.lock" / "owner"


class ConfigError(Exception):
    pass


def _under(p: Path, root: Path) -> bool:
    try:
        p.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def load_config(path: str | os.PathLike) -> Config:
    path = Path(path)
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    for k in ("site", "name", "key_file", "engine_exe", "workspace", "work_dir"):
        if not raw.get(k):
            raise ConfigError(f"{path}: `{k}` is required")
    sha = str(raw.get("engine_sha256", "")).strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise ConfigError(f"{path}: `engine_sha256` (64 hex digits) is required: the engine is pinned by hash")
    site = str(raw["site"]).rstrip("/")
    if not (site.startswith("https://") or re.match(r"http://(127\.0\.0\.1|localhost)(:\d+)?$", site)):
        raise ConfigError(f"{path}: `site` must be https:// (plain http only for localhost)")
    ws = Path(raw["workspace"])
    exe = Path(raw["engine_exe"])
    for lane in (ws / "worktrees", ws / "_build" / "agents"):
        if _under(exe, lane):
            raise ConfigError(f"{path}: `engine_exe` is a lane build ({lane.name}/): pin an owner/candidate build")
    slots = int(raw.get("slots", 1))
    if not 1 <= slots <= 8:
        raise ConfigError(f"{path}: `slots` must be 1..8")
    caps = tuple(dict.fromkeys(str(c) for c in raw.get("caps", NEEDS)))
    if len(caps) > 16 or not all(re.fullmatch(r"[a-z0-9_-]{1,32}", c) for c in caps) or not set(NEEDS) <= set(caps):
        raise ConfigError(f"{path}: `caps`: at most 16 names of a-z 0-9 _ -, including gpu and nvenc")
    return Config(
        site=site, name=str(raw["name"]), key_file=Path(raw["key_file"]), engine_exe=exe, engine_sha256=sha,
        workspace=ws, work_dir=Path(raw["work_dir"]), engine_build=str(raw.get("engine_build", "")),
        ffmpeg=str(raw.get("ffmpeg", "ffmpeg")), ffprobe=str(raw.get("ffprobe", "ffprobe")),
        poll_secs=float(raw.get("poll_secs", 60)), slots=slots, caps=caps,
    )


def file_sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def engine_ok(cfg: Config) -> tuple[bool, str]:
    if not cfg.engine_exe.is_file():
        return False, f"engine exe missing: {cfg.engine_exe}"
    got = file_sha256(cfg.engine_exe)
    if got != cfg.engine_sha256:
        return False, f"engine exe sha256 {got[:12]} is not the pinned {cfg.engine_id}: refusing to render"
    return True, "engine ok"


def iso_path(workspace: Path) -> Path:
    """GW_ISO_VANILLA from <workspace>/.env (`X=v`, `export X=v`, quoted or not)."""
    env = Path(workspace) / ".env"
    for line in env.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"\s*(?:export\s+)?GW_ISO_VANILLA\s*=\s*(.*)$", line)
        if m:
            v = m.group(1).strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            if v:
                return Path(v)
    raise ConfigError("GW_ISO_VANILLA is not set in the workspace .env")


def read_key(key_file: Path) -> str:
    key = Path(key_file).read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"cw_[0-9a-f]{64}", key):
        raise ConfigError(f"{key_file}: not a clip worker key (cw_ + 64 hex)")
    return key


# ---- machine state ------------------------------------------------------------------------------------------------

def owner_playing(workspace: Path) -> bool:
    """The owner is playing: the light-run lock dir exists and its `owner` reads owner-play, or cannot be read."""
    d = Path(workspace) / "scratch" / ".light-run.lock"
    if not d.exists():
        return False
    try:
        return (d / "owner").read_text(encoding="utf-8", errors="replace").strip() == "owner-play"
    except OSError:
        return True


def gpu_ready(run=subprocess.run, ffmpeg: str = "ffmpeg") -> tuple[bool, str]:
    """An NVIDIA GPU (`nvidia-smi -L`) and the h264_nvenc encoder in this ffmpeg. No fallback when either is missing."""
    flags = CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        smi = run(["nvidia-smi", "-L"], capture_output=True, text=True, timeout=30, creationflags=flags)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"nvidia-smi: {e}"
    if smi.returncode != 0 or not re.search(r"^GPU \d+:", smi.stdout or "", re.M):
        return False, "no NVIDIA GPU (nvidia-smi -L lists none)"
    try:
        enc = run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=30, creationflags=flags)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"ffmpeg: {e}"
    if enc.returncode != 0 or not re.search(r"\sh264_nvenc\s", enc.stdout or ""):
        return False, "ffmpeg lists no h264_nvenc encoder"
    return True, "gpu and nvenc ready"


def disk_ok(path: Path) -> bool:
    path.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(path).free >= MIN_FREE_BYTES


# ---- the render ---------------------------------------------------------------------------------------------------

def valid_job(job: dict) -> bool:
    try:
        m, f, t = job["moment"], job["from"], job["to"]
    except (KeyError, TypeError):
        return False
    return (all(isinstance(x, int) and not isinstance(x, bool) for x in (m, f, t))
            and m > 0 and f >= -123 and f < t and t - f <= MAX_SPAN)


def clip_command(cfg: Config, iso: Path, replay: Path, job: dict, out: Path) -> list[str]:
    return [
        str(cfg.engine_exe), "clip", "--iso", str(iso), "--replay", str(replay),
        "--from", str(job["from"]), "--to", str(job["to"]),
        "--size", "1280x720", "--fps", "60", "--codec", "h264", "--music", "off",
        "--out", str(out),
    ]


def clip_env(base: dict, cfg: Config, job: dict) -> dict:
    env = dict(base)
    env["MELEE_VOLUME"] = "3"
    env["MELEE_PAD_IGNORE_ADAPTER"] = "1"
    env["MELEE_WINDOW_TITLE"] = f"clip-worker {cfg.engine_build or cfg.engine_id} moment {job['moment']}"
    env["MELEE_OWNER_PLAY_LOCK"] = str(cfg.lock_owner)
    ff = shutil.which(cfg.ffmpeg)
    if ff:
        env["MELEE_FFMPEG"] = ff  # the exe encodes with the same ffmpeg gpu_ready checked
    return env


def kill_tree(proc) -> None:
    """The exe and its ffmpeg children."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True,
                       creationflags=CREATE_NO_WINDOW)
    else:
        proc.kill()
    try:
        proc.wait(timeout=10)
    except Exception:  # noqa: BLE001 - best effort; the reaper is the OS
        pass


def render(cmd: list[str], env: dict, stop: Callable[[], str | None], log_path: Path | None = None, poll: float = 1.0,
           popen=subprocess.Popen, kill=kill_tree, clock=time.monotonic, sleep=time.sleep,
           timeout: float = RENDER_TIMEOUT) -> str:
    """Runs the exe at below-normal priority. Returns ok | not_exact | encoder | error, or whatever `stop()` returned
    (paused / lost) when it asked for the render to end, in which case the process tree is killed."""
    flags = (BELOW_NORMAL_PRIORITY_CLASS | CREATE_NO_WINDOW) if os.name == "nt" else 0
    out = open(log_path, "wb") if log_path else subprocess.DEVNULL
    try:
        proc = popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, creationflags=flags)
    except OSError as e:
        if log_path:
            out.close()
        log.error("render: could not start the engine: %s", e.strerror or type(e).__name__)
        return "error"
    finished = False
    try:
        t0 = clock()
        while True:
            rc = proc.poll()
            if rc is not None:
                finished = True
                return EXIT_REASONS.get(rc, "error")
            why = stop()
            if why:
                kill(proc)
                finished = True
                return why
            if clock() - t0 > timeout:
                log.error("render: no exit after %.0f s; killed", timeout)
                kill(proc)
                finished = True
                return "error"
            sleep(poll)
    finally:
        if not finished:  # an exception or interrupt here: never leave the exe rendering on its own
            kill(proc)
        if log_path:
            out.close()


def partials(work_dir: Path, moment: int | None = None) -> list[Path]:
    """The exe's half-made files (<out dir>/.partial/<out name>.<ext>.part), left behind when a render is killed."""
    d = work_dir / ".partial"
    if not d.is_dir():
        return []
    pat = f"{moment}.mp4.*.part" if moment is not None else "*.part"
    return list(d.glob(pat))


def scrub(path: Path, secret: str) -> None:
    """Drops a string (the ISO path) from a local log file."""
    try:
        data = path.read_bytes()
    except OSError:
        return
    for form in {secret, secret.replace("\\", "/"), secret.replace("/", "\\")}:
        data = data.replace(form.encode("utf-8", "replace"), b"<iso>")
    path.write_bytes(data)


# ---- the clip check -----------------------------------------------------------------------------------------------

def parse_probe(text: str) -> tuple[bool, str]:
    try:
        d = json.loads(text)
    except ValueError:
        return False, "ffprobe output unreadable"
    streams = d.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not v:
        return False, "no video stream"
    if v.get("codec_name") != "h264":
        return False, f"video codec {v.get('codec_name')}, not h264"
    if (v.get("width"), v.get("height")) != (1280, 720):
        return False, f"video {v.get('width')}x{v.get('height')}, not 1280x720"
    if v.get("r_frame_rate") != "60/1":
        return False, f"frame rate {v.get('r_frame_rate')}, not 60/1"
    if not any(s.get("codec_type") == "audio" for s in streams):
        return False, "no audio stream"
    try:
        dur = float(v.get("duration") or d.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        return False, "no duration"
    if not 0.0 < dur <= MAX_VIDEO_SECS:  # the video's own length: AAC padding may run the container a bit longer
        return False, f"duration {dur:.2f} s (want up to 8 s)"
    return True, f"h264 1280x720 60 fps, {dur:.2f} s"


def parse_max_volume(text: str) -> float | None:
    m = re.findall(r"max_volume:\s*(-?inf|-?\d+(?:\.\d+)?)\s*dB", text)
    if not m:
        return None
    return float("-inf") if m[-1].endswith("inf") else float(m[-1])


def check_clip(ffprobe: str, ffmpeg: str, path: Path, run=subprocess.run) -> tuple[bool, str]:
    """h264 1280x720 at 60/1, an audio stream, <= 8.05 s, and audible: the loudest sample above -40 dB (a clip made
    silent by MELEE_VOLUME, or with no sound, is not uploaded)."""
    flags = CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        pr = run([ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                 capture_output=True, text=True, timeout=60, creationflags=flags)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"ffprobe: {type(e).__name__}"
    if pr.returncode != 0:
        return False, "ffprobe failed"
    ok, why = parse_probe(pr.stdout)
    if not ok:
        return ok, why
    try:
        vd = run([ffmpeg, "-hide_banner", "-nostats", "-i", str(path), "-map", "0:a:0", "-af", "volumedetect",
                  "-f", "null", "-"], capture_output=True, text=True, timeout=120, creationflags=flags)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"volumedetect: {type(e).__name__}"
    mx = parse_max_volume((vd.stderr or "") + (vd.stdout or ""))
    if mx is None:
        return False, "volumedetect gave no level"
    if mx <= QUIET_DB:
        return False, f"audio too quiet: max {mx} dB"
    return True, f"{why}, audio max {mx} dB"


# ---- the site -----------------------------------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, status: int, code: str = ""):
        super().__init__(f"HTTP {status} {code}".strip())
        self.status, self.code = status, code


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an error (urllib then raises HTTPError): the key never follows a Location elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Http:
    """The worker API (`Authorization: Bearer cw_…`). The key lives only in this object and is never shown."""

    def __init__(self, site: str, key: str, timeout: float = 60.0, opener=None):
        self.site, self._key, self.timeout = site.rstrip("/"), key, timeout
        self._open = opener or urllib.request.build_opener(_NoRedirect).open

    def __repr__(self) -> str:
        return f"Http({self.site!r}, key=<hidden>)"

    def _req(self, method: str, path: str, body: bytes | None = None, headers: dict | None = None) -> bytes:
        h = {"User-Agent": "card-clip-worker"}
        h.update(headers or {})
        req = urllib.request.Request(self.site + path, data=body, method=method, headers=h)
        req.add_unredirected_header("Authorization", f"Bearer {self._key}")
        try:
            with self._open(req, timeout=self.timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            code = ""
            try:
                code = json.loads(e.read() or b"{}").get("code", "")
            except (ValueError, AttributeError):
                pass
            raise ApiError(e.code, str(code)) from None

    def _json(self, method: str, path: str, obj: dict) -> dict:
        out = self._req(method, path, json.dumps(obj).encode(), {"Content-Type": "application/json"})
        return json.loads(out or b"{}")

    def claim(self, engine: str, slots: int, caps: Iterable[str]) -> list[dict]:
        return self._json("POST", "/v1/clips/claim", {"engine": engine, "slots": slots, "caps": list(caps)}).get("jobs", [])

    def heartbeat(self, jobs: Iterable[int], engine: str, slots: int, caps: Iterable[str]) -> dict:
        return self._json("POST", "/v1/clips/heartbeat",
                          {"jobs": list(jobs), "engine": engine, "slots": slots, "caps": list(caps)})

    def replay(self, moment: int, dest: Path) -> None:
        dest.write_bytes(self._req("GET", f"/v1/clips/{moment}/replay"))

    def upload(self, moment: int, mp4: bytes, sha: str) -> dict:
        out = self._req("PUT", f"/v1/clips/{moment}", mp4, {"Content-Type": "video/mp4", "X-Clip-Sha256": sha})
        return json.loads(out or b"{}")

    def fail(self, moment: int, reason: str) -> dict:
        return self._json("POST", f"/v1/clips/{moment}/fail", {"reason": reason})


# ---- the worker ---------------------------------------------------------------------------------------------------

class Worker:
    """State shared by the claim loop and the heartbeat thread. Hooks (`run`, `popen`, `kill`, `sleep`, `clock`) are
    injectable for tests."""

    def __init__(self, cfg: Config, http, iso: Path, run=subprocess.run, popen=subprocess.Popen, kill=kill_tree,
                 sleep=time.sleep, clock=time.monotonic, render_poll: float = 1.0, environ: dict | None = None):
        self.cfg, self.http, self.iso = cfg, http, iso
        self.run, self.popen, self.kill, self.sleep, self.clock = run, popen, kill, sleep, clock
        self.render_poll = render_poll
        self.environ = dict(os.environ if environ is None else environ)
        self.lock = threading.Lock()
        self.held: set[int] = set()
        self.lost: set[int] = set()
        self.gpu = False
        self.paused = False

    # what this machine advertises right now
    def advert(self) -> tuple[int, list[str]]:
        if not self.gpu:
            return 0, []
        return (0 if self.paused else self.cfg.slots), list(self.cfg.caps)

    def beat(self) -> None:
        """One heartbeat: renews the held leases; ids the server calls lost are marked so their renders stop."""
        with self.lock:
            jobs = sorted(self.held)
        slots, caps = self.advert()
        try:
            r = self.http.heartbeat(jobs, self.cfg.engine_id, slots, caps)
        except Exception as e:  # noqa: BLE001 - a missed beat is retried in 30 s; the lease covers 120 s
            log.warning("heartbeat failed: %s", e)
            return
        lost = {int(m) for m in r.get("lost", [])}
        if lost:
            log.warning("leases lost: %s", sorted(lost))
            with self.lock:
                self.lost |= lost & self.held

    def stop_reason(self, moment: int) -> str | None:
        with self.lock:
            if moment in self.lost:
                return "lost"
        if owner_playing(self.cfg.workspace):
            return "paused"
        return None

    def _fail(self, moment: int, reason: str) -> None:
        try:
            self.http.fail(moment, reason)
        except Exception as e:  # noqa: BLE001 - the lease runs out and the server hands the job on
            log.warning("moment %s: fail(%s) not sent: %s", moment, reason, e)

    def ready(self) -> str | None:
        """Why nothing may be claimed now, or None. Also refreshes what the heartbeat advertises."""
        self.paused = owner_playing(self.cfg.workspace)
        if self.paused:
            return "owner playing"
        self.gpu, why = gpu_ready(self.run, self.cfg.ffmpeg)
        if not self.gpu:
            return why
        ok, why = engine_ok(self.cfg)
        if not ok:
            return why
        if not disk_ok(self.cfg.work_dir):
            return "under 20 GB free on the work disk"
        return None

    def run_once(self) -> str:
        """One claim and its jobs. Returns a short word for the loop: idle | done | <why not ready>."""
        why = self.ready()
        if why:
            return why
        slots, caps = self.advert()
        jobs = self.http.claim(self.cfg.engine_id, slots, caps)
        if not jobs:
            return "idle"
        ids = {j["moment"] for j in jobs if isinstance(j, dict) and isinstance(j.get("moment"), int)}
        with self.lock:
            self.held |= ids
        left = list(jobs)
        try:
            while left:
                self.do_job(left.pop(0))
        finally:
            for job in left:  # only reached when something above raised: hand the rest back, stop renewing them
                m = job.get("moment") if isinstance(job, dict) else None
                if isinstance(m, int):
                    self._fail(m, "paused")
                    with self.lock:
                        self.held.discard(m)
        return "done"

    def do_job(self, job: dict) -> str:
        if not valid_job(job):
            log.error("bad job from the server: %r", job)
            m = job.get("moment") if isinstance(job, dict) else None
            if isinstance(m, int):
                self._fail(m, "error")
                with self.lock:
                    self.held.discard(m)
            return "error"
        m = job["moment"]
        wd = self.cfg.work_dir
        slp, mp4, rlog = wd / f"{m}.slp", wd / f"{m}.mp4", wd / "last-render.log"
        outcome = "error"
        try:
            if self.stop_reason(m) == "paused":
                self._fail(m, "paused")
                outcome = "paused"
            else:
                wd.mkdir(parents=True, exist_ok=True)
                outcome = self._job(job, slp, mp4, rlog)
            return outcome
        except Exception as e:  # noqa: BLE001 - one job's local trouble never strands its lease
            log.error("moment %s: %s: %s", m, type(e).__name__, e)
            self._fail(m, "error")
            return outcome
        finally:
            for p in (slp, mp4, *partials(wd, m)):
                try:
                    p.unlink()
                except FileNotFoundError:
                    pass
                except OSError as e:
                    log.warning("could not delete %s: %s", p.name, e)
            with self.lock:
                self.held.discard(m)
                self.lost.discard(m)
            log.info("moment %s: %s", m, outcome)

    def _job(self, job: dict, slp: Path, mp4: Path, rlog: Path) -> str:
        m = job["moment"]
        try:
            self.http.replay(m, slp)
        except ApiError as e:
            if e.status == 409:
                return "lost"
            # 404: no lease any more (then fail answers a harmless 409) or the site has no .slp for it: count it
            self._fail(m, "error")
            return "error"
        except Exception as e:  # noqa: BLE001
            log.warning("moment %s: replay fetch failed: %s", m, e)
            self._fail(m, "error")
            return "error"
        ok, why = engine_ok(self.cfg)  # the pinned file could have been replaced since the claim
        if not ok:
            log.error(why)
            self._fail(m, "paused")
            return "paused"
        cmd = clip_command(self.cfg, self.iso, slp, job, mp4)
        env = clip_env(self.environ, self.cfg, job)
        t0 = time.monotonic()
        res = render(cmd, env, lambda: self.stop_reason(m), rlog, self.render_poll, self.popen, self.kill,
                     self.clock, self.sleep)
        scrub(rlog, str(self.iso))
        if res == "lost":
            return "lost"
        if res != "ok":
            self._fail(m, res)
            return res
        if not mp4.is_file():
            self._fail(m, "error")
            return "error"
        good, why = check_clip(self.cfg.ffprobe, self.cfg.ffmpeg, mp4, self.run)
        if not good:
            log.error("moment %s: clip check failed: %s", m, why)
            self._fail(m, "encoder" if "audio" not in why else "error")
            return "bad_clip"
        if self.stop_reason(m) == "lost":
            return "lost"
        body = mp4.read_bytes()
        sha = hashlib.sha256(body).hexdigest()
        try:
            r = self.http.upload(m, body, sha)
        except ApiError as e:
            if e.status == 409:
                return "lost"
            log.error("moment %s: upload refused: %s", m, e)
            self._fail(m, "error")
            return "error"
        except Exception as e:  # noqa: BLE001
            log.warning("moment %s: upload failed: %s", m, e)
            self._fail(m, "error")
            return "error"
        log.info("moment %s: uploaded %d bytes in %.1f s (%s)%s", m, len(body), time.monotonic() - t0, why,
                 " duplicate" if r.get("duplicate") else "")
        return "duplicate" if r.get("duplicate") else "uploaded"


def heartbeat_loop(w: Worker, stop: threading.Event, every: float = 30.0) -> None:
    while not stop.wait(every):
        w.beat()


_JOB = None


def kill_children_with_me() -> None:
    """Windows: put this process in a job object that kills every process in it when the worker exits (the scheduled
    task ended, a crash), so a melee.exe or its ffmpeg never renders on alone through owner play. Children join the
    job when they start; the job also holds them below normal priority."""
    global _JOB
    if os.name != "nt":
        return
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("Basic", Basic), ("Io", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.GetCurrentProcess.restype = wintypes.HANDLE
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    job = k.CreateJobObjectW(None, None)
    info = Extended()
    info.Basic.LimitFlags = 0x2000 | 0x20  # KILL_ON_JOB_CLOSE | PRIORITY_CLASS
    info.Basic.PriorityClass = BELOW_NORMAL_PRIORITY_CLASS
    if not job or not k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)) \
            or not k.AssignProcessToJobObject(job, k.GetCurrentProcess()):
        log.warning("job object not set (error %d): a render may outlive a killed worker", ctypes.get_last_error())
        return
    _JOB = job  # held open for the worker's life; closing it (exit) kills the renders


def lower_own_priority() -> None:
    if os.name == "nt":
        k = ctypes.windll.kernel32
        k.SetPriorityClass(k.GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS)
    else:
        try:
            os.nice(10)
        except OSError:
            pass


def setup_logging(work_dir: Path) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.handlers.RotatingFileHandler(work_dir / "worker.log", maxBytes=1 << 20, backupCount=3,
                                              encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    if sys.stderr is not None:  # pythonw has none
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        log.addHandler(sh)
    log.setLevel(logging.INFO)


def loop(w: Worker, stop: threading.Event) -> None:
    last = None
    while not stop.is_set():
        try:
            state = w.run_once()
        except ApiError as e:
            state = f"site: {e}"
        except Exception as e:  # noqa: BLE001 - never die on one bad round; say so once
            state = f"error: {type(e).__name__}: {e}"
        if state != last and state not in ("done",):
            (log.info if state in ("idle", "owner playing") else log.warning)("worker: %s", state)
        last = state
        if state == "done":
            continue
        stop.wait(w.cfg.poll_secs)


def local_render(cfg: Config, replay: Path, frm: int, to: int, out: Path, run=subprocess.run,
                 popen=subprocess.Popen) -> int:
    """One clip on this machine with the worker's exact command, env and check; nothing is sent anywhere."""
    if owner_playing(cfg.workspace):
        print("owner is playing: not rendering")
        return 2
    gpu, why = gpu_ready(run, cfg.ffmpeg)
    if not gpu:
        print(f"no render: {why}")
        return 2
    ok, why = engine_ok(cfg)
    if not ok:
        print(why)
        return 2
    job = {"moment": 1, "from": frm, "to": to}
    if not valid_job(job):
        print("bad window: FROM < TO, FROM >= -123, at most 480 frames")
        return 2
    iso = iso_path(cfg.workspace)
    out.parent.mkdir(parents=True, exist_ok=True)
    rlog = out.with_suffix(".log")
    t0 = time.monotonic()
    res = render(clip_command(cfg, iso, replay, job, out), clip_env(dict(os.environ), cfg, job),
                 lambda: "paused" if owner_playing(cfg.workspace) else None, rlog, popen=popen)
    secs = time.monotonic() - t0
    scrub(rlog, str(iso))
    print(f"render: {res} in {secs:.1f} s (log {rlog})")
    if res != "ok":
        return 1
    good, why = check_clip(cfg.ffprobe, cfg.ffmpeg, out, run)
    print(f"check: {'pass' if good else 'FAIL'}: {why}; {out.stat().st_size} bytes; "
          f"{(to - frm + 1) / secs:.0f} game frames/s")
    return 0 if good else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--check", action="store_true", help="config, engine pin, GPU/NVENC, ISO, key file; no network")
    ap.add_argument("--render-local", metavar="SLP", help="render one clip locally (no site, no upload)")
    ap.add_argument("--from", dest="frm", type=int)
    ap.add_argument("--to", type=int)
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    cfg = load_config(a.config)
    lower_own_priority()
    if a.render_local:
        kill_children_with_me()
        if a.frm is None or a.to is None or not a.out:
            ap.error("--render-local needs --from, --to and --out")
        return local_render(cfg, Path(a.render_local), a.frm, a.to, Path(a.out))
    if a.check:
        bad = 0
        for label, (ok, why) in (("engine", engine_ok(cfg)), ("gpu", gpu_ready(ffmpeg=cfg.ffmpeg))):
            print(f"{label}: {'ok' if ok else 'FAIL'}: {why}")
            bad += not ok
        try:
            print(f"iso: {'ok' if iso_path(cfg.workspace).is_file() else 'FAIL: not a file'}")
        except ConfigError as e:
            print(f"iso: FAIL: {e}"); bad += 1
        try:
            read_key(cfg.key_file); print("key: ok")
        except (OSError, ConfigError) as e:
            print(f"key: FAIL: {type(e).__name__}"); bad += 1
        print(f"owner playing: {owner_playing(cfg.workspace)}")
        return 1 if bad else 0
    setup_logging(cfg.work_dir)
    ok, why = engine_ok(cfg)
    if not ok:
        log.error(why)
        return 1
    iso = iso_path(cfg.workspace)
    if not iso.is_file():
        log.error("the GW_ISO_VANILLA disc is not a file")
        return 1
    kill_children_with_me()
    for p in partials(cfg.work_dir):  # left by a render killed with an earlier worker
        p.unlink(missing_ok=True)
    w = Worker(cfg, Http(cfg.site, read_key(cfg.key_file)), iso)
    stop = threading.Event()
    hb = threading.Thread(target=heartbeat_loop, args=(w, stop), daemon=True, name="heartbeat")
    hb.start()
    log.info("worker %s up: site %s, engine %s, slots %d", cfg.name, cfg.site, cfg.engine_build or cfg.engine_id,
             cfg.slots)
    try:
        loop(w, stop)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
