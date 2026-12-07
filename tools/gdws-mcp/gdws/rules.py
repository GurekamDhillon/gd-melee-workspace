"""Pure rule logic: no processes, no network. Each rule names the memory note it encodes."""
from __future__ import annotations

import os
import re
from pathlib import Path, PurePath

from .config import Config

# ---------------------------------------------------------------- build (owner-builds-real-net, pc-memory-limits)

FEATURE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_/-]{0,60}$")
REAL_NET = "real-net"
NO_REAL_NET_MARKER = b"wss: needs a build with"


def build_command(kind: str, features: list[str] | None, jobs: int = 8, profile: str | None = None):
    """The cargo command for a lane build. Returns (args, profile, features).

    kind="owner": always release, always --features real-net (owner-builds-real-net).
    kind="agent": --profile fast unless asked otherwise (candidate-exe-own-target: fast hashes == release).
    """
    if kind not in ("agent", "owner"):
        raise ValueError("kind must be 'agent' or 'owner'")
    feats: list[str] = []
    for f in features or []:
        for part in str(f).split(","):
            part = part.strip()
            if not part:
                continue
            if not FEATURE_RE.match(part):
                raise ValueError(f"bad feature name {part!r}")
            if part not in feats:
                feats.append(part)
    if kind == "owner":
        if REAL_NET not in feats:
            feats.insert(0, REAL_NET)
        profile = "release"
    else:
        profile = profile or "fast"
    if profile not in ("fast", "release", "perf"):
        raise ValueError("profile must be fast, release or perf")
    args = ["build", "-p", "melee", "--bin", "melee", "-j", str(jobs)]
    args += ["--release"] if profile == "release" else ["--profile", profile]
    if feats:
        args += ["--features", ",".join(feats)]
    return args, profile, feats


def exe_lacks_real_net(data: bytes) -> bool:
    """True when the exe carries the no-real-net error string (owner-builds-real-net: expect 0 hits)."""
    return NO_REAL_NET_MARKER in data


# ---------------------------------------------------------------- game runs

FORCED_GAME_ENV = {
    "MELEE_INPUT": "n",                 # agent-runs-ignore-adapter (opens no input devices)
    "MELEE_PAD_IGNORE_ADAPTER": "1",    # agent-runs-ignore-adapter
    "MELEE_WINDOW_HIDDEN": "1",         # no-os-input-in-tests
    "MELEE_WINDOW_UNFOCUSED": "1",      # no-os-input-in-tests
    "MELEE_VOLUME": "3",                # test-volume-3pct
}
# Defaults a caller may override (unlike FORCED_GAME_ENV): hidden runs present offscreen, so Wayland never maps their
# windows (port/warmhide2). A run that measures presenting itself passes MELEE_WINDOW_OFFSCREEN=0.
DEFAULT_GAME_ENV = {
    "MELEE_WINDOW_OFFSCREEN": "1",
}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
_URL_RE = re.compile(r"\b(?:wss?|https?|udp|tcp)://([^/\s:]+|\[[^\]]+\])", re.I)
_IP_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")


def game_env(lane: str, scenario: str, extra: dict | None = None) -> dict:
    """The env a lane's game run gets on top of the parent's. Callers may override the defaults, never the forced
    keys."""
    env = dict(DEFAULT_GAME_ENV)
    for k, v in (extra or {}).items():
        if not re.match(r"^MELEE_[A-Z0-9_]+$", str(k)):
            raise ValueError(f"env key {k!r} refused: only MELEE_* keys may be passed")
        if k in FORCED_GAME_ENV or k == "MELEE_WINDOW_TITLE":
            raise ValueError(f"env key {k} is fixed by the workspace rules")
        env[k] = str(v)
    env.update(FORCED_GAME_ENV)
    env["MELEE_WINDOW_TITLE"] = f"{lane} agent: {scenario}"     # name-test-windows
    return env


