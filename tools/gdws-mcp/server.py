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
    "While lanes run, poll events(since=<last seq>) every 20-30 minutes. With a coordinator configured, lanes, the "
    "merge lock, events and notify are shared across machines, and queue_* / machines() reach the shared queue."))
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
async def lane_open(name: str, branch: str | None = None, base: str | None = None) -> dict:
    """Open a lane: a game-repo worktree at worktrees/<name> on `branch` (new branches start from `base`, default the
    machine's default_base: pub/rust-port on the desktop), or adopt an existing worktree of that name. Refuses under
    20 GB free. With a coordinator, the lane is also entered in the shared registry."""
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
async def ask(question: str, options: list[str] | None = None) -> dict:
    """Ask the owner in Discord, answered by tapping a reaction: no options = ✅/❌ yes/no; up to 9 options = 1️⃣..9️⃣.
    Pings the owner. The answer arrives later as an owner_answer event (events tool, or a session watching
    events.jsonl); replies typed in the channel arrive as owner_reply events. Paths/tags are stripped."""
    return await _call(ws.ask, question, options)


@mcp.tool()
async def notify(text: str, level: Literal["info", "ok", "warn", "error", "action"] = "info") -> dict:
    """Post a short status line to the owner's Discord channel. Paths, player codes/tags and user names are stripped.
    A no-op ('discord not configured') until scratch/.env-discord exists."""
    return await _call(ws.notify, text, level)


@mcp.tool()
async def queue_add(kind: str, spec: dict | None = None, needs: list[str] | None = None,
                    weight: Literal["heavy", "light"] = "heavy", note: str = "") -> dict:
    """Put a job on the coordinator's shared queue (all machines). kind names the work (build, run_game, merge, test,
    ...); spec carries its arguments (lane, branch, features: no paths, replays or player data, they are stripped);
    needs lists capabilities a machine must have (windows, linux, iso); weight heavy|light. Needs a coordinator."""
    return await _call(ws.queue_add, kind, spec, needs, weight, note)


@mcp.tool()
async def queue_claim(weight: Literal["heavy", "light"] | None = None) -> dict:
    """Claim the oldest queued job this machine can run (its capabilities, free heavy/light capacity). Atomic: exactly
    one machine gets a job. Returns {"job": null} when nothing fits. Report with queue_update."""
    return await _call(ws.queue_claim, weight)


@mcp.tool()
async def queue_update(job_id: int, state: Literal["progress", "finish", "fail"], note: str = "",
                       result: dict | None = None) -> dict:
    """Report on a job this machine claimed: progress (a short note), finish or fail (with a small result dict).
    A claimed job whose machine stops sending heartbeats goes back on the queue."""
    return await _call(ws.queue_update, job_id, state, note, result)


@mcp.tool()
async def queue_status(state: Literal["queued", "claimed", "done", "failed"] | None = None, limit: int = 50) -> dict:
    """The shared queue: jobs by state, who claimed what, progress notes. Also how many mirror updates this machine
    still holds for the coordinator (outbox_pending)."""
    return await _call(ws.queue_status, state, limit)


@mcp.tool()
async def machines() -> dict:
    """The machines the coordinator knows: last heartbeat, load, free disk, running jobs, capacity, capabilities,
    and the merge lock holder."""
    return await _call(ws.machines)


@mcp.tool()
async def review(target: str, kind: Literal["code", "risky", "plan", "write-plan"], focus: str = "") -> dict:
    """Ask agy (the outside reviewer; runs on the desktop only) for a review or a plan, from any machine. target: a
    branch (diffed against rust-port's merge-base), a range A..B, a file path, or <branch>:<path> (a laptop must push
    its doc and use this form). kind: code (hydrogen-xhigh), risky = netcode/sync/rollback/protocol (hydrogen-xhigh and
    carbon-high, two runs), plan (neon-xhigh, reviews a plan doc), write-plan (carbon-high writes a plan; `focus` is
    the brief, target is a label such as "-"). Returns an id at once; poll review_status(id), read review_result(id),
    or watch events() for 'review_done'. Never put secrets, user.json contents, player tags or disc data in `focus`."""
    return await _call(ws.review, target, kind, focus)


@mcp.tool()
async def review_status(id: str) -> dict:
    """State of an agy review request: queued, running, done, incomplete (a tool was soft-denied: findings may be
    missing), failed. With a coordinator it is visible from every machine."""
    return await _call(ws.review_status, id)


@mcp.tool()
async def review_result(id: str) -> dict:
    """The review text (on the machine that ran it) or, from another machine, the digest: the top of the findings
    (highest severity first) with counts, plus where the full text lives."""
    return await _call(ws.review_result, id)


if __name__ == "__main__":
    mcp.run()  # stdio
