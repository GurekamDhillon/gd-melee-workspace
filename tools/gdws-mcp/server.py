"""gdws: the GD's Melee workspace MCP server (stdio). Rules as tools, so agents stop relying on memory.

  python "E:/Projects/Melee Workspace/tools/gdws-mcp/server.py"
See README.md next to this file for each tool and the rule it encodes.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Literal

sys.path.insert(0, str(Path(__file__).resolve().parent))

import anyio  # noqa: E402
from mcp.server.fastmcp import FastMCP  # noqa: E402

from gdws.config import load  # noqa: E402
from gdws.core import Refused, Workspace  # noqa: E402

mcp = FastMCP("gdws", log_level="WARNING", instructions=(
    "GD's Melee workspace rules as tools. Build, run, merge and clean up through these tools, never raw cargo or a "
    "bare melee.exe: they set the private target dir, real-net for owner builds, the agent run env (no input "
    "devices, hidden window, volume 3, titled), loopback-only networking, the build lock and the disk rules. "
    "A refusal names the rule; do not route around it. If a permission gate blocks a step, note it and do the next thing. "
    "While lanes run, poll events(since=<last seq>) every 20-30 minutes."))
ws = Workspace(load())


async def _call(fn, *a, **kw):
    def run():
        try:
            return fn(*a, **kw)
        except Refused as e:
            return {"refused": str(e)}
    return await anyio.to_thread.run_sync(run)


@mcp.tool()
async def build(lane: str, kind: Literal["agent", "owner"] = "agent", features: list[str] | None = None,
                wait: bool = True, profile: Literal["fast", "release", "perf"] | None = None) -> dict:
    """Build the lane's melee exe in its private target dir (_build/agents/<lane>/target), inside buildlock, -j 8,
    at below-normal priority. kind="owner" forces release + --features real-net and fails if the exe still contains
    "wss: needs a build with". Agent builds default to --profile fast. The exe is copied to the lane's fixed path
    (_build/agents/<lane>/bin/melee.exe) that run_game uses. Returns exe path and size. wait=false runs it detached
    and posts a 'lane finished' event."""
    return await _call(ws.build, lane, kind, features, wait, profile)


@mcp.tool()
async def run_game(lane: str, scenario: str, args: list[str] | None = None,
                   net: Literal["none", "loopback"] = "none", env: dict[str, str] | None = None,
                   timeout_s: int = 900, wait: bool = True) -> dict:
    """Run the lane's exe from its fixed path with MELEE_INPUT=n, MELEE_PAD_IGNORE_ADAPTER=1, MELEE_WINDOW_HIDDEN=1,
    MELEE_WINDOW_UNFOCUSED=1, MELEE_VOLUME=3, MELEE_WINDOW_TITLE="<lane> agent: <scenario>", below-normal priority,
    in a fresh run dir. Refuses while the owner plays and above the concurrent-game cap. net="none" refuses any
    address in args/env; net="loopback" allows 127.0.0.1/localhost only. Extra env: MELEE_* keys only (the forced ones
    cannot be overridden). Use MELEE_PAD_SCRIPT for input, never OS keystrokes."""
    return await _call(ws.run_game, lane, scenario, args, net, env, timeout_s, wait)


@mcp.tool()
async def owner_play(action: Literal["start", "status"] = "status", launcher: str | None = None) -> dict:
    """Start one of the owner's play launchers through scratch/owner-play.sh (holds the build locks while he plays and
    idles agents' processes), record start and exit, and post a 'game exited' event when it closes. Start only when
    the owner asks for a game. status reports whether he is playing and who holds the locks."""
    return await _call(ws.owner_play, action, launcher)


@mcp.tool()
async def lanes() -> dict:
    """The lane registry: each lane's worktree, branch, private target dir, fixed exe path, processes, last report."""
    return await _call(ws.lanes)


@mcp.tool()
async def lane_open(name: str, branch: str | None = None, base: str = "pub/rust-port") -> dict:
    """Open a lane: a game-repo worktree at worktrees/<name> on `branch` (new branches start from `base`), or adopt an
    existing worktree of that name. Refuses under 20 GB free."""
    return await _call(ws.lane_open, name, branch, base)


@mcp.tool()
async def lane_close(name: str) -> dict:
    """Close a lane on hand-back: delete its target dir and build output, remove the worktree only when it is clean
    and every commit is on a remote, and report the bytes freed."""
    return await _call(ws.lane_close, name)


@mcp.tool()
async def disk() -> dict:
    """Free space per drive, with the drives under the 25 GB warning line."""
    return await _call(ws.disk)


@mcp.tool()
async def janitor(dry_run: bool = True, older_than_days: int | None = None) -> dict:
    """Propose (dry_run=true) or delete (dry_run=false) build output by rule: closed lanes' dirs, _build/agents/*
    older than N days (default 7) with no live lane, Claude temp sessions older than a day except live ones. Never
    touches replays, _build/replays, _build/dolphin-oracle, _build/dolphin-peer, sccache, disc images,
    scratch/slippiplay, secrets, or anything outside the workspace."""
    return await _call(ws.janitor, dry_run, older_than_days)


@mcp.tool()
async def merge(lane: str, dry_run: bool = False, wait: bool = True) -> dict:
    """Merge a finished lane into rust-port: requires pub/rust-port already merged into the lane (fast-forward only),
    then cargo check -p melee --features real-net, RELEASE=1 gate.sh, the WIP-commit check and the 0x diff review,
    then `git push pub HEAD:rust-port`. Never force-pushes. dry_run runs the checks only."""
    return await _call(ws.merge, lane, dry_run, wait)


@mcp.tool()
async def events(since: str | None = None, limit: int = 200) -> dict:
    """Read the append-only event log (game exited, lane finished/merged, disk low, upstream news). `since` is the
    `next` seq from the previous call, or an ISO time; omitted returns the last 50. Keep the returned `next`."""
    return await _call(ws.events, since, limit)


@mcp.tool()
async def notify(text: str, level: Literal["info", "ok", "warn", "error"] = "info") -> dict:
    """Post a short status line to the owner's Discord channel. Paths, player codes/tags and user names are stripped.
    A no-op ('discord not configured') until scratch/.env-discord exists."""
    return await _call(ws.notify, text, level)


if __name__ == "__main__":
    mcp.run()  # stdio