def check_net(net: str, args: list[str], env: dict) -> None:
    """firewall-prompt-loopback / slippi-real-network: unattended runs use no network, or 127.0.0.1 only."""
    if net not in ("none", "loopback"):
        raise ValueError("net must be 'none' or 'loopback' (real network tests wait for the owner)")
    blob = " ".join([*map(str, args), *map(str, env.values())])
    if "--mm-real" in blob:
        raise ValueError("--mm-real is a real-network run; it waits for the owner")
    hosts = [m.group(1).strip("[]").lower() for m in _URL_RE.finditer(blob)]
    hosts += _IP_RE.findall(blob)
    if net == "none" and hosts:
        raise ValueError(f"net='none' but the run names network addresses: {sorted(set(hosts))}")
    bad = [h for h in hosts if h not in LOOPBACK_HOSTS and h.strip("[]") not in LOOPBACK_HOSTS]
    if bad:
        raise ValueError(f"loopback runs bind and talk to 127.0.0.1 only; refused: {sorted(set(bad))}")


# ---------------------------------------------------------------- janitor (agent-disk-hygiene)

DISC_EXTS = {".iso", ".gcm", ".ciso", ".gcz", ".rvz", ".wbfs", ".wia", ".nkit", ".dol", ".tgc"}
REPLAY_EXTS = {".slp", ".slpz"}
# Relative to the workspace root, lower case. Neither these nor their ancestors are ever deleted.
PROTECTED_PREFIXES = [
    "_build/replays", "_build/dolphin-oracle", "_build/dolphin-peer", "_build/sccache", "_build/slp",
    "scratch/slippiplay", "scratch/replayset", "scratch/replays-ext", "scratch/gdws", "scratch/slippi-upstream",
    "melee", ".git", ".env", "gang-steals",
]
PROTECTED_WORDS = ("replay", "sccache", "slippiplay", "dolphin-oracle", "dolphin-peer")


def _rel_parts(path: Path, base: Path) -> list[str] | None:
    try:
        rel = os.path.relpath(os.path.realpath(path), os.path.realpath(base))
    except ValueError:            # another drive
        return None
    if rel == ".":
        return []
    parts = PurePath(rel).parts
    if parts and parts[0] == "..":
        return None
    return [p.lower() for p in parts]


def name_protected(name: str) -> str | None:
    """A file/dir name that is never deleted wherever it is."""
    low = name.lower()
    ext = os.path.splitext(low)[1]
    if ext in DISC_EXTS:
        return "disc image / disc data"
    if ext in REPLAY_EXTS:
        return "replay file"
    if low == ".env" or low.startswith(".env"):
        return "secrets file"
    for w in PROTECTED_WORDS:
        if w in low:
            return f"protected name ({w})"
    return None


def protected_reason(path: Path, cfg: Config) -> str | None:
    """Why `path` must never be deleted by the janitor, or None when a rule may delete it.

    Only paths inside the workspace root or inside Claude's temp dir are deletable at all; the roots themselves,
    the protected trees and every ancestor of a protected tree are not.
    """
    for d, why in ((cfg.replays, "replays dir"), (cfg.game_repo, "the game checkout"), (cfg.state, "gdws state"),
                   (cfg.worktrees, "the worktrees root")):
        rp = _rel_parts(path, d)
        if rp is not None and (d != cfg.worktrees or len(rp) <= 1):
            return f"protected tree ({why})"
        if rp is None and _rel_parts(d, path) is not None:
            return f"contains a protected tree ({why})"
    parts = _rel_parts(path, cfg.root)
    if parts is not None:
        if not parts:
            return "the workspace root"
        joined = "/".join(parts)
        for pre in PROTECTED_PREFIXES:
            if joined == pre or joined.startswith(pre + "/") or pre.startswith(joined + "/"):
                return f"protected tree ({pre})"
        for p in parts:
            r = name_protected(p)
            if r:
                return r
        if parts[0] == "worktrees" and len(parts) <= 2:
            return "a worktree root (only lane_close removes worktrees)"
        return None
    tparts = _rel_parts(path, cfg.temp_claude)
    aparts = _rel_parts(path, cfg.agents_dir) if cfg.agents_root else None
    if aparts is not None and tparts is None:       # a private target root outside the workspace (the laptop)
        if not aparts:
            return "the agents root"
        for p in aparts:
            r = name_protected(p)
            if r:
                return r
        return None
    if tparts is not None:
        if len(tparts) < 2:
            return "Claude temp root or project dir (only session dirs are deletable)"
        for p in tparts:
            r = name_protected(p)
            if r:
                return r
        return None
    return "outside the workspace"


