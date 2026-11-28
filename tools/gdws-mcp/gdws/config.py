"""Paths and limits. Everything hangs off one workspace root so the tests can use a fake one.

Environment overrides (all optional):
  GDWS_ROOT          workspace root (default E:/Projects/Melee Workspace)
  GDWS_TEMP_CLAUDE   Claude's temp dir (default %LOCALAPPDATA%/Temp/claude)
  GDWS_BASH          Git Bash (default C:/Program Files/Git/bin/bash.exe; never WSL's System32 bash)
  GDWS_MAX_GAMES     concurrent melee processes allowed for agent runs (default 3)
  GDWS_DRIVES        drives disk() reports (default C:,D:,E:)
  GDWS_LIVE_SESSIONS comma list of Claude session ids the janitor must keep
"""
from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_ROOT = "E:/Projects/Melee Workspace"
LANE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,40}$")


def _default_temp_claude() -> Path:
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(local) / "Temp" / "claude"


def _default_bash() -> str:
    for p in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe"):
        if os.path.exists(p):
            return p
    return shutil.which("bash") or "bash"


@dataclass
class Config:
    root: Path
    temp_claude: Path
    bash: str = "bash"
    max_games: int = 3
    jobs: int = 8                    # pc-memory-limits: cargo -j 8
    disk_warn_gb: float = 25.0       # event threshold
    disk_stop_gb: float = 20.0       # agent-disk-hygiene: stop under 20 GB free
    drives: list[str] = field(default_factory=lambda: ["C:", "D:", "E:"])
    janitor_days: int = 7
    live_sessions: list[str] = field(default_factory=list)
    python: str = ""                 # interpreter for background jobs (default: the running one)

    # state (git-ignored: /scratch/ is ignored in the workspace repo)
    @property
    def state(self) -> Path: return self.root / "scratch" / "gdws"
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
    def env_discord(self) -> Path: return self.root / "scratch" / ".env-discord"

    # scripts wrapped
    @property
    def buildlock(self) -> Path: return self.root / "scratch" / "buildlock.sh"
    @property
    def owner_play_sh(self) -> Path: return self.root / "scratch" / "owner-play.sh"
    @property
    def upstream_news(self) -> Path: return self.root / "scratch" / "slippi-upstream" / "NEW-GAMEPLAY.txt"
    @property
    def lock_dir(self) -> Path: return self.root / "scratch"

    # the game repo and its lanes
    @property
    def game_repo(self) -> Path: return self.root / "melee"
    @property
    def worktrees(self) -> Path: return self.root / "worktrees"
    @property
    def agents_dir(self) -> Path: return self.root / "_build" / "agents"

    def lane_dir(self, lane: str) -> Path: return self.agents_dir / check_lane(lane)
    def lane_target(self, lane: str) -> Path: return self.lane_dir(lane) / "target"
    def lane_bin(self, lane: str) -> Path: return self.lane_dir(lane) / "bin" / "melee.exe"
    def lane_worktree(self, lane: str) -> Path: return self.worktrees / check_lane(lane)


def check_lane(name: str) -> str:
    if not isinstance(name, str) or not LANE_RE.match(name):
        raise ValueError(f"bad lane name {name!r}: lowercase letters, digits, '.', '_', '-' (max 41)")
    return name


def load(root: str | os.PathLike | None = None) -> Config:
    env = os.environ
    r = Path(root or env.get("GDWS_ROOT") or DEFAULT_ROOT)
    drives = [d.strip() for d in env.get("GDWS_DRIVES", "C:,D:,E:").split(",") if d.strip()]
    live = [s.strip() for s in env.get("GDWS_LIVE_SESSIONS", "").split(",") if s.strip()]
    if env.get("CLAUDE_SESSION_ID"):
        live.append(env["CLAUDE_SESSION_ID"])
    return Config(
        root=r,
        temp_claude=Path(env.get("GDWS_TEMP_CLAUDE") or _default_temp_claude()),
        bash=env.get("GDWS_BASH") or _default_bash(),
        max_games=int(env.get("GDWS_MAX_GAMES", "3")),
        drives=drives,
        live_sessions=live,
    )
