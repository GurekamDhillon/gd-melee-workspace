"""Paths, limits and the machine's platform. Everything hangs off one workspace root so the tests can use a fake one.

A machine is configured by an optional TOML file plus GDWS_* environment variables (the environment wins):

  config file   GDWS_CONFIG, else ~/.config/gdws/config.toml (Linux) or %APPDATA%/gdws/config.toml (Windows)

  key (toml)          env                    default (Windows desktop)
  platform            GDWS_PLATFORM          detected: "windows" or "linux"
  machine             GDWS_MACHINE           the host name (lower case)
  root                GDWS_ROOT              E:/Projects/Melee Workspace     (state lives in <root>/scratch/gdws)
  game_repo           GDWS_GAME_REPO         <root>/melee
  worktrees           GDWS_WORKTREES         <root>/worktrees
  agents_dir          GDWS_AGENTS_DIR        <root>/_build/agents            (private target root per lane)
  replays             GDWS_REPLAYS           <root>/_build/replays           (never deleted)
  state               GDWS_STATE             <root>/scratch/gdws
  lock_dir            GDWS_LOCK_DIR          <root>/scratch                  (.cargo-build.lock* slot dirs)
  lock                GDWS_LOCK              "buildlock.sh" on Windows, "native" on Linux
  build_slots         GDWS_BUILD_SLOTS       1    (native lock only; buildlock.sh reads scratch/.build-slots)
  light_slots         GDWS_LIGHT_SLOTS       2    (native lock only)
  temp_claude         GDWS_TEMP_CLAUDE       %LOCALAPPDATA%/Temp/claude (Windows), /tmp/claude-<uid> (Linux)
  bash                GDWS_BASH              Git Bash on Windows (never WSL's System32 bash), /usr/bin/bash on Linux
  max_games           GDWS_MAX_GAMES         3
  jobs                GDWS_JOBS              8    (cargo -j)
  sccache_dir         GDWS_SCCACHE_DIR       C:/sccache (Windows; NOT on E:, the workspace drive), ~/.cache/sccache (Linux, on the ext4 disk)
  sccache_size        GDWS_SCCACHE_SIZE      60G
  disk_keep_gb        GDWS_DISK_KEEP_GB      60   (lane targets are kept while the workspace drive has more free than this; below it the janitor deletes the oldest first)
  agent_linker        GDWS_AGENT_LINKER      rust-lld on Windows (agent builds only), empty on Linux: the profile-fast link step
  drives              GDWS_DRIVES            C:,D:,E: on Windows; /home,/ on Linux (mount points)
  owner_play          GDWS_OWNER_PLAY        true on Windows, false on Linux (owner play is desktop-only unless opted in)
  default_base        GDWS_DEFAULT_BASE      pub/rust-port   (the laptop: origin/rust-port)
  merge_remote        GDWS_MERGE_REMOTE      pub             (the laptop: origin)
  live_sessions       GDWS_LIVE_SESSIONS     comma list of Claude session ids the janitor must keep
  capabilities        GDWS_CAPABILITIES      windows,iso on Windows; linux on Linux (what coordinator jobs may need)
  agy                 GDWS_AGY               %LOCALAPPDATA%/agy/bin/agy on Windows, `which agy` elsewhere (desktop only)
  review_models       GDWS_REVIEW_MODELS     JSON/table: kind -> [model ids] (gdws/review.py DEFAULT_MODELS; never argon)
  review_base         GDWS_REVIEW_BASE       the branch a review diff starts from (default: default_base)
  review_dir          GDWS_REVIEW_DIR        <root>/_build/agy-reviews
  review_max_runs     GDWS_REVIEW_MAX_RUNS   2    (agy runs at once, machine-wide)
  review_timeout_s    GDWS_REVIEW_TIMEOUT_S  1800
  coordinator_url     GDWS_COORDINATOR_URL   unset: no coordinator, everything stays local
  coordinator_key_file GDWS_COORDINATOR_KEY_FILE  a file holding this machine's key (never put the key in the toml)
                      GDWS_COORDINATOR_KEY   the key itself (for tests and one-off shells)
"""
from __future__ import annotations