# ---------------------------------------------------------------- notify (Discord: short status lines only)

_WINPATH = re.compile(r"(?:[A-Za-z]:)?[\\/][^\s]*[\\/][^\s]*|[A-Za-z]:[\\/][^\s]*")
_CODE = re.compile(r"\b[A-Za-z0-9]{1,8}#\d{1,4}\b")      # Slippi connect codes, player tags with a number
_MENTION = re.compile(r"@(everyone|here)|<@[!&]?\d+>")


def sanitize(text: str, max_len: int = 180) -> str:
    """One short line with no file paths, no player codes/tags, no user names, no pings."""
    t = " ".join(str(text).split())
    t = _WINPATH.sub("<path>", t)
    t = _CODE.sub("<code>", t)
    t = _MENTION.sub("", t)
    for name in _user_names():
        t = re.sub(r"(?<![A-Za-z0-9])" + re.escape(name) + r"(?![A-Za-z0-9])", "<user>", t, flags=re.I)
    t = t.strip()
    if len(t) > max_len:
        t = t[: max_len - 3].rstrip() + "..."
    return t or "(empty)"


def _user_names() -> set[str]:
    """Account names to strip. Names under 3 letters (the laptop's `gd`) would eat ordinary words and are left out;
    their home paths are still removed as paths."""
    names = {os.environ.get("USERNAME"), os.environ.get("USER"), "Gurek"}
    return {n for n in names if n and len(n) >= 3}


# ---------------------------------------------------------------- scrub (everything sent to the coordinator)

# an absolute path: a drive letter, a UNC share, ~/, or a POSIX path under a top-level dir that holds user data
_ANYPATH = re.compile(r"(?:(?<![A-Za-z0-9])[A-Za-z]:[\\/]|\\\\|(?<!\S)~[\\/]|(?<![A-Za-z0-9._-])/(?:home|Users|root|mnt|media|run|tmp|var|opt|srv|data|[a-z])(?=[\\/]))\S*")
_DATAFILE = re.compile(r"\S+\.(?:slp|slpz|iso|gcm|ciso|gcz|rvz|wbfs|wia|nkit|dol|tgc)\b", re.I)


# fields allowed past a status line's length: a job note, and a failure's error digest with its newlines
LONG_FIELDS = {"note": (2000, False), "tail": (6000, True)}


def scrub_text(text: str, max_len: int = 500, keep_lines: bool = False) -> str:
    """No paths (user names live in them), no player tags/codes, no replay or disc file names, no pings."""
    if keep_lines:  # line by line: no pattern below spans whitespace, so this strips exactly what flattening would
        return "\n".join(scrub_text(line, max_len) for line in str(text).splitlines())[:max_len]
    t = " ".join(str(text).split())
    t = _DATAFILE.sub("<file>", t)
    t = _ANYPATH.sub("<path>", t)
    t = _CODE.sub("<code>", t)
    t = _MENTION.sub("", t)
    for name in _user_names():
        t = re.sub(r"(?<![A-Za-z0-9])" + re.escape(name) + r"(?![A-Za-z0-9])", "<user>", t, flags=re.I)
    return t[:max_len]


def scrub(value, depth: int = 0, key: str | None = None):
    """Apply scrub_text to every string (keys included) in a JSON-able value; drop what nests too deep."""
    if depth > 6:
        return None
    if isinstance(value, str):
        return scrub_text(value, *LONG_FIELDS.get(key, (500, False)))
    if isinstance(value, dict):
        return {scrub_text(str(k), 64): scrub(v, depth + 1, str(k)) for k, v in list(value.items())[:64]}
    if isinstance(value, (list, tuple)):
        return [scrub(v, depth + 1) for v in list(value)[:64]]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return scrub_text(str(value))
