"""Owner replies from Discord: polls the private alert channel and appends each of the owner's messages to
scratch/gdws/events.jsonl as kind "owner_reply" (level "action"), so a Claude session watching the log wakes on it.

  python tools/gdws-mcp/listener.py            loop forever (default every 30 s)
  python tools/gdws-mcp/listener.py --once     one poll
Only DISCORD_OWNER_ID's messages count. The text is visible to the bot only with the Message Content intent turned on
(Developer Portal > Bot), or when the owner @mentions the bot; otherwise the event says the text was hidden.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gdws.config import load  # noqa: E402
import json  # noqa: E402
from gdws.discord import owner_messages, owner_reaction  # noqa: E402
from gdws.store import EventLog  # noqa: E402


def poll(cfg, events: EventLog) -> int:
    state = cfg.state / "discord_last_id"
    after = state.read_text().strip() if state.exists() else None
    msgs, newest = owner_messages(cfg, after)
    for m in msgs:
        text = m["text"] if not m["hidden"] else "(message text hidden from the bot: turn on the Message Content intent, or @mention the bot)"
        events.append("owner_reply", text, level="action", discord_id=m["id"], reply_to=m["reply_to"], hidden=m["hidden"])
    qf = cfg.state / "questions.json"
    try:
        qs = json.loads(qf.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        qs = {}
    done = []
    for qid, q in qs.items():
        e = owner_reaction(cfg, qid, q["emojis"])
        if e:
            opt = q["options"][q["emojis"].index(e)]
            events.append("owner_answer", f"{opt}: {q['question']}", level="action", question_id=qid, emoji=e, option=opt)
            done.append(qid)
    if done:
        for qid in done:
            qs.pop(qid, None)
        qf.write_text(json.dumps(qs, ensure_ascii=False, indent=1), encoding="utf-8")
    if newest and newest != after:
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(newest)
    return len(msgs)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--interval", type=float, default=30.0)
    a = ap.parse_args()
    cfg = load()
    events = EventLog(cfg)
    while True:
        poll(cfg, events)
        if a.once:
            return 0
        time.sleep(a.interval)


if __name__ == "__main__":
    raise SystemExit(main())