import os
import re
import shutil
import socket
import sys
from dataclasses import dataclass, field
from pathlib import Path

try:
    import tomllib
except ImportError:  # pragma: no cover - Python < 3.11: env only
    tomllib = None

DEFAULT_ROOT = "E:/Projects/Melee Workspace"
LANE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,40}$")
PLATFORMS = ("windows", "linux")


def detect_platform() -> str:
    return "windows" if os.name == "nt" else "linux"


def _default_temp_claude(platform: str) -> Path:
    if platform == "windows":
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local) / "Temp" / "claude"
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return Path(os.environ.get("TMPDIR") or "/tmp") / f"claude-{uid}"


def _default_bash(platform: str) -> str:
    if platform == "windows":
        for p in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe"):
            if os.path.exists(p):
                return p
        return shutil.which("bash") or "bash"
    for p in ("/usr/bin/bash", "/bin/bash"):
        if os.path.exists(p):
            return p
    return "bash"


def default_config_file(platform: str) -> Path:
    if platform == "windows":
        return Path(os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")) / "gdws" / "config.toml"
    return Path(os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")) / "gdws" / "config.toml"


@dataclass
class Config:
    root: Path
    temp_claude: Path
    bash: str = "bash"
    max_games: int = 3
    jobs: int = 8                    # pc-memory-limits: cargo -j 8
    disk_warn_gb: float = 25.0       # event threshold
    disk_stop_gb: float = 20.0       # agent-disk-hygiene: stop under 20 GB free
    disk_keep_gb: float = 60.0       # agent-disk-hygiene: keep lane targets above this much free, trim oldest below it
    sccache_dir_path: Path | None = None
    sccache_size: str = "60G"
    agent_linker: str = ""           # linker for agent (profile fast) builds only; "" = the default linker
    drives: list[str] = field(default_factory=lambda: ["C:", "D:", "E:"])
    janitor_days: int = 7
    live_sessions: list[str] = field(default_factory=list)
    python: str = ""                 # interpreter for background jobs (default: the running one)
    platform: str = "windows"
    machine: str = "desktop"
    owner_play: bool | None = None   # None: on for Windows, off for Linux
    lock: str = ""                   # "buildlock.sh" | "native"; "" picks by platform
    build_slots: int = 1
    light_slots: int = 2
    default_base: str = "pub/rust-port"
    merge_remote: str = "pub"
    capabilities: list[str] = field(default_factory=list)
    coordinator_url: str = ""
    coordinator_key: str = ""
    agy_path: str = ""               # "" = detect
    review_models: dict = field(default_factory=dict)    # kind -> [model ids]; {} = review.DEFAULT_MODELS
    review_base_ref: str = ""        # "" = default_base
    review_max_runs: int = 2
    review_timeout_s: int = 1800
    review_dir_path: Path | None = None
    # path overrides (None: derived from root)
    game_repo_dir: Path | None = None
    worktrees_dir: Path | None = None
    agents_root: Path | None = None
    replays_dir: Path | None = None
    state_dir: Path | None = None
    lock_root: Path | None = None

    def __post_init__(self):
        if self.platform not in PLATFORMS:
            raise ValueError(f"platform must be one of {PLATFORMS}, not {self.platform!r}")
        if not self.capabilities:
            self.capabilities = ["windows", "iso"] if self.windows else ["linux"]

    # ------------------------------------------------------------ platform
    @property
    def windows(self) -> bool: return self.platform == "windows"
    @property
    def exe_suffix(self) -> str: return ".exe" if self.windows else ""
    @property
    def owner_play_enabled(self) -> bool:
        return self.windows if self.owner_play is None else bool(self.owner_play)
    @property
    def lock_mode(self) -> str:
        return self.lock or ("buildlock.sh" if self.windows else "native")

    def exe_name(self, stem: str = "melee") -> str: return stem + self.exe_suffix

    # state (git-ignored: /scratch/ is ignored in the workspace repo)
    @property
    def state(self) -> Path: return self.state_dir or (self.root / "scratch" / "gdws")
    @property
    def lanes_file(self) -> Path: return self.state / "lanes.json"
    @property
    def events_file(self) -> Path: return self.state / "events.jsonl"
    @property
    def owner_file(self) -> Path: return self.state / "owner-play.json"
    @property
    def watch_state(self) -> Path: return self.state / "watch-state.json"
    @property
    def watcher_pid(self) -> Path: return self.state / "watcher.pid"
    @property
    def log_file(self) -> Path: return self.state / "gdws.log"
    @property
    def outbox_file(self) -> Path: return self.state / "coord-outbox.jsonl"
    @property
    def env_discord(self) -> Path: return self.root / "scratch" / ".env-discord"

    # scripts wrapped
    @property
    def buildlock(self) -> Path: return self.root / "scratch" / "buildlock.sh"
    @property
    def owner_play_sh(self) -> Path: return self.root / "scratch" / "owner-play.sh"
    @property
    def upstream_news(self) -> Path: return self.root / "scratch" / "slippi-upstream" / "NEW-GAMEPLAY.txt"
    @property
    def review_dir(self) -> Path: return self.review_dir_path or (self.root / "_build" / "agy-reviews")
    @property
    def review_base(self) -> str: return self.review_base_ref or self.default_base
    @property
    def agy_slots(self) -> Path: return self.state / "agy-slots"
    @property
    def lock_dir(self) -> Path: return self.lock_root or (self.root / "scratch")

    # the game repo and its lanes
    @property
    def game_repo(self) -> Path: return self.game_repo_dir or (self.root / "melee")
    @property
    def worktrees(self) -> Path: return self.worktrees_dir or (self.root / "worktrees")
    @property
    def agents_dir(self) -> Path: return self.agents_root or (self.root / "_build" / "agents")
    @property
    def replays(self) -> Path: return self.replays_dir or (self.root / "_build" / "replays")

    def lane_dir(self, lane: str) -> Path: return self.agents_dir / check_lane(lane)
    @property
    def sccache_dir(self) -> Path:
        # sccache lives off the workspace drive: Windows C:/sccache, Linux ~/.cache/sccache (never /mnt/<drive>)
        return self.sccache_dir_path or (Path("C:/sccache") if self.windows else Path.home() / ".cache" / "sccache")

    def cargo_env(self, agent: bool = False) -> dict:
        """sccache for the dependencies (cargo_fast.sh honours these over its own E: default); the faster linker for agent builds only."""
        env = {"SCCACHE_DIR": str(self.sccache_dir), "SCCACHE_CACHE_SIZE": self.sccache_size, "RUSTC_WRAPPER": "sccache"}
        if agent and self.agent_linker and self.windows:
            env["CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER"] = self.agent_linker
        return env

    def lane_target(self, lane: str) -> Path: return self.lane_dir(lane) / "target"
    def lane_bin(self, lane: str) -> Path: return self.lane_dir(lane) / "bin" / self.exe_name()
    def lane_worktree(self, lane: str) -> Path: return self.worktrees / check_lane(lane)


def check_lane(name: str) -> str:
    if not isinstance(name, str) or not LANE_RE.match(name):
        raise ValueError(f"bad lane name {name!r}: lowercase letters, digits, '.', '_', '-' (max 41)")
    return name


def _list(v) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        v = v.split(",")
    return [str(x).strip() for x in v if str(x).strip()]


def _bool(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def read_file(path: Path) -> dict:
    if tomllib is None or not path.is_file():
        return {}
    with open(path, "rb") as f:
        data = tomllib.load(f)
    return data.get("gdws", data)      # either top-level keys or a [gdws] table


def load(root: str | os.PathLike | None = None, env: dict | None = None, platform: str | None = None,
         config_file: str | os.PathLike | None = None) -> Config:
    """Build the Config: defaults for the platform < the config file < GDWS_* env < explicit arguments."""
    env = os.environ if env is None else env
    plat = platform or env.get("GDWS_PLATFORM") or detect_platform()
    if plat not in PLATFORMS:
        raise ValueError(f"GDWS_PLATFORM must be one of {PLATFORMS}")
    cf = Path(config_file or env.get("GDWS_CONFIG") or default_config_file(plat))
    f = read_file(cf)
    if not platform and not env.get("GDWS_PLATFORM") and f.get("platform"):
        plat = str(f["platform"])
        if plat not in PLATFORMS:
            raise ValueError(f"platform in {cf} must be one of {PLATFORMS}")

    def get(key: str, default=None):
        v = env.get("GDWS_" + key.upper())
        if v not in (None, ""):
            return v
        return f.get(key, default)

    def path(key: str) -> Path | None:
        v = get(key)
        return Path(os.path.expanduser(str(v))) if v else None

    r = Path(os.path.expanduser(str(root or get("root") or DEFAULT_ROOT)))
    drives = _list(get("drives")) or (["C:", "D:", "E:"] if plat == "windows" else ["/home", "/"])
    live = _list(get("live_sessions"))
    if env.get("CLAUDE_SESSION_ID"):
        live.append(env["CLAUDE_SESSION_ID"])
    key = env.get("GDWS_COORDINATOR_KEY", "")
    kf = path("coordinator_key_file")
    if not key and kf and kf.is_file():
        key = kf.read_text(encoding="utf-8").strip()
    op = get("owner_play")
    return Config(
        root=r,
        temp_claude=path("temp_claude") or _default_temp_claude(plat),
        bash=str(get("bash") or _default_bash(plat)),
        max_games=int(get("max_games", 3)),
        jobs=int(get("jobs", 8)),
        disk_warn_gb=float(get("disk_warn_gb", 25.0)),
        disk_stop_gb=float(get("disk_stop_gb", 20.0)),
        disk_keep_gb=float(get("disk_keep_gb", 60.0)),
        sccache_dir_path=path("sccache_dir"),
        sccache_size=str(get("sccache_size") or "60G"),
        agent_linker=str(get("agent_linker") if get("agent_linker") is not None else ("rust-lld" if plat == "windows" else "")),
        drives=drives,
        live_sessions=live,
        platform=plat,
        machine=str(get("machine") or socket.gethostname().lower().split(".")[0] or "machine"),
        owner_play=None if op is None else _bool(op),
        lock=str(get("lock") or ""),
        build_slots=int(get("build_slots", 1)),
        light_slots=int(get("light_slots", 2)),
        default_base=str(get("default_base") or "pub/rust-port"),
        merge_remote=str(get("merge_remote") or "pub"),
        capabilities=_list(get("capabilities")),
        coordinator_url=str(get("coordinator_url") or "").rstrip("/"),
        coordinator_key=key,
        game_repo_dir=path("game_repo"),
        worktrees_dir=path("worktrees"),
        agents_root=path("agents_dir"),
        replays_dir=path("replays"),
        state_dir=path("state"),
        lock_root=path("lock_dir"),
        python=str(get("python") or ""),
        agy_path=str(get("agy") or ""),
        review_models=_models(get("review_models")),
        review_base_ref=str(get("review_base") or ""),
        review_max_runs=max(1, min(2, int(get("review_max_runs", 2)))),     # at most 2 agy runs at once, machine-wide
        review_timeout_s=max(60, int(get("review_timeout_s", 1800))),
        review_dir_path=path("review_dir"),
    )


def _models(v) -> dict:
    """review_models: a table (toml) or a JSON string (env). Values are lists of model ids (or one id)."""
    import json
    if isinstance(v, str):
        v = json.loads(v) if v.strip() else {}
    if v and not isinstance(v, dict):
        raise ValueError("review_models must be a table of kind -> model ids")
    out = {}
    for k, ids in (v or {}).items():
        ids = _list(ids)
        for m in ids:
            if "argon" in m.lower():       # Gemini 4 Argon is removed on 2026-11-30: never configurable
                raise ValueError(f"review_models: {m} is never used (Gemini 4 Argon is removed on 2026-11-30)")
            if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$", m):
                raise ValueError(f"review_models: bad model id {m!r}")
        out[str(k)] = ids
    return out


def python_for(cfg: Config) -> str:
    return cfg.python or sys.executable
