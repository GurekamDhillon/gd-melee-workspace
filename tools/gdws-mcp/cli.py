"""Command-line access to the same tools (scripts, the watcher's background jobs, quick checks).

  python tools/gdws-mcp/cli.py <tool> ['<json args>']        e.g.  cli.py disk    cli.py janitor '{"dry_run": true}'
  python tools/gdws-mcp/cli.py review '{"target": "port/waitbox", "kind": "code", "focus": ""}'   (also review_status/review_result '{"id": ...}')
  python tools/gdws-mcp/cli.py job <lane> <job> <tool> '<json args>'   (internal: a background job started by wait=false)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gdws.config import load  # noqa: E402
from gdws.core import Refused, Workspace  # noqa: E402

TOOLS = ("build", "run_game", "owner_play", "lanes", "lane_open", "lane_close", "disk", "janitor", "merge",
         "events", "notify", "ask", "queue_add", "queue_claim", "queue_update", "queue_status", "machines", "heartbeat",
         "review", "review_status", "review_result", "review_work", "review_run")


def call(ws: Workspace, tool: str, args: dict) -> dict:
    if tool not in TOOLS:
        raise SystemExit(f"unknown tool {tool}; one of {', '.join(TOOLS)}")
    return getattr(ws, tool)(**args)


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    ws = Workspace(load())
    if argv[0] == "job":
        lane, job, tool, payload = argv[1], argv[2], argv[3], json.loads(argv[4])
        try:
            res = call(ws, tool, payload)
        except Exception as e:  # noqa: BLE001 - a job always reports
            res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        print(json.dumps(res, indent=2))
        ws.finish_job(lane, job, res)
        return 0 if res.get("ok") else 1
    args = json.loads(argv[1]) if len(argv) > 1 else {}
    try:
        res = call(ws, argv[0], args)
    except Refused as e:
        print(json.dumps({"refused": str(e)}, indent=2))
        return 3
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
