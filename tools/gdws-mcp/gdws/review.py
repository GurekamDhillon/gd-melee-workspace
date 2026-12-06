"""agy review: a shared review and plan-writing service (design: docs/review.md).

The pure parts (target parsing, model choice, prompt building, stream extraction, severity counting, soft-denial
detection, the secret filter, the slot pool) come first and are unit tested; `Reviewer` at the bottom does the work for
a Workspace: queueing (locally or on the coordinator), the worker that claims and spawns runs, and the runner that
drives agy.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import unicodedata
from pathlib import Path

from . import rules
from .config import Config
from .store import file_lock, log, now_iso, read_json, write_json

KINDS = ("code", "risky", "plan", "write-plan")
DIFF_KINDS = ("code", "risky")

# kind -> model ids, one agy run each. Config `review_models` overrides entries. The owner asked for the fanciest
# Gemini model for plan writing (carbon-high is the top carbon tier; there is no carbon-xhigh).
DEFAULT_MODELS = {
    # Usage budget (owner, Nov 29): one model per review, top tiers only where it pays.
    "code": ["gemini-4-hydrogen-high"],
    "risky": ["gemini-4-hydrogen-xhigh"],
    "plan": ["gemini-4-neon-high"],
    "write-plan": ["gemini-4-carbon-high"],
}
FORBIDDEN_MODEL_PARTS = ("argon",)      # Gemini 4 Argon is removed on 2026-11-30

# Proven working: a read-only allow list. Never --mode plan, never --dangerously-skip-permissions.
SETTINGS = {"permissions": {"allow": [
    "command(git diff)", "command(git log)", "command(git show)", "command(git status)", "command(git grep)",
    "command(rg)", "command(grep)", "command(regex:git (diff|log|show|status|grep)( .*)?)"]}}
SETTINGS_JSON = json.dumps(SETTINGS, separators=(",", ":"))

PROMPT_DIR = Path(__file__).resolve().parent.parent / "review_prompts"
ID_RE = re.compile(r"^rv(?:-\d{8}-\d{6}-[0-9a-f]{4}|\d{1,9})$")
REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@~^-]{0,119}$")
FILE_EXT_RE = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,5}$")
MAX_DIFF_BYTES = 4 * 1024 * 1024
DIGEST_LINES = 28
DIGEST_CHARS = 5500
LINE_CHARS = 280
SLOT_POLL_S = 5.0
TICK_S = 120.0

SENSITIVE_NAMES = ("user.json",)
SENSITIVE_GLOBS = ["**/user.json", "user.json", "**/.env*", ".env*", "**/*.slp", "**/*.slpz",
                   "**/*.iso", "**/*.gcm", "**/*.ciso", "**/*.gcz", "**/*.rvz", "**/*.wbfs", "**/*.wia",
                   "**/*.nkit", "**/*.dol", "**/*.tgc"]


class ReviewRefused(Exception):
    """The request breaks a rule (bad target, secret in the brief, ...). The message says what to do."""


# ====================================================================== models

def models_for(cfg: Config, kind: str) -> list[str]:
    if kind not in KINDS:
        raise ReviewRefused(f"kind must be one of {', '.join(KINDS)}")
    ids = list((cfg.review_models or {}).get(kind) or DEFAULT_MODELS[kind])
    check_models(ids)
    return ids


def check_models(ids: list[str]) -> None:
    if not ids:
        raise ReviewRefused("no model configured for this kind")
    for m in ids:
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$", m):
            raise ReviewRefused(f"bad model id {m!r}")
        if any(p in m.lower() for p in FORBIDDEN_MODEL_PARTS):
            raise ReviewRefused(f"model {m} is never used (Gemini 4 Argon is removed on 2026-11-30)")


def agy_command(agy: str, prompt: str, model: str, timeout_s: int) -> list[str]:
    """The exact proven command line (no shell; stdout and stderr are redirected by the caller)."""
    check_models([model])
    cmd = [agy, "-p", prompt, "--model", model, "--settings", SETTINGS_JSON, "--output-format", "stream-json",
           "--print-timeout", f"{int(timeout_s)}s"]
    assert "--mode" not in cmd and "--dangerously-skip-permissions" not in cmd
    return cmd


def child_env() -> dict:
    """Variables agy must not inherit: the coordinator key and Discord secrets (None removes a variable)."""
    return {k: None for k in os.environ if k.upper().startswith(("DISCORD_", "GDWS_COORDINATOR", "YOUGAME"))}


def find_agy(cfg: Config) -> str | None:
    cands = [cfg.agy_path] if cfg.agy_path else []
    if cfg.windows:
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        cands.append(str(Path(local) / "agy" / "bin" / "agy.exe"))
    for c in cands:
        if c and Path(c).is_file():
            return c
    w = shutil.which("agy")
    return w


# ====================================================================== targets

def parse_target(target: str, kind: str) -> dict:
    """Classify a target. Returns {form: branch|range|file|branchfile|none, ...}. Raises ReviewRefused."""
    if kind not in KINDS:
        raise ReviewRefused(f"kind must be one of {', '.join(KINDS)}")
    t = (target or "").strip()
    if kind == "write-plan":
        return {"form": "none", "label": re.sub(r"[^A-Za-z0-9._ /:-]", "", t)[:60] or "-"}
    if not t or len(t) > 260 or any(ord(c) < 32 for c in t) or t.startswith("-"):
        raise ReviewRefused("target must be a branch, a range A..B, a file path, or branch:path")
    is_path = bool(re.match(r"^(?:[A-Za-z]:[\\/]|[\\/]|~|\.{1,2}[\\/])", t)) or "\\" in t
    if not is_path and ":" in t:
        branch, _, path = t.partition(":")
        if not REF_RE.match(branch) or ".." in branch:
            raise ReviewRefused("bad branch in branch:path")
        p = path.replace("\\", "/")
        if not p or p.startswith("/") or ".." in p.split("/") or any(ord(c) < 32 for c in p):
            raise ReviewRefused("the path in branch:path must be relative to the repo, with no '..'")
        return {"form": "branchfile", "branch": branch, "path": p}
    if not is_path and ".." in t:
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._/@~^-]*)(\.\.\.?)([A-Za-z0-9][A-Za-z0-9._/@~^-]*)$", t)
        if not m:
            raise ReviewRefused("a range looks like A..B")
        return {"form": "range", "range": t, "a": m.group(1), "b": m.group(3), "dots": m.group(2)}
    if not is_path and not FILE_EXT_RE.search(t.rsplit("/", 1)[-1]):
        if not REF_RE.match(t):
            raise ReviewRefused("not a valid branch name")
        return {"form": "branch", "branch": t}
    return {"form": "file", "path": t}


def sensitive_path(rel: str) -> str | None:
    """Why a path must never go to an outside reviewer, or None."""
    name = rel.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if name in SENSITIVE_NAMES:
        return "user.json"
    if name.startswith(".env"):
        return "secrets file"
    ext = os.path.splitext(name)[1]
    if ext in rules.DISC_EXTS:
        return "disc data"
    if ext in rules.REPLAY_EXTS:
        return "replay file"
    return None


# ====================================================================== privacy filter

_SECRETS = [
    ("coordinator key", re.compile(r"gdws_[A-Za-z0-9_-]{20,}")),
    ("discord secret", re.compile(r"DISCORD_(?:BOT_TOKEN|WEBHOOK_URL)\s*=\s*['\"]?[A-Za-z0-9._:/-]{20,}")),
    ("discord webhook", re.compile(r"discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9._-]{10,}")),
    ("bearer token", re.compile(r"[Bb]earer\s+[A-Za-z0-9._~+/-]{24,}")),
    # the pattern is split so that this file (and a diff of it) does not match itself
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE" + r" KEY-----")),
    ("cloud key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("api key assignment", re.compile(r"(?i)\b(?:api[_-]?key|secret|token|passw(?:or)?d)\b\s*[:=]\s*['\"][A-Za-z0-9/+_.-]{24,}['\"]")),
]
_TAG = re.compile(r"\b[A-Za-z0-9]{1,8}#\d{1,4}\b")


def scan_secrets(text: str) -> str | None:
    """The name of the first secret-looking pattern in text (never its value), or None."""
    for name, rx in _SECRETS:
        if rx.search(text):
            return name
    return None


def clean_focus(text: str, limit: int = 6000) -> str:
    t = (text or "").replace("\r\n", "\n").strip()
    why = scan_secrets(t)
    if why:
        raise ReviewRefused(f"the brief contains what looks like a secret ({why}): remove it, and never paste user.json, keys or tokens")
    t = _TAG.sub("<code>", t)
    t = "".join(c for c in t if c == "\n" or c == "\t" or ord(c) >= 32)
    if len(t) > limit:
        raise ReviewRefused(f"the brief is {len(t)} characters (max {limit}): put it in a file and review that file")
    return t


def ascii_fold(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")


def to_lines(text: str, width: int = LINE_CHARS, max_lines: int = 24) -> list[str]:
    """Text as a list of lines (the coordinator scrubs each string to 300 characters and one line)."""
    out: list[str] = []
    for ln in ascii_fold(text).splitlines():
        out.extend(textwrap.wrap(ln, width, break_long_words=True, break_on_hyphens=False) or [""])
    while out and not out[-1].strip():
        out.pop()
    if len(out) > max_lines:
        raise ReviewRefused(f"the brief is too long to queue ({len(out)} lines, max {max_lines}): put it in a file")
    return out


# ====================================================================== prompts

def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def notes_for(root: Path, repo: Path | None, kind: str) -> list[str]:
    """The project notes agy must read first: only paths that exist (a missing path makes it waste a tool call)."""
    out: list[str] = []

    def add(p: Path):
        if p.is_file() and str(p) not in out:
            out.append(str(p))

    for base in (root, repo):
        if base:
            add(base / "CLAUDE.md")
            add(base / "AGENTS.md")
    add(root / "tools" / "CLAUDE.md")
    if repo:
        add(repo / "docs" / "rust-port" / "STATUS.md")
        notes = repo / "docs" / "rust-port" / "notes"
        if notes.is_dir():
            want = ["snapshots.md", "dolphin-oracle.md", "slippi-codes.md", "nan.md", "int-audit.md", "referee.md",
                    "regress-set.md"] if kind == "risky" else []
            for n in want:
                add(notes / n)
    return out


def build_prompt(kind: str, ctx: dict, prompt_dir: Path = PROMPT_DIR) -> str:
    """ctx: target (display), artifact (path or ''), cwd, root, repo, base, focus, note, run_dir."""
    if kind not in KINDS:
        raise ReviewRefused("bad kind")
    body = _read(prompt_dir / f"{kind}.md")
    common = _read(prompt_dir / "_common.md")
    notes = notes_for(Path(ctx["root"]), Path(ctx["repo"]) if ctx.get("repo") else None, kind)
    notes_dir = ""
    if ctx.get("repo") and (Path(ctx["repo"]) / "docs" / "rust-port" / "notes").is_dir():
        notes_dir = f"\n- the notes folder {Path(ctx['repo']) / 'docs' / 'rust-port' / 'notes'} (list it and read the notes that touch the changed code)"
    subs = {
        "COMMON": common,
        "TARGET": ctx.get("target", ""),
        "ARTIFACT": ctx.get("artifact") or "(none: see the brief)",
        "CWD": str(ctx.get("cwd", "")),
        "ROOT": str(ctx["root"]),
        "BASE": ctx.get("base") or "(none)",
        "NOTES": "\n".join(f"- {n}" for n in notes) + notes_dir if (notes or notes_dir) else "- (none found)",
        "FOCUS": ctx.get("focus") or "(no extra focus)",
        "NOTE": ctx.get("note") or "",
    }
    text = body
    for _ in range(2):      # COMMON itself holds placeholders
        for k, v in subs.items():
            text = text.replace("{{" + k + "}}", v)
    left = re.findall(r"\{\{[A-Z]+\}\}", text)
    if left:
        raise ReviewRefused(f"prompt template has unfilled placeholders: {left}")
    return text.strip() + "\n"


# ====================================================================== results

DENIAL_RE = re.compile(r"auto-denied|permission that headless mode cannot prompt|jetski: no output produced", re.I)
SUMMARY_RE = re.compile(r"SEVERITY-SUMMARY:\s*high\s*=\s*(\d+)\s*,?\s*medium\s*=\s*(\d+)\s*,?\s*low\s*=\s*(\d+)", re.I)
SEV_LINE_RE = re.compile(r"(?im)^[\s>*_`#-]*(?:\*\*|__)?severity(?:\*\*|__)?\s*[:=-]\s*(?:\*\*|__)?\s*(critical|high|medium|low)\b")


def extract_stream(path: Path) -> dict:
    """Read an agy stream-json file. Returns {text, source, status, tool_denied, steps, usage}.

    text: the `result` event's response when it has one, else the text_deltas of the final agent_response step
    concatenated (earlier agent_response steps are the model narrating its tool use). source: "result", "deltas" or
    None. tool_denied: number of tool steps that ended in a permission error."""
    out = {"text": None, "source": None, "status": None, "tool_denied": 0, "steps": 0, "usage": None}
    deltas: dict[int, list[str]] = {}
    try:
        raw = Path(path).read_bytes().decode("utf-8", "replace").lstrip("﻿")
    except FileNotFoundError:
        return out
    resp = None
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        kind = ev.get("event")
        if kind == "result":
            r = ev.get("result") or {}
            out["status"] = r.get("status")
            out["usage"] = r.get("usage")
            if isinstance(r.get("response"), str) and r["response"].strip():
                resp = r["response"]
        elif kind == "step_update":
            s = ev.get("step_update") or {}
            out["steps"] += 1
            if s.get("step_type") == "agent_response" and isinstance(s.get("text_delta"), str):
                deltas.setdefault(int(s.get("step_index", 0)), []).append(s["text_delta"])
            if s.get("step_type") == "tool" and s.get("state") == "ERROR":
                err = ((s.get("tool_info") or {}).get("error") or {})
                if re.search(r"permission|denied", f"{err.get('type', '')} {err.get('message', '')}", re.I):
                    out["tool_denied"] += 1
    if resp is not None:
        out["text"], out["source"] = resp.strip(), "result"
    else:
        for idx in sorted(deltas, reverse=True):
            t = "".join(deltas[idx]).strip()
            if t:
                out["text"], out["source"] = t, "deltas"
                break
    return out


def soft_denied(err_text: str, info: dict, text: str | None = None) -> bool:
    """agy auto-denies a tool that needs a permission the allow list lacks and, in headless mode, carries on or stops
    with a message on stderr. Any such sign marks the review incomplete."""
    if DENIAL_RE.search(err_text or ""):
        return True
    if info.get("tool_denied"):
        return True
    return bool(text and len(text) < 600 and DENIAL_RE.search(text))


def parse_severity(text: str, kind: str = "code") -> dict:
    m = None
    for m in SUMMARY_RE.finditer(text or ""):
        pass
    if m:
        return {"high": int(m.group(1)), "medium": int(m.group(2)), "low": int(m.group(3)), "source": "summary"}
    c = {"high": 0, "medium": 0, "low": 0}
    if kind == "write-plan":
        return {**c, "source": "none"}
    for s in SEV_LINE_RE.findall(text or ""):
        s = s.lower()
        c["high" if s in ("high", "critical") else s] += 1
    return {**c, "source": "lines"}


def digest_lines(sections: list[tuple[str, str]], max_lines: int = DIGEST_LINES, max_chars: int = DIGEST_CHARS) -> list[str]:
    """The top of each run's text as ASCII lines for the coordinator (findings come highest severity first)."""
    per = max(4, max_lines // max(1, len(sections)))
    out: list[str] = []
    used = 0
    for name, text in sections:
        lines = [l for l in to_lines(text, LINE_CHARS, 10 ** 6)]
        lines = [l for i, l in enumerate(lines) if l.strip() or (i and lines[i - 1].strip())]
        head = f"== {ascii_fold(name)}"
        take: list[str] = [head]
        for l in lines:
            if len(take) >= per or used + sum(len(x) for x in take) + len(l) > max_chars:
                take.append("[truncated: the full text is on the machine that ran it]")
                break
            take.append(l if not scan_secrets(l) else "[line removed: it looked like a secret]")
        out.extend(take)
        used += sum(len(x) for x in take)
    return out[:max_lines + len(sections)]


def summary_line(rid: str, kind: str, target: str, state: str, sev: dict) -> str:
    return rules.sanitize(f"review {rid} ({kind}, {target}): {state}, high={sev['high']} medium={sev['medium']} low={sev['low']}")


# ====================================================================== the slot pool

class SlotPool:
    """At most `n` agy runs at once on this machine, across processes: n slot files made under a file lock. A slot
    whose pid is dead, or older than `stale_s`, is taken over."""

    def __init__(self, directory: Path, n: int, alive, stale_s: float, now=time.time):
        self.dir, self.n, self.alive, self.stale_s, self.now = Path(directory), n, alive, stale_s, now

    def try_acquire(self, owner: str, pid: int | None = None) -> int | None:
        pid = pid or os.getpid()
        self.dir.mkdir(parents=True, exist_ok=True)
        with file_lock(self.dir / "pool"):
            for i in range(self.n):
                f = self.dir / f"slot{i}.json"
                cur = read_json(f, None)
                if cur and self.alive(cur.get("pid")) and self.now() - cur.get("at", 0) < self.stale_s:
                    continue
                write_json(f, {"pid": pid, "owner": owner, "at": self.now()})
                return i
        return None

    def release(self, i: int, owner: str) -> None:
        with file_lock(self.dir / "pool"):
            f = self.dir / f"slot{i}.json"
            cur = read_json(f, None)
            if cur and cur.get("owner") == owner:
                f.unlink(missing_ok=True)

    def held(self) -> int:
        n = 0
        for i in range(self.n):
            cur = read_json(self.dir / f"slot{i}.json", None)
            if cur and self.alive(cur.get("pid")) and self.now() - cur.get("at", 0) < self.stale_s:
                n += 1
        return n


# ====================================================================== the service

class Reviewer:
    def __init__(self, ws, sleep=time.sleep, now=time.time):
        self.ws, self.cfg, self.procs = ws, ws.cfg, ws.procs
        self.sleep, self.now = sleep, now
        self.pool = SlotPool(self.cfg.agy_slots, self.cfg.review_max_runs, self.procs.pid_alive,
                             self.cfg.review_timeout_s + 600, now)
        self.poll_s = 2.0
        self.slot_poll_s = SLOT_POLL_S
        self.tick_s = TICK_S

    # ------------------------------------------------------------ small helpers
    @property
    def capable(self) -> bool:
        return "review" in self.cfg.capabilities

    def run_dir(self, rid: str) -> Path:
        if not ID_RE.match(rid or ""):
            raise ReviewRefused(f"bad review id {rid!r}")
        return self.cfg.review_dir / rid

    def _status(self, rid: str) -> dict:
        return read_json(self.run_dir(rid) / "status.json", {})

    def _set(self, rid: str, **kw) -> dict:
        d = self.run_dir(rid)
        with file_lock(d / "status.json"):
            st = read_json(d / "status.json", {})
            st.update(kw)
            write_json(d / "status.json", st)
        return st

    @staticmethod
    def _job_no(rid: str) -> int | None:
        m = re.match(r"^rv(\d+)$", rid)
        return int(m.group(1)) if m else None

    # ------------------------------------------------------------ 1. request
    def request(self, target: str, kind: str, focus: str = "") -> dict:
        info = parse_target(target, kind)
        if kind not in DIFF_KINDS and info["form"] in ("branch", "range"):
            raise ReviewRefused(f"a {kind} review needs a file (a path, or <branch>:<path>), not a branch or range")
        models_for(self.cfg, kind)                  # validates the config now, not an hour later
        try:
            self.ws._disk_guard()
        except Exception as e:  # noqa: BLE001 - core.Refused
            raise ReviewRefused(str(e)) from None
        focus = clean_focus(focus)
        if kind == "write-plan" and not focus:
            raise ReviewRefused("write-plan needs a brief in `focus`")
        coord = self.ws.coord
        if coord:
            if info["form"] == "file" and not self.capable:
                raise ReviewRefused("a bare file path cannot be seen by the desktop that runs agy: commit and push the "
                                    "file, then use target='<branch>:<path>'")
            target = self._queueable_target(target, info)
            try:
                if "review-result" not in coord.call("GET", "/v1/health").get("features", []):
                    raise ReviewRefused("the coordinator has not been updated for agy reviews yet (see coordinator/DEPLOY.md)")
            except ReviewRefused:
                raise
            except Exception:  # noqa: BLE001 - unreachable: handled below with the enqueue
                pass
            spec = {"target": target.strip()[:200], "kind": kind, "focus": to_lines(focus) if focus else [],
                    "requester": self.cfg.machine}
            try:
                r = coord.call("POST", "/v1/jobs", {"kind": "review", "spec": spec, "needs": ["review"], "weight": "light",
                                                    "note": f"{kind} {target.strip()}"[:180]})
                rid = f"rv{int(r['id'])}"
            except Exception as e:  # noqa: BLE001 - CoordError (down or refused) and anything odd
                status = getattr(e, "status", None)
                if status is not None:
                    raise ReviewRefused(f"the coordinator refused the request ({e})"
                                        + (": its limits for review jobs may be older than this client; see DEPLOY.md" if status == 413 else "")) from None
                if not self.capable:
                    raise ReviewRefused("the coordinator is unreachable and this machine cannot run agy: try again later") from None
                log(self.cfg, f"review: coordinator unreachable, running locally ({type(e).__name__})")
            else:
                out = {"id": rid, "state": "queued", "via": "coordinator", "kind": kind, "models": models_for(self.cfg, kind)}
                if self.capable:
                    out["worker"] = self.work()
                return out
        if not find_agy(self.cfg):
            raise ReviewRefused("agy is not installed on this machine (it runs on the desktop only): use a machine with a coordinator")
        rid = f"rv-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
        self._create(rid, {"id": rid, "kind": kind, "target": target.strip()[:200], "focus": focus,
                           "requester": self.cfg.machine, "job": None})
        out = {"id": rid, "state": "queued", "via": "local", "kind": kind, "models": models_for(self.cfg, kind)}
        out["worker"] = self.work()
        return out

    def _queueable_target(self, target: str, info: dict) -> str:
        """The coordinator scrubs absolute paths to <path>: a file target must travel workspace-relative."""
        t = target.strip()
        if info["form"] != "file":
            return t
        p = Path(t).expanduser()
        if p.is_absolute():
            try:
                t = p.resolve().relative_to(self.cfg.root.resolve()).as_posix()
            except (ValueError, OSError):
                raise ReviewRefused("a file target must be inside the workspace (the coordinator never carries absolute paths)") from None
        return t.replace("\\", "/")

    def _create(self, rid: str, req: dict) -> None:
        d = self.run_dir(rid)
        d.mkdir(parents=True, exist_ok=True)
        write_json(d / "request.json", req)
        write_json(d / "status.json", {"id": rid, "state": "queued", "kind": req["kind"], "target": req["target"],
                                       "created": now_iso(), "job": req.get("job")})

    # ------------------------------------------------------------ 2. status / result
    def status(self, rid: str) -> dict:
        d = self.run_dir(rid)
        local = read_json(d / "status.json", None)
        n = self._job_no(rid)
        if n is not None and self.ws.coord:
            try:
                jobs = self.ws.coord.call("GET", "/v1/jobs", query={"limit": 500}).get("jobs", [])
            except Exception as e:  # noqa: BLE001
                if local:
                    return {**local, "note": f"coordinator unreachable ({type(e).__name__}); local view"}
                raise ReviewRefused(f"coordinator unreachable: {e}") from None
            job = next((j for j in jobs if j.get("id") == n and j.get("kind") == "review"), None)
            if job is None:
                return local or {"id": rid, "state": "unknown", "note": "no such review job (older than the newest 500?)"}
            res = job.get("result") or {}
            state = {"queued": "queued", "claimed": "running", "failed": "failed", "cancelled": "cancelled"}.get(
                job["state"]) or (res.get("state") or "done")
            return {"id": rid, "state": state, "kind": (job.get("spec") or {}).get("kind"),
                    "target": (job.get("spec") or {}).get("target"), "machine": job.get("machine"),
                    "progress": job.get("progress"), "high": res.get("high"), "medium": res.get("medium"),
                    "low": res.get("low"), "models": res.get("models"), "result_on": res.get("machine"),
                    "local": local}
        if local is None:
            raise ReviewRefused(f"no review {rid} on this machine" + ("" if self.ws.coord else " (and no coordinator)"))
        return local

    def result(self, rid: str) -> dict:
        d = self.run_dir(rid)
        text = None
        try:
            text = (d / "result.md").read_text(encoding="utf-8")
        except FileNotFoundError:
            pass
        st = self.status(rid)
        if text is not None:
            meta = read_json(d / "result.json", {})
            return {"id": rid, "state": meta.get("state", st.get("state")), "text": text, "path": str(d / "result.md"),
                    "high": meta.get("high"), "medium": meta.get("medium"), "low": meta.get("low")}
        n = self._job_no(rid)
        if n is not None and self.ws.coord:
            jobs = self.ws.coord.call("GET", "/v1/jobs", query={"limit": 500}).get("jobs", [])
            job = next((j for j in jobs if j.get("id") == n), None)
            res = (job or {}).get("result") or {}
            if res.get("digest"):
                return {"id": rid, "state": res.get("state") or st.get("state"), "digest": "\n".join(res["digest"]),
                        "high": res.get("high"), "medium": res.get("medium"), "low": res.get("low"),
                        "note": f"only the top of the findings travels through the coordinator; the full text is on "
                                f"{res.get('machine') or 'the desktop'} in _build/agy-reviews/{rid}/result.md"}
        return {"id": rid, "state": st.get("state"), "text": None, "note": "no result yet" if st.get("state") in ("queued", "running") else "no result text was produced"}

    # ------------------------------------------------------------ 3. the worker: claim and spawn runners
    def _active(self) -> list[str]:
        out = []
        if not self.cfg.review_dir.is_dir():
            return out
        for d in sorted(self.cfg.review_dir.iterdir()):
            if not ID_RE.match(d.name):
                continue
            st = read_json(d / "status.json", {})
            if st.get("state") == "running":
                if self.procs.pid_alive(st.get("runner")):
                    out.append(d.name)
                else:
                    self._runner_died(d.name, st)
        return out

    def _runner_died(self, rid: str, st: dict) -> None:
        self._set(rid, state="failed", error="the runner process died", ended=now_iso())
        self._tell_coordinator(rid, st.get("job"), "fail", {"state": "failed", "machine": self.cfg.machine,
                                                            "models": st.get("models") or []}, "runner died")
        self.ws.ev.append("review_done", summary_line(rid, st.get("kind", "?"), st.get("target", "?"), "failed (runner died)",
                                                      {"high": 0, "medium": 0, "low": 0}), "error", review=rid)

    def work(self) -> dict:
        """Claim what this machine may run and start a detached runner for each. Cheap; safe to call often."""
        if not find_agy(self.cfg):
            return {"started": [], "skipped": "agy is not installed here"}
        if self.ws.coord and not self.capable:
            return {"started": [], "skipped": "no 'review' capability on this machine"}
        why = self.ws.owner_playing()
        if why:
            return {"started": [], "skipped": why}
        active = self._active()
        started: list[str] = []
        room = self.cfg.review_max_runs - len(active)
        # local queue (requests made without a coordinator, or while it was down)
        for d in sorted(self.cfg.review_dir.iterdir()) if self.cfg.review_dir.is_dir() else []:
            if room <= 0:
                break
            if ID_RE.match(d.name) and read_json(d / "status.json", {}).get("state") == "queued" and \
                    read_json(d / "request.json", {}).get("job") is None:
                if self._spawn(d.name):
                    started.append(d.name)
                    room -= 1
        if self.ws.coord and room > 0:
            try:
                feats = self.ws.coord.call("GET", "/v1/health").get("features", [])
                if "claim-kind" not in feats:
                    return {"started": started, "skipped": "the coordinator is too old to claim by kind (see DEPLOY.md); "
                                                           "claiming without it could take other jobs"}
                self.ws.heartbeat()
                while room > 0:
                    job = self.ws.coord.call("POST", "/v1/jobs/claim", {"weight": "light", "kind": "review"}).get("job")
                    if not job:
                        break
                    if job.get("kind") != "review":      # belt and braces: never run what is not ours
                        self.ws.coord.call("POST", f"/v1/jobs/{job['id']}/fail", {"note": "claimed by the review worker by mistake"})
                        break
                    try:
                        rid = self._adopt(job)
                        if rid and self._spawn(rid):
                            started.append(rid)
                            room -= 1
                    except Exception as e:  # noqa: BLE001 - a claimed job must never be left claimed with nobody on it
                        self.ws.coord.call("POST", f"/v1/jobs/{job['id']}/fail", {"note": f"worker error: {type(e).__name__}"})
                        raise
            except Exception as e:  # noqa: BLE001 - the watcher keeps going
                log(self.cfg, f"review work: {type(e).__name__}: {e}")
                return {"started": started, "error": f"{type(e).__name__}"}
        return {"started": started}

    def _adopt(self, job: dict) -> str | None:
        rid = f"rv{int(job['id'])}"
        spec = job.get("spec") or {}
        try:
            kind = spec.get("kind")
            parse_target(spec.get("target", ""), kind)
            models_for(self.cfg, kind)
            focus = clean_focus("\n".join(spec.get("focus") or []))
        except ReviewRefused as e:
            self.ws.coord.call("POST", f"/v1/jobs/{job['id']}/fail", {"note": f"refused: {e}"[:250], "result": {"state": "failed"}})
            return None
        st = read_json(self.run_dir(rid) / "status.json", {})
        if st.get("state") == "running" and self.procs.pid_alive(st.get("runner")):
            return None        # a requeued job whose first runner is still alive: do not start a second one
        self._create(rid, {"id": rid, "kind": kind, "target": spec["target"], "focus": focus,
                           "requester": spec.get("requester"), "job": job["id"]})
        return rid

    def _spawn(self, rid: str) -> int | None:
        """Start the detached runner once: the claim lock stops the watcher and review() both starting it."""
        cli = Path(__file__).resolve().parent.parent / "cli.py"
        d = self.run_dir(rid)
        with file_lock(d / "claim"):
            if read_json(d / "status.json", {}).get("state") != "queued":
                return None
            pid = self.procs.spawn([self.cfg.python or sys.executable, str(cli), "review_run", json.dumps({"id": rid})],
                                   cwd=self.cfg.root, env={"GDWS_ROOT": str(self.cfg.root)}, log=d / "runner.log")
            self._set(rid, state="running", runner=pid, started=now_iso())
        return pid

    # ------------------------------------------------------------ 4. the runner
    def run(self, rid: str) -> dict:
        d = self.run_dir(rid)
        req = read_json(d / "request.json", None)
        if not req:
            raise ReviewRefused(f"no request for {rid}")
        kind, job = req["kind"], req.get("job")
        self._set(rid, state="running", runner=os.getpid(), started=now_iso())
        try:
            models = models_for(self.cfg, kind)
            ctx = self._prepare(req, d)
            prompt = build_prompt(kind, ctx)
            (d / "prompt.txt").write_text(prompt, encoding="utf-8")
        except (ReviewRefused, RuntimeError, ValueError, OSError) as e:
            return self._finish(rid, req, "failed", [], note=f"{type(e).__name__}: {e}")
        self._set(rid, models=models, note=ctx.get("note") or "")
        agy = find_agy(self.cfg)
        results: list[dict] = [None] * len(models)  # type: ignore[list-item]

        def one(i: int, model: str):
            results[i] = self._run_model(rid, job, d, ctx, agy, model, prompt)

        threads = [threading.Thread(target=one, args=(i, m), daemon=True) for i, m in enumerate(models)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return self._finish(rid, req, None, results, note=ctx.get("note") or "")

    def _run_model(self, rid: str, job, d: Path, ctx: dict, agy: str | None, model: str, prompt: str) -> dict:
        res = {"model": model, "state": "failed", "text": None, "error": ""}
        owner = f"{rid}:{model}"
        out, err = d / f"{model}.jsonl", d / f"{model}.err"
        t0 = self.now()
        slot = None
        while slot is None:
            slot = self.pool.try_acquire(owner)
            if slot is None:
                if self.now() - t0 > 2 * self.cfg.review_timeout_s:
                    res["error"] = "no free agy slot for too long"
                    return res
                self.sleep(self.slot_poll_s)
        try:
            if not agy:
                res["error"] = "agy not found"
                return res
            if len(prompt) > 20000:      # Windows allows 32,767 characters for the whole command line
                res["error"] = f"the prompt is {len(prompt)} characters (max 20000): shorten the brief"
                return res
            cmd = agy_command(agy, prompt, model, self.cfg.review_timeout_s)
            started = self.now()
            child = self.procs.start_split(cmd, Path(ctx["cwd"]), child_env(), out, err)
            last_tick = started
            while child.poll() is None:
                if self.now() - started > self.cfg.review_timeout_s + 120:
                    child.kill()
                    res["error"] = "timeout"
                    break
                if self.now() - last_tick >= self.tick_s:
                    last_tick = self.now()
                    self._tell_coordinator(rid, job, "progress", {}, f"{model} running ({int(last_tick - started)}s)")
                self.sleep(self.poll_s)
            rc = child.poll()
            res["rc"], res["seconds"] = rc, int(self.now() - started)
        finally:
            self.pool.release(slot, owner)
        info = extract_stream(out)
        try:
            err_text = err.read_bytes()[-20000:].decode("utf-8", "replace")
        except FileNotFoundError:
            err_text = ""
        res["text"] = info["text"]
        if info["text"] is None:
            res["error"] = res["error"] or (rules.sanitize(err_text.strip().splitlines()[-1], 160) if err_text.strip() else "agy produced no text")
            try:
                raw_head = out.read_bytes()[:4000].decode("utf-8", "replace")
            except FileNotFoundError:
                raw_head = ""
            res["denied"] = soft_denied(err_text, info, raw_head)
            res["state"] = "incomplete" if res["denied"] else "failed"
            return res
        res["denied"] = soft_denied(err_text, info, info["text"])
        clean = info["source"] == "result" and info["status"] in (None, "SUCCESS") and res.get("rc") in (0, None) and not res["error"]
        res["state"] = "done" if clean and not res["denied"] else "incomplete"
        if res["denied"]:
            res["error"] = "a tool was soft-denied (permission missing in headless mode)"
        elif not clean:
            res["error"] = res["error"] or f"agy ended abnormally (exit {res.get('rc')}, status {info['status']})"
        return res

    def _finish(self, rid: str, req: dict, forced: str | None, results: list[dict], note: str = "") -> dict:
        d = self.run_dir(rid)
        kind, target = req["kind"], req["target"]
        sections = [(r["model"], r["text"]) for r in results if r and r.get("text")]
        sev = {"high": 0, "medium": 0, "low": 0}
        for _m, t in sections:
            s = parse_severity(t, kind)
            for k in sev:
                sev[k] += s[k]
        if forced:
            state = forced
        elif not sections:
            state = "failed" if not any(r.get("denied") for r in results if r) else "incomplete"
        elif all(r["state"] == "done" for r in results):
            state = "done"
        else:
            state = "incomplete"
        head = [f"# agy review {rid}", "", f"- kind: {kind}", f"- target: {target}", f"- state: {state}",
                f"- models: {', '.join(r['model'] for r in results if r) or '-'}"]
        if note:
            head.append(f"- note: {note}")
        if state == "incomplete":
            head += ["", "> INCOMPLETE: a tool was soft-denied or the run ended abnormally. Findings may be missing; "
                         "do not read the absence of a finding as a clean bill."]
        body = []
        for r in results:
            if not r:
                continue
            body += ["", f"## {r['model']} ({r['state']}{', ' + r['error'] if r.get('error') else ''})", "",
                     r["text"] or "(no text)"]
        md = "\n".join(head + body) + "\n"
        (d / "result.md").write_text(md, encoding="utf-8")
        digest = digest_lines(sections) if sections else []
        meta = {"id": rid, "state": state, "kind": kind, "target": target, "models": [r["model"] for r in results if r],
                "runs": [{k: v for k, v in r.items() if k != "text"} for r in results if r], **sev, "note": note,
                "machine": self.cfg.machine, "ended": now_iso(), "digest": digest, "error": note if forced else ""}
        write_json(d / "result.json", meta)
        self._set(rid, state=state, ended=now_iso(), high=sev["high"], medium=sev["medium"], low=sev["low"])
        line = summary_line(rid, kind, target, state, sev)
        self.ws.ev.append("review_done", line, "ok" if state == "done" else "warn" if state == "incomplete" else "error",
                          review=rid)
        # No Discord post: the requesting session reads review_done and acts on the findings. The owner asked
        # (Dec 6) not to be tagged "[needs you]" for a review result that only an agent needs to read.
        res = {"state": state, "models": meta["models"], **sev, "machine": self.cfg.machine, "digest": digest}
        self._tell_coordinator(rid, req.get("job"), "fail" if state == "failed" else "finish", res, line)
        return {"id": rid, **{k: meta[k] for k in ("state", "high", "medium", "low")}, "path": str(d / "result.md")}

    def _tell_coordinator(self, rid: str, job, action: str, result: dict, note: str) -> None:
        c = self.ws.coord
        if not (c and job):
            return
        path = f"/v1/jobs/{int(job)}/{action}"
        body = {"note": rules.sanitize(note, 280)}
        if action != "progress":
            body["result"] = result
        try:
            r = c.mirror("POST", path, body) if action != "progress" else {"sent": bool(c.call("POST", path, body))}
            if r.get("rejected") and action != "progress":       # an old coordinator: results over 2 KB are refused
                small = {k: v for k, v in result.items() if k != "digest"}
                c.mirror("POST", path, {"note": body["note"], "result": small})
        except Exception as e:  # noqa: BLE001 - never lose a finished review to a mirror error
            log(self.cfg, f"review: coordinator update failed ({type(e).__name__})")

    # ------------------------------------------------------------ target resolution
    def _git(self, repo: Path, *a, timeout: float = 120):
        # utf-8 with replacement: on Windows text=True alone decodes as cp1252 and a diff with an arrow in it breaks
        return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)

    def _repos(self) -> list[Path]:
        out = []
        for r in (self.cfg.game_repo, self.cfg.root):
            if (Path(r) / ".git").exists() and r not in out:
                out.append(Path(r))
        return out

    def _find_ref(self, ref: str, remote_first: bool = False) -> tuple[Path, str]:
        """Find a branch. A request from another machine looks at the remote copy first (after a fetch): a local
        branch of the same name on this machine may be older than what the requester pushed."""
        if remote_first and REF_RE.match(ref):
            self._fetch(ref)
        for attempt in (0, 1):
            for repo in self._repos():
                for pre in (("pub/", "origin/", "") if remote_first else ("", "pub/", "origin/")):
                    r = self._git(repo, "rev-parse", "--verify", "--quiet", f"{pre}{ref}^{{commit}}")
                    if r.returncode == 0:
                        return repo, f"{pre}{ref}"
            if attempt == 0 and not remote_first and REF_RE.match(ref):
                self._fetch(ref)
        raise ReviewRefused(f"cannot find {ref!r} in the game repo or the workspace repo (pushed to pub?)")

    def _fetch(self, ref: str) -> None:
        for repo in self._repos():
            for remote in ("pub", "origin"):
                try:
                    self._git(repo, "fetch", "-q", remote, f"+refs/heads/{ref}:refs/remotes/{remote}/{ref}", timeout=180)
                except Exception:  # noqa: BLE001 - no such remote, offline: the lookup that follows says what is missing
                    pass

    def _worktree_of(self, repo: Path, ref: str) -> Path:
        name = ref.split("/", 1)[1] if ref.startswith(("pub/", "origin/")) else ref
        r = self._git(repo, "worktree", "list", "--porcelain")
        cur = None
        for ln in r.stdout.splitlines():
            if ln.startswith("worktree "):
                cur = Path(ln[9:].strip())
            elif ln == f"branch refs/heads/{name}" and cur and cur.is_dir():
                return cur
        return repo

    def _base(self, repo: Path) -> str:
        for cand in (self.cfg.review_base, "pub/rust-port", "origin/rust-port", "rust-port", "origin-ws/master", "master"):
            if self._git(repo, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}").returncode == 0:
                return cand
        raise ReviewRefused("no base branch (rust-port) in that repo: pass a commit range A..B instead")

    def _excludes(self) -> list[str]:
        return ["--", ".", *[f":(exclude,icase,glob){g}" for g in SENSITIVE_GLOBS]]

    def _diff(self, repo: Path, spec: list[str], d: Path) -> Path:
        r = self._git(repo, "diff", "--no-color", "--no-ext-diff", *spec, *self._excludes(), timeout=300)
        if r.returncode != 0:
            raise ReviewRefused(f"git diff failed: {r.stderr.strip()[:200]}")
        data = r.stdout
        if len(data.encode("utf-8", "replace")) > MAX_DIFF_BYTES:
            raise ReviewRefused(f"the diff is over {MAX_DIFF_BYTES // 1048576} MB: review a narrower range")
        if not data.strip():
            raise ReviewRefused("the diff is empty")
        why = scan_secrets(data)
        if why:
            raise ReviewRefused(f"the diff contains what looks like a secret ({why}): nothing was sent anywhere")
        p = d / "diff.patch"
        p.write_text(data, encoding="utf-8")
        return p

    def _prepare(self, req: dict, d: Path) -> dict:
        kind = req["kind"]
        info = parse_target(req["target"], kind)
        rf = bool(req.get("requester")) and req.get("requester") != self.cfg.machine
        ctx = {"target": req["target"], "focus": req.get("focus", ""), "root": self.cfg.root, "cwd": self.cfg.root,
               "repo": None, "base": "", "artifact": "", "note": "", "run_dir": d}
        form = info["form"]
        if form == "none":
            return ctx
        if form == "file":
            p = Path(info["path"]).expanduser()
            p = (self.cfg.root / p) if not p.is_absolute() else p
            try:
                p = p.resolve(strict=True)
                p.relative_to(self.cfg.root.resolve())
            except (OSError, ValueError):
                raise ReviewRefused("the file must exist on this machine inside the workspace") from None
            why = sensitive_path(p.name)
            if why:
                raise ReviewRefused(f"{p.name} is a {why}: it is never sent to a reviewer")
            return self._copy_target(ctx, d, p.name, p.read_bytes())
        if form == "branchfile":
            repo, ref = self._find_ref(info["branch"], rf)
            why = sensitive_path(info["path"])
            if why:
                raise ReviewRefused(f"{info['path']} is a {why}: it is never sent to a reviewer")
            r = self._git(repo, "show", f"{ref}:{info['path']}")
            if r.returncode != 0:
                raise ReviewRefused(f"{info['path']} is not in {ref}")
            ctx["repo"] = repo
            return self._copy_target(ctx, d, info["path"].rsplit("/", 1)[-1], r.stdout.encode("utf-8"))
        if kind not in DIFF_KINDS:
            raise ReviewRefused(f"a {kind} review needs a file (path or branch:path), not a branch or range")
        if form == "range":
            repo, _ = self._find_ref(info["a"], rf)
            self._find_ref(info["b"], rf)
            ctx["repo"], ctx["cwd"] = repo, self._worktree_of(repo, info["b"])
            ctx["base"] = info["a"]
            ctx["artifact"] = str(self._diff(repo, [info["range"]], d))
            return ctx
        repo, ref = self._find_ref(info["branch"], rf)
        base = self._base(repo)
        ctx["repo"], ctx["cwd"], ctx["base"] = repo, self._worktree_of(repo, ref), base
        mb = self._git(repo, "merge-base", base, ref).stdout.strip()
        tip = self._git(repo, "rev-parse", ref).stdout.strip()
        if mb == tip:       # already merged: nothing unique to diff, so review its tip commit
            ctx["note"] = (f"{ref} is already merged into {base}; this reviews its tip commit only "
                           f"(pass a range A..B to review more)")
            ctx["artifact"] = str(self._diff(repo, [f"{ref}^1", ref], d))
        else:
            ctx["artifact"] = str(self._diff(repo, [mb, ref], d))
        return ctx

    def _copy_target(self, ctx: dict, d: Path, name: str, data: bytes) -> dict:
        text = data.decode("utf-8", "replace")
        why = scan_secrets(text)
        if why:
            raise ReviewRefused(f"the file contains what looks like a secret ({why}): nothing was sent anywhere")
        (d / "target").mkdir(exist_ok=True)
        p = d / "target" / re.sub(r"[^A-Za-z0-9._-]", "_", name)
        p.write_text(text, encoding="utf-8")
        ctx["artifact"] = str(p)
        return ctx
