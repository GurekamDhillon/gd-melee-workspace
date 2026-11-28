"""Discord notify: one REST POST to one owner-only channel, no gateway. A no-op until scratch/.env-discord exists."""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from .config import Config
from .rules import sanitize

API = "https://discord.com/api/v10"
LEVELS = {"info": "", "ok": "[ok] ", "warn": "[warn] ", "error": "[error] ", "action": "[needs you] "}
# Levels that ping the owner (DISCORD_OWNER_ID in the env file): the owner asked for a ping when something needs him
# (Nov 28). Only that one user can be mentioned; everything else stays silent and no other mention is ever parsed.
PING_LEVELS = {"action", "error"}


def read_env(path) -> dict:
    out = {}
    try:
        for ln in open(path, encoding="utf-8"):
            ln = ln.strip()
            if not ln or ln.startswith("#") or "=" not in ln:
                continue
            k, v = ln.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return out


def configured(cfg: Config) -> tuple[str, str] | None:
    env = read_env(cfg.env_discord)
    tok, chan = env.get("DISCORD_BOT_TOKEN", ""), env.get("DISCORD_CHANNEL_ID", "")
    if tok and chan.isdigit():
        return tok, chan
    return None


def post(cfg: Config, text: str, level: str = "info", opener=urllib.request.urlopen) -> dict:
    line = LEVELS.get(level, "") + "GD's Melee: " + sanitize(text)
    creds = configured(cfg)
    if not creds:
        return {"sent": False, "reason": "discord not configured", "text": line}
    tok, chan = creds
    owner = read_env(cfg.env_discord).get("DISCORD_OWNER_ID", "")
    mentions: dict = {"parse": []}
    if level in PING_LEVELS and owner.isdigit():
        line = f"<@{owner}> " + line
        mentions["users"] = [owner]
    body = json.dumps({"content": line, "allowed_mentions": mentions}).encode()
    req = urllib.request.Request(f"{API}/channels/{chan}/messages", data=body, method="POST", headers={
        "Authorization": f"Bot {tok}",
        "Content-Type": "application/json",
        "User-Agent": "DiscordBot (https://github.com, 0.1) gdws-mcp",
    })
    try:
        with opener(req, timeout=10) as r:
            return {"sent": 200 <= r.status < 300, "status": r.status, "text": line}
    except urllib.error.HTTPError as e:
        return {"sent": False, "reason": f"discord HTTP {e.code}", "text": line}
    except (urllib.error.URLError, OSError) as e:
        return {"sent": False, "reason": f"discord unreachable: {type(e).__name__}", "text": line}
