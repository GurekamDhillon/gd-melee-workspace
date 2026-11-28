"""Discord notify: one REST POST to one owner-only channel, no gateway. A no-op until scratch/.env-discord exists."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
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


def owner_messages(cfg: Config, after: str | None, opener=urllib.request.urlopen) -> tuple[list[dict], str | None]:
    """The owner's new messages in the alert channel, oldest first, after message id `after`.

    Only DISCORD_OWNER_ID's messages count; everyone else's are ignored. The text is empty unless the bot has the
    Message Content intent or the owner @mentions the bot (Discord hides message text from bots otherwise), so an
    empty message is reported with `hidden: True`. Returns (messages, newest id seen) for the caller to save.
    On the first call (no `after`), nothing is returned: only messages after the listener starts count."""
    creds = configured(cfg)
    owner = read_env(cfg.env_discord).get("DISCORD_OWNER_ID", "")
    if not creds or not owner.isdigit():
        return [], after
    tok, chan = creds
    q = f"?limit=50&after={after}" if after else "?limit=1"
    req = urllib.request.Request(f"{API}/channels/{chan}/messages{q}", headers={
        "Authorization": f"Bot {tok}", "User-Agent": "DiscordBot (https://github.com, 0.1) gdws-mcp"})
    try:
        with opener(req, timeout=10) as r:
            msgs = json.loads(r.read())
    except (urllib.error.URLError, OSError, ValueError):
        return [], after
    if not msgs:
        return [], after
    newest = max(msgs, key=lambda m: int(m["id"]))["id"]
    if not after:
        return [], newest
    out = []
    for m in sorted(msgs, key=lambda m: int(m["id"])):
        if m.get("author", {}).get("id") != owner:
            continue
        text = re.sub(r"<@!?\d+>", "", m.get("content") or "").strip()
        ref = (m.get("message_reference") or {}).get("message_id")
        out.append({"id": m["id"], "text": text, "hidden": not text, "reply_to": ref})
    return out, newest


# ask: a question in the alert channel answered by the owner's reaction (tier 1; owner, Nov 28: "just 1 for now").
YES_NO = ["✅", "❌"]                                   # ✅ ❌
NUMBERS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣",
           "6️⃣", "7️⃣", "8️⃣", "9️⃣"]


def _req(tok: str, method: str, path: str, body=None):
    data = None if body is None else json.dumps(body).encode()
    h = {"Authorization": f"Bot {tok}", "User-Agent": "DiscordBot (https://github.com, 0.1) gdws-mcp"}
    if body is not None:
        h["Content-Type"] = "application/json"
    if method == "PUT" and body is None:
        h["Content-Length"] = "0"
    return urllib.request.Request(f"{API}{path}", data=data, method=method, headers=h)


def ask(cfg: Config, question: str, options: list[str] | None = None, opener=urllib.request.urlopen) -> dict:
    """Post a question that pings the owner, with one reaction per option (✅/❌ when no options; 1️⃣.. otherwise,
    the options listed in the message). Returns {sent, id, emojis, options}."""
    creds = configured(cfg)
    if not creds:
        return {"sent": False, "reason": "discord not configured"}
    tok, chan = creds
    owner = read_env(cfg.env_discord).get("DISCORD_OWNER_ID", "")
    opts = [sanitize(o) for o in (options or [])][:len(NUMBERS)]
    emojis = NUMBERS[:len(opts)] if opts else YES_NO
    lines = [LEVELS["action"] + "GD's Melee: " + sanitize(question)]
    lines += [f"{e} {o}" for e, o in zip(emojis, opts)] or ["✅ yes   ❌ no"]
    content = ("<@" + owner + "> " if owner.isdigit() else "") + "\n".join(lines)
    try:
        with opener(_req(tok, "POST", f"/channels/{chan}/messages",
                         {"content": content[:1900], "allowed_mentions": {"parse": [], "users": [owner] if owner.isdigit() else []}}),
                    timeout=10) as r:
            mid = json.loads(r.read())["id"]
        for e in emojis:
            with opener(_req(tok, "PUT", f"/channels/{chan}/messages/{mid}/reactions/{urllib.parse.quote(e)}/@me"), timeout=10):
                pass
    except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
        return {"sent": False, "reason": f"discord: {type(e).__name__}"}
    return {"sent": True, "id": mid, "emojis": emojis, "options": opts or ["yes", "no"]}


def owner_reaction(cfg: Config, msg_id: str, emojis: list[str], opener=urllib.request.urlopen) -> str | None:
    """The first of `emojis` the owner has reacted with on message `msg_id`, or None."""
    creds = configured(cfg)
    owner = read_env(cfg.env_discord).get("DISCORD_OWNER_ID", "")
    if not creds or not owner.isdigit():
        return None
    tok, chan = creds
    for e in emojis:
        try:
            with opener(_req(tok, "GET", f"/channels/{chan}/messages/{msg_id}/reactions/{urllib.parse.quote(e)}?limit=100"),
                        timeout=10) as r:
                if any(u.get("id") == owner for u in json.loads(r.read())):
                    return e
        except (urllib.error.URLError, OSError, ValueError):
            continue
    return None
