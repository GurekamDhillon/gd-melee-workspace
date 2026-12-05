#!/usr/bin/env python3
"""gdws coordinator: one job queue, merge lock, lane registry and event stream for the workspace's machines.

Standard library only (Python 3.9+), SQLite storage, one file. It serves plain HTTP on 127.0.0.1 behind a TLS
reverse proxy (DEPLOY.md), or TLS itself with --tls-cert/--tls-key. It refuses a non-loopback bind without TLS.

  python3 coordinator.py serve   --db /var/lib/gdws-coordinator/coord.db [--bind 127.0.0.1] [--port 8765]
                                 [--trust-proxy] [--hb-timeout 900] [--tls-cert F --tls-key F]
  python3 coordinator.py machine add <name> --caps windows,iso      prints the machine's key ONCE
  python3 coordinator.py machine rotate <name>                      new key, the old one stops working
  python3 coordinator.py machine revoke <name>
  python3 coordinator.py machine set-caps <name> --caps windows,iso,review     replaces the machine's capabilities
  python3 coordinator.py machine list
  python3 coordinator.py lock status | lock break
  python3 coordinator.py jobs list [--state queued] | jobs cancel <id>
  (--db, or GDWS_COORD_DB)

Discord (notify fan-out) comes from the service's environment, never from the machines:
  DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...     or     DISCORD_BOT_TOKEN=... + DISCORD_CHANNEL_ID=...

API (JSON; every route but /v1/health needs "Authorization: Bearer <machine key>"):
  GET  /v1/health
  POST /v1/heartbeat              {load, free_gb, running_jobs, capacity:{heavy,light}, caps, platform, owner_playing}
  GET  /v1/machines
  POST /v1/jobs                   {kind, spec, needs:[cap], weight:heavy|light, note}      -> {id}
  POST /v1/jobs/claim             {weight?, kind?}                                                -> {job|null}
  POST /v1/jobs/<id>/progress     {note}
  POST /v1/jobs/<id>/finish       {note, result}
  POST /v1/jobs/<id>/fail         {note, result}
  GET  /v1/jobs?state=&limit=
  POST /v1/lanes                  {name, branch, status}
  GET  /v1/lanes
  POST /v1/merge-lock/acquire     {lane, ttl_s}       -> {ok, holder}
  POST /v1/merge-lock/release     {lane}
  GET  /v1/merge-lock
  POST /v1/events                 {kind, level, text, data:{lane, tail}}
  GET  /v1/events?since=&limit=
  POST /v1/notify                 {text, level}       -> {sent}

Privacy: nothing here may hold player data, replays, disc data or paths with user names. Every string that comes
in is scrubbed (paths, player tags/codes like ABCD#123, replay/disc file names, pings) and fields are whitelisted.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY = 16 * 1024
MAX_SPEC = 4096
MAX_NOTE = 2000         # a job note can carry the asker's instructions
MAX_TAIL = 6000         # a failed build's error digest on its event; inside MAX_BODY with the rest of the event
MAX_SPEC_REVIEW = 8192      # agy review jobs: the brief travels as lines
MAX_RESULT = 2048
MAX_RESULT_REVIEW = 14336   # agy review jobs: counts plus a digest of the findings
FEATURES = ["claim-kind", "review-result"]   # what gdws clients may rely on (GET /v1/health)
MAX_EVENTS_KEPT = 50000
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,40}$")
CAP_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}$")
KIND_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
EVENT_KIND_RE = re.compile(r"^[a-z][a-z0-9 _-]{0,31}$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
LEVELS = ("info", "ok", "warn", "error", "action")
LANE_STATUS = ("open", "closed", "merging", "idle")
JOB_STATES = ("queued", "claimed", "done", "failed", "cancelled")
LEVEL_PREFIX = {"info": "", "ok": "[ok] ", "warn": "[warn] ", "error": "[error] ", "action": "[needs you] "}


# ====================================================================== scrubbing (same rules as gdws/rules.py)

_ANYPATH = re.compile(r"(?:(?<![A-Za-z0-9])[A-Za-z]:[\\/]|\\\\|(?<!\S)~[\\/]|(?<![A-Za-z0-9._-])/(?:home|Users|root|mnt|media|run|tmp|var|opt|srv|data|[a-z])(?=[\\/]))\S*")
_DATAFILE = re.compile(r"\S+\.(?:slp|slpz|iso|gcm|ciso|gcz|rvz|wbfs|wia|nkit|dol|tgc)\b", re.I)
_CODE = re.compile(r"\b[A-Za-z0-9]{1,8}#\d{1,4}\b")
_MENTION = re.compile(r"@(everyone|here)|<@[!&]?\d+>")
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def scrub_text(text, max_len: int = 300, keep_lines: bool = False) -> str:
    if keep_lines:  # line by line: no pattern below spans whitespace, so this strips exactly what flattening would
        return "\n".join(scrub_text(line, max_len) for line in str(text).splitlines())[:max_len]
    t = _CTRL.sub(" ", str(text))
    t = " ".join(t.split())
    t = _DATAFILE.sub("<file>", t)
    t = _ANYPATH.sub("<path>", t)
    t = _EMAIL.sub("<email>", t)
    t = _CODE.sub("<code>", t)
    t = _MENTION.sub("", t)
    return t[:max_len].strip()


def scrub(value, depth: int = 0):
    if depth > 4:
        return None
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, dict):
        out = {}
        for k, v in list(value.items())[:32]:
            k = scrub_text(k, 40)
            if re.match(r"^[A-Za-z0-9_.-]{1,40}$", k):
                out[k] = scrub(v, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [scrub(v, depth + 1) for v in list(value)[:32]]
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value if abs(value) < 1e15 else None
    return scrub_text(str(value))


class Bad(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status


def _name(v, what="name") -> str:
    if not isinstance(v, str) or not NAME_RE.match(v):
        raise Bad(400, f"bad {what}")
    return v


def _caps(v) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        v = v.split(",")
    if not isinstance(v, list) or len(v) > 8:
        raise Bad(400, "bad capability list")
    out = []
    for c in v:
        c = str(c).strip().lower()
        if not CAP_RE.match(c):
            raise Bad(400, "bad capability")
        if c not in out:
            out.append(c)
    return out


def _num(v, lo, hi, default):
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise Bad(400, "bad number")
    return max(lo, min(hi, v))


def _json_small(v, cap: int) -> str:
    s = json.dumps(scrub(v if isinstance(v, dict) else {}), sort_keys=True)
    if len(s) > cap:
        raise Bad(413, "field too large")
    return s


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_key() -> str:
    return "gdws_" + secrets.token_urlsafe(32)


def iso(t: float | None) -> str | None:
    if t is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


# ====================================================================== storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS machines (
  name TEXT PRIMARY KEY, key_hash TEXT UNIQUE, caps TEXT NOT NULL DEFAULT '[]',
  created REAL, revoked REAL, last_seen REAL, heartbeat TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, spec TEXT NOT NULL, needs TEXT NOT NULL,
  weight TEXT NOT NULL, note TEXT, state TEXT NOT NULL, created_by TEXT, created REAL, machine TEXT,
  claimed_at REAL, updated REAL, progress TEXT, result TEXT, attempts INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state, id);
CREATE TABLE IF NOT EXISTS lanes (
  name TEXT PRIMARY KEY, machine TEXT, branch TEXT, status TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS merge_lock (
  id INTEGER PRIMARY KEY CHECK (id = 1), machine TEXT, lane TEXT, acquired REAL, expires REAL);
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, machine TEXT, kind TEXT, level TEXT, text TEXT, data TEXT);
"""


class Store:
    def __init__(self, path: str, now=time.time, hb_timeout: float = 900, max_attempts: int = 3):
        self.path = path
        self.now = now
        self.hb_timeout = hb_timeout
        self.max_attempts = max_attempts
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=15)
        self.db.row_factory = sqlite3.Row
        if path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=15000")
        self.db.executescript(SCHEMA)
        if path != ":memory:":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass

    # one writer at a time inside the process (the lock) and across processes (BEGIN IMMEDIATE: the admin CLI)
    def tx(self):
        store = self

        class _Tx:
            def __enter__(self):
                store.lock.acquire()
                store.db.execute("BEGIN IMMEDIATE")
                return store.db

            def __exit__(self, et, ev, tb):
                try:
                    store.db.execute("COMMIT" if et is None else "ROLLBACK")
                finally:
                    store.lock.release()
                return False
        return _Tx()

    # ------------------------------------------------------------ machines
    def add_machine(self, name: str, caps: list[str]) -> str:
        _name(name, "machine name")
        caps = _caps(caps)
        key = new_key()
        with self.tx() as db:
            if db.execute("SELECT 1 FROM machines WHERE name=?", (name,)).fetchone():
                raise Bad(409, f"machine {name} exists: rotate or revoke it")
            db.execute("INSERT INTO machines(name,key_hash,caps,created) VALUES(?,?,?,?)",
                       (name, key_hash(key), json.dumps(caps), self.now()))
        return key

    def set_caps(self, name: str, caps: list[str]) -> list[str]:
        caps = _caps(caps)
        with self.tx() as db:
            if db.execute("UPDATE machines SET caps=? WHERE name=?", (json.dumps(caps), name)).rowcount != 1:
                raise Bad(404, "no such machine")
        return caps

    def rotate(self, name: str) -> str:
        key = new_key()
        with self.tx() as db:
            r = db.execute("UPDATE machines SET key_hash=?, revoked=NULL WHERE name=?", (key_hash(key), name))
            if r.rowcount != 1:
                raise Bad(404, "no such machine")
        return key

    def revoke(self, name: str) -> None:
        with self.tx() as db:
            r = db.execute("UPDATE machines SET revoked=?, key_hash=NULL WHERE name=?", (self.now(), name))
            if r.rowcount != 1:
                raise Bad(404, "no such machine")
            self._requeue(db, "machine = ?", (name,), "its machine's key was revoked")

    def auth(self, key: str) -> sqlite3.Row | None:
        if not key or not key.startswith("gdws_") or len(key) > 100:
            return None
        h = key_hash(key)
        with self.lock:
            row = self.db.execute("SELECT * FROM machines WHERE key_hash=? AND revoked IS NULL", (h,)).fetchone()
        if row is None or not hmac.compare_digest(row["key_hash"], h):
            return None
        return row

    def seen(self, name: str) -> None:
        with self.lock:
            self.db.execute("UPDATE machines SET last_seen=? WHERE name=?", (self.now(), name))

    def heartbeat(self, name: str, hb: dict) -> None:
        with self.tx() as db:
            db.execute("UPDATE machines SET last_seen=?, heartbeat=? WHERE name=?", (self.now(), json.dumps(hb), name))

    def machines(self) -> list[dict]:
        now = self.now()
        with self.lock:
            rows = self.db.execute("SELECT * FROM machines ORDER BY name").fetchall()
            claimed = dict(self.db.execute(
                "SELECT machine, COUNT(*) FROM jobs WHERE state='claimed' GROUP BY machine").fetchall())
        out = []
        for r in rows:
            hb = json.loads(r["heartbeat"] or "{}")
            age = None if r["last_seen"] is None else round(now - r["last_seen"])
            out.append({"name": r["name"], "caps": json.loads(r["caps"]), "revoked": r["revoked"] is not None,
                        "last_seen": iso(r["last_seen"]), "age_s": age,
                        "alive": age is not None and age <= self.hb_timeout and r["revoked"] is None,
                        "claimed_jobs": claimed.get(r["name"], 0), **{k: hb.get(k) for k in (
                            "platform", "load", "free_gb", "running_jobs", "capacity", "owner_playing")}})
        return out

    # ------------------------------------------------------------ jobs
    def _requeue(self, db, where: str, args: tuple, why: str) -> int:
        n = 0
        for j in db.execute(f"SELECT id, attempts, machine FROM jobs WHERE state='claimed' AND {where}", args).fetchall():
            attempts = j["attempts"] + 1
            if attempts >= self.max_attempts:
                db.execute("UPDATE jobs SET state='failed', updated=?, attempts=?, progress=? WHERE id=?",
                           (self.now(), attempts, f"failed: {why}, {attempts} attempts", j["id"]))
            else:
                db.execute("UPDATE jobs SET state='queued', machine=NULL, claimed_at=NULL, updated=?, attempts=?, "
                           "progress=? WHERE id=?", (self.now(), attempts, f"released: {why}", j["id"]))
            self._event(db, None, "job released", "warn", f"job {j['id']} released from {j['machine']}: {why}", {})
            n += 1
        return n

    def release_stale(self) -> int:
        """Claimed jobs whose machine has sent nothing for hb_timeout seconds go back on the queue."""
        cutoff = self.now() - self.hb_timeout
        with self.tx() as db:
            dead = [r["name"] for r in db.execute(
                "SELECT name FROM machines WHERE last_seen IS NULL OR last_seen < ?", (cutoff,)).fetchall()]
            n = 0
            for m in dead:
                n += self._requeue(db, "machine = ?", (m,), "no heartbeat")
            return n

    def enqueue(self, by: str, body: dict) -> int:
        kind = body.get("kind")
        if not isinstance(kind, str) or not KIND_RE.match(kind):
            raise Bad(400, "bad job kind")
        weight = body.get("weight", "heavy")
        if weight not in ("heavy", "light"):
            raise Bad(400, "weight must be heavy or light")
        needs = _caps(body.get("needs"))
        spec = _json_small(body.get("spec") or {}, MAX_SPEC_REVIEW if kind == "review" else MAX_SPEC)
        note = scrub_text(body.get("note") or "", MAX_NOTE)
        with self.tx() as db:
            if db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('queued','claimed')").fetchone()[0] >= 1000:
                raise Bad(429, "queue full")
            cur = db.execute("INSERT INTO jobs(kind,spec,needs,weight,note,state,created_by,created,updated) "
                             "VALUES(?,?,?,?,?,'queued',?,?,?)",
                             (kind, spec, json.dumps(needs), weight, note, by, self.now(), self.now()))
            jid = cur.lastrowid
            self._event(db, by, "job queued", "info", f"job {jid} queued: {kind} ({weight})", {})
        return jid

    def claim(self, machine: sqlite3.Row, weight: str | None, kind: str | None = None) -> dict | None:
        if weight not in (None, "heavy", "light"):
            raise Bad(400, "weight must be heavy or light")
        if kind is not None and (not isinstance(kind, str) or not KIND_RE.match(kind)):
            raise Bad(400, "bad job kind")
        self.release_stale()
        with self.tx() as db:
            m = db.execute("SELECT caps, heartbeat FROM machines WHERE name=?", (machine["name"],)).fetchone()
            caps = set(json.loads(m["caps"]))
            hb = json.loads(m["heartbeat"] or "{}")
            if hb.get("owner_playing"):
                return None
            cap = hb.get("capacity") or {}
            limit = {"heavy": int(cap.get("heavy", 1)), "light": int(cap.get("light", 2))}
            held = dict(db.execute("SELECT weight, COUNT(*) FROM jobs WHERE state='claimed' AND machine=? "
                                   "GROUP BY weight", (machine["name"],)).fetchall())
            if kind:     # filter in SQL: 200 queued jobs of another kind must not starve this one
                rows = db.execute("SELECT * FROM jobs WHERE state='queued' AND kind=? ORDER BY id LIMIT 200", (kind,)).fetchall()
            else:
                rows = db.execute("SELECT * FROM jobs WHERE state='queued' ORDER BY id LIMIT 200").fetchall()
            for j in rows:
                if weight and j["weight"] != weight:
                    continue
                if j["kind"] == "review" and kind != "review":
                    continue       # review jobs go only to a worker that asks for them (agy runs on one machine)
                if not set(json.loads(j["needs"])) <= caps:
                    continue
                if held.get(j["weight"], 0) >= limit[j["weight"]]:
                    continue
                r = db.execute("UPDATE jobs SET state='claimed', machine=?, claimed_at=?, updated=? "
                               "WHERE id=? AND state='queued'", (machine["name"], self.now(), self.now(), j["id"]))
                if r.rowcount == 1:
                    self._event(db, machine["name"], "job claimed", "info", f"job {j['id']} claimed: {j['kind']}", {})
                    return self._job(db.execute("SELECT * FROM jobs WHERE id=?", (j["id"],)).fetchone())
        return None

    def job_update(self, machine: str, jid: int, action: str, body: dict) -> dict:
        note = scrub_text(body.get("note") or "", 300)
        with self.tx() as db:
            j = db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            if not j:
                raise Bad(404, "no such job")
            if j["state"] != "claimed" or j["machine"] != machine:
                raise Bad(409, "this machine does not hold that job")
            if action == "progress":
                db.execute("UPDATE jobs SET progress=?, updated=? WHERE id=?", (note, self.now(), jid))
            else:
                state = "done" if action == "finish" else "failed"
                res = _json_small(body.get("result") or {}, MAX_RESULT_REVIEW if j["kind"] == "review" else MAX_RESULT)
                db.execute("UPDATE jobs SET state=?, progress=?, result=?, updated=? WHERE id=?",
                           (state, note, res, self.now(), jid))
                self._event(db, machine, "job " + state, "ok" if state == "done" else "error",
                            f"job {jid} {state}: {j['kind']}" + (f" ({note})" if note else ""), {})
            return self._job(db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone())

    def cancel(self, jid: int) -> bool:
        with self.tx() as db:
            return db.execute("UPDATE jobs SET state='cancelled', updated=? WHERE id=? AND state IN ('queued','claimed')",
                              (self.now(), jid)).rowcount == 1

    def jobs(self, state: str | None, limit: int) -> list[dict]:
        if state and state not in JOB_STATES:
            raise Bad(400, "bad state")
        with self.lock:
            if state:
                rows = self.db.execute("SELECT * FROM jobs WHERE state=? ORDER BY id DESC LIMIT ?", (state, limit))
            else:
                rows = self.db.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,))
            return [self._job(r) for r in rows.fetchall()]

    @staticmethod
    def _job(r) -> dict:
        return {"id": r["id"], "kind": r["kind"], "spec": json.loads(r["spec"]), "needs": json.loads(r["needs"]),
                "weight": r["weight"], "note": r["note"], "state": r["state"], "created_by": r["created_by"],
                "created": iso(r["created"]), "machine": r["machine"], "claimed_at": iso(r["claimed_at"]),
                "updated": iso(r["updated"]), "progress": r["progress"],
                "result": json.loads(r["result"]) if r["result"] else None, "attempts": r["attempts"]}

    # ------------------------------------------------------------ lanes
    def lane_set(self, machine: str, body: dict) -> dict:
        name = _name(body.get("name"), "lane name")
        branch = body.get("branch") or ""
        if branch and (not BRANCH_RE.match(branch) or ".." in branch):
            raise Bad(400, "bad branch")
        status = body.get("status", "open")
        if status not in LANE_STATUS:
            raise Bad(400, "bad lane status")
        with self.tx() as db:
            cur = db.execute("SELECT * FROM lanes WHERE name=?", (name,)).fetchone()
            if cur and cur["machine"] != machine and cur["status"] == "open" and status == "open":
                raise Bad(409, f"lane {name} is open on {cur['machine']}")
            if cur and cur["machine"] != machine and status != "open" and cur["status"] == "open":
                raise Bad(409, f"lane {name} belongs to {cur['machine']}")
            db.execute("INSERT INTO lanes(name,machine,branch,status,updated) VALUES(?,?,?,?,?) ON CONFLICT(name) "
                       "DO UPDATE SET machine=excluded.machine, branch=excluded.branch, status=excluded.status, "
                       "updated=excluded.updated", (name, machine, branch, status, self.now()))
        return {"name": name, "machine": machine, "branch": branch, "status": status}

    def lanes(self) -> list[dict]:
        with self.lock:
            return [{"name": r["name"], "machine": r["machine"], "branch": r["branch"], "status": r["status"],
                     "updated": iso(r["updated"])}
                    for r in self.db.execute("SELECT * FROM lanes ORDER BY name").fetchall()]

    # ------------------------------------------------------------ merge lock
    def _holder(self, db) -> dict | None:
        r = db.execute("SELECT * FROM merge_lock WHERE id=1").fetchone()
        if not r or r["expires"] <= self.now():
            return None
        return {"machine": r["machine"], "lane": r["lane"], "acquired": iso(r["acquired"]),
                "expires": iso(r["expires"]), "expires_in_s": round(r["expires"] - self.now())}

    def lock_acquire(self, machine: str, body: dict) -> dict:
        lane = _name(body.get("lane"), "lane name")
        ttl = _num(body.get("ttl_s"), 30, 7200, 1800)
        with self.tx() as db:
            h = self._holder(db)
            if h and (h["machine"], h["lane"]) != (machine, lane):
                return {"ok": False, "holder": h}
            renew = bool(h)
            db.execute("INSERT INTO merge_lock(id,machine,lane,acquired,expires) VALUES(1,?,?,?,?) ON CONFLICT(id) "
                       "DO UPDATE SET machine=excluded.machine, lane=excluded.lane, acquired=excluded.acquired, "
                       "expires=excluded.expires", (machine, lane, self.now(), self.now() + ttl))
            if not renew:
                self._event(db, machine, "merge lock", "info", f"merge lock taken for lane {lane}", {"lane": lane})
            return {"ok": True, "renewed": renew, "holder": self._holder(db)}

    def lock_release(self, machine: str, body: dict) -> dict:
        lane = body.get("lane")
        with self.tx() as db:
            h = self._holder(db)
            if not h:
                db.execute("DELETE FROM merge_lock")
                return {"ok": True, "note": "not held"}
            if h["machine"] != machine or (lane and h["lane"] != lane):
                raise Bad(409, "the merge lock is held by another machine or lane")
            db.execute("DELETE FROM merge_lock")
            self._event(db, machine, "merge lock", "info", f"merge lock released for lane {h['lane']}",
                        {"lane": h["lane"]})
            return {"ok": True}

    def lock_status(self) -> dict | None:
        with self.lock:
            return self._holder(self.db)

    def lock_break(self) -> None:
        with self.tx() as db:
            db.execute("DELETE FROM merge_lock")
            self._event(db, None, "merge lock", "warn", "merge lock broken by the admin", {})

    # ------------------------------------------------------------ events
    def _event(self, db, machine, kind, level, text, data) -> int:
        cur = db.execute("INSERT INTO events(ts,machine,kind,level,text,data) VALUES(?,?,?,?,?,?)",
                         (self.now(), machine, kind, level, text, json.dumps(data)))
        if cur.lastrowid % 500 == 0:
            db.execute("DELETE FROM events WHERE seq <= ?", (cur.lastrowid - MAX_EVENTS_KEPT,))
        return cur.lastrowid

    def event_add(self, machine: str, body: dict) -> int:
        kind = body.get("kind")
        if not isinstance(kind, str) or not EVENT_KIND_RE.match(kind):
            raise Bad(400, "bad event kind")
        level = body.get("level", "info")
        if level not in LEVELS:
            raise Bad(400, "bad level")
        data = {}
        bd = body.get("data") if isinstance(body.get("data"), dict) else {}
        lane = bd.get("lane")
        if isinstance(lane, str) and NAME_RE.match(lane):
            data["lane"] = lane
        if isinstance(bd.get("tail"), str) and bd["tail"]:     # a failure's compiler errors, newlines kept
            data["tail"] = scrub_text(bd["tail"], MAX_TAIL, keep_lines=True)
        with self.tx() as db:
            return self._event(db, machine, kind, level, scrub_text(body.get("text") or "", 300), data)

    def events(self, since: int, limit: int) -> dict:
        with self.lock:
            rows = self.db.execute("SELECT * FROM events WHERE seq > ? ORDER BY seq LIMIT ?", (since, limit)).fetchall()
            last = self.db.execute("SELECT MAX(seq) FROM events").fetchone()[0] or 0
        evs = [{"seq": r["seq"], "ts": iso(r["ts"]), "machine": r["machine"], "kind": r["kind"], "level": r["level"],
                "text": r["text"], "data": json.loads(r["data"] or "{}")} for r in rows]
        return {"events": evs, "next": evs[-1]["seq"] if evs else min(since, last)}


# ====================================================================== Discord fan-out

class Notifier:
    def __init__(self, env=None, opener=None, per_hour: int = 30, now=time.time):
        env = os.environ if env is None else env
        self.webhook = env.get("DISCORD_WEBHOOK_URL", "").strip()
        self.token = env.get("DISCORD_BOT_TOKEN", "").strip()
        self.channel = env.get("DISCORD_CHANNEL_ID", "").strip()
        self.owner = env.get("DISCORD_OWNER_ID", "").strip()      # pinged on action/error levels only
        if self.webhook and not re.match(r"^https://(discord|discordapp)\.com/api/webhooks/\d+/[\w-]+$", self.webhook):
            self.webhook = ""
        self.opener = opener or urllib.request.urlopen
        self.per_hour = per_hour
        self.sent: list[float] = []
        self.now = now
        self.lock = threading.Lock()

    @property
    def configured(self) -> bool:
        return bool(self.webhook or (self.token and self.channel.isdigit()))

    def post(self, machine: str, text: str, level: str) -> dict:
        line = f"{LEVEL_PREFIX.get(level, '')}GD's Melee [{machine}]: {scrub_text(text, 180) or '(empty)'}"
        if not self.configured:
            return {"sent": False, "reason": "discord not configured on the coordinator", "text": line}
        with self.lock:
            now = self.now()
            self.sent = [t for t in self.sent if now - t < 3600]
            if len(self.sent) >= self.per_hour:
                return {"sent": False, "reason": "notify rate limit (per hour)", "text": line}
            self.sent.append(now)
        mentions: dict = {"parse": []}
        if level in ("action", "error") and self.owner.isdigit():
            line = f"<@{self.owner}> " + line
            mentions["users"] = [self.owner]
        body = json.dumps({"content": line, "allowed_mentions": mentions}).encode()
        if self.webhook:
            req = urllib.request.Request(self.webhook, data=body, method="POST",
                                         headers={"Content-Type": "application/json", "User-Agent": "gdws-coordinator"})
        else:
            req = urllib.request.Request(f"https://discord.com/api/v10/channels/{self.channel}/messages", data=body,
                                         method="POST", headers={"Authorization": f"Bot {self.token}",
                                                                 "Content-Type": "application/json",
                                                                 "User-Agent": "DiscordBot (https://github.com, 0.1) gdws"})
        try:
            with self.opener(req, timeout=10) as r:
                return {"sent": 200 <= r.status < 300, "text": line}
        except urllib.error.HTTPError as e:
            return {"sent": False, "reason": f"discord HTTP {e.code}", "text": line}
        except (urllib.error.URLError, OSError):
            return {"sent": False, "reason": "discord unreachable", "text": line}


# ====================================================================== the app (transport-free, so tests can call it)

class RateLimiter:
    def __init__(self, rate: float, burst: float, now=time.monotonic):
        self.rate, self.burst, self.now = rate, burst, now
        self.b: dict[str, tuple[float, float]] = {}
        self.lock = threading.Lock()

    def allow(self, key: str, cost: float = 1.0) -> bool:
        with self.lock:
            t = self.now()
            tokens, last = self.b.get(key, (self.burst, t))
            tokens = min(self.burst, tokens + (t - last) * self.rate)
            if len(self.b) > 10000:
                self.b.clear()
            if tokens < cost:
                self.b[key] = (tokens, t)
                return False
            self.b[key] = (tokens - cost, t)
            return True


class App:
    def __init__(self, store: Store, notifier: Notifier | None = None, per_machine_rpm: int = 240,
                 auth_fail_per_10min: int = 20):
        self.store = store
        self.notifier = notifier or Notifier()
        self.machine_rl = RateLimiter(per_machine_rpm / 60.0, per_machine_rpm / 4)
        self.fail_rl = RateLimiter(auth_fail_per_10min / 600.0, auth_fail_per_10min)

    def handle(self, method: str, raw_path: str, headers, body: bytes, ip: str) -> tuple[int, dict]:
        try:
            return self._handle(method, raw_path, headers, body, ip)
        except Bad as e:
            return e.status, {"error": str(e)}
        except sqlite3.Error:
            return 503, {"error": "storage busy"}

    def _handle(self, method, raw_path, headers, body, ip):
        u = urllib.parse.urlsplit(raw_path)
        path = u.path.rstrip("/") or "/"
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        if path == "/v1/health" and method == "GET":
            return 200, {"ok": True, "features": FEATURES}
        # auth: bearer key per machine; failures are rate limited per address
        auth = headers.get("Authorization", "")
        key = auth[7:].strip() if auth.startswith("Bearer ") else ""
        m = self.store.auth(key)
        if m is None:
            if not self.fail_rl.allow(ip):
                return 429, {"error": "too many failed requests"}
            return 401, {"error": "unauthorized"}
        name = m["name"]
        if not self.machine_rl.allow(name):
            return 429, {"error": "rate limit"}
        data = {}
        if method == "POST":
            if body:
                ctype = headers.get("Content-Type", "")
                if not ctype.startswith("application/json"):
                    return 415, {"error": "json only"}
                try:
                    data = json.loads(body)
                except ValueError:
                    return 400, {"error": "bad json"}
                if not isinstance(data, dict):
                    return 400, {"error": "a json object is required"}
        elif method != "GET":
            return 405, {"error": "method not allowed"}
        self.store.seen(name)
        route = (method, path)

        if route == ("POST", "/v1/heartbeat"):
            cap = data.get("capacity") if isinstance(data.get("capacity"), dict) else {}
            hb = {"load": _num(data.get("load"), 0, 1000, None), "free_gb": _num(data.get("free_gb"), 0, 1e6, None),
                  "running_jobs": int(_num(data.get("running_jobs"), 0, 1000, 0)),
                  "capacity": {"heavy": int(_num(cap.get("heavy"), 0, 8, 1)), "light": int(_num(cap.get("light"), 0, 8, 2))},
                  "reported_caps": _caps(data.get("caps")),
                  "platform": data.get("platform") if data.get("platform") in ("windows", "linux") else None,
                  "owner_playing": bool(data.get("owner_playing"))}
            self.store.heartbeat(name, hb)
            released = self.store.release_stale()
            return 200, {"ok": True, "machine": name, "released": released}
        if route == ("GET", "/v1/machines"):
            return 200, {"machines": self.store.machines(), "merge_lock": self.store.lock_status()}
        if route == ("POST", "/v1/jobs"):
            return 200, {"ok": True, "id": self.store.enqueue(name, data)}
        if route == ("GET", "/v1/jobs"):
            self.store.release_stale()
            return 200, {"jobs": self.store.jobs(q.get("state") or None, int(_num(_int(q.get("limit")), 1, 500, 50)))}
        if route == ("POST", "/v1/jobs/claim"):
            return 200, {"job": self.store.claim(m, data.get("weight"), data.get("kind"))}
        mt = re.match(r"^/v1/jobs/(\d{1,12})/(progress|finish|fail)$", path)
        if mt and method == "POST":
            return 200, {"ok": True, "job": self.store.job_update(name, int(mt.group(1)), mt.group(2), data)}
        if route == ("POST", "/v1/lanes"):
            return 200, {"ok": True, "lane": self.store.lane_set(name, data)}
        if route == ("GET", "/v1/lanes"):
            return 200, {"lanes": self.store.lanes()}
        if route == ("POST", "/v1/merge-lock/acquire"):
            return 200, self.store.lock_acquire(name, data)
        if route == ("POST", "/v1/merge-lock/release"):
            return 200, self.store.lock_release(name, data)
        if route == ("GET", "/v1/merge-lock"):
            return 200, {"holder": self.store.lock_status()}
        if route == ("POST", "/v1/events"):
            return 200, {"ok": True, "seq": self.store.event_add(name, data)}
        if route == ("GET", "/v1/events"):
            return 200, self.store.events(int(_num(_int(q.get("since")), 0, 1e15, 0)),
                                          int(_num(_int(q.get("limit")), 1, 500, 200)))
        if route == ("POST", "/v1/notify"):
            level = data.get("level", "info")
            if level not in LEVELS:
                raise Bad(400, "bad level")
            r = self.notifier.post(name, data.get("text") or "", level)
            with self.store.tx() as db:
                self.store._event(db, name, "notify", level, scrub_text(data.get("text") or "", 180), {})
            return 200, r
        return 404, {"error": "not found"}


def _int(v):
    if v is None or v == "":
        return None
    try:
        return int(v)
    except ValueError:
        raise Bad(400, "bad integer") from None


# ====================================================================== HTTP

def make_handler(app: App, trust_proxy: bool):
    class H(BaseHTTPRequestHandler):
        server_version = "gdws-coordinator"
        sys_version = ""
        protocol_version = "HTTP/1.1"
        timeout = 15

        def _ip(self) -> str:
            peer = self.client_address[0]
            if trust_proxy and ipaddress.ip_address(peer).is_loopback:
                xff = self.headers.get("X-Forwarded-For", "")
                if xff:
                    return xff.split(",")[-1].strip()[:64]
            return peer

        def _send(self, status: int, obj: dict):
            data = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if status in (413, 411, 400):
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(data)

        def _go(self, method: str):
            body = b""
            if method == "POST":
                cl = self.headers.get("Content-Length")
                if cl is None or not cl.isdigit():
                    return self._send(411, {"error": "Content-Length required"})
                n = int(cl)
                if n > MAX_BODY:
                    return self._send(413, {"error": f"body over {MAX_BODY} bytes"})
                body = self.rfile.read(n)
            status, obj = app.handle(method, self.path, self.headers, body, self._ip())
            self._send(status, obj)

        def do_GET(self):
            self._go("GET")

        def do_POST(self):
            self._go("POST")

        def do_PUT(self):
            self._send(405, {"error": "method not allowed"})

        do_DELETE = do_PATCH = do_PUT

        def log_message(self, fmt, *args):   # method, path without the query, status; never headers
            if os.environ.get("GDWS_COORD_QUIET"):
                return
            sys.stderr.write(f"{self.log_date_time_string()} {self.command} {self.path.split('?')[0]} "
                             f"{args[1] if len(args) > 1 else ''}\n")
    return H


def is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def make_server(app: App, bind: str = "127.0.0.1", port: int = 8765, trust_proxy: bool = False,
                tls_cert: str | None = None, tls_key: str | None = None) -> ThreadingHTTPServer:
    if not is_loopback(bind) and not (tls_cert and tls_key):
        raise SystemExit("refusing a non-loopback bind without TLS: put it behind the TLS proxy (DEPLOY.md) "
                         "or pass --tls-cert and --tls-key")
    srv = ThreadingHTTPServer((bind, port), make_handler(app, trust_proxy))
    srv.daemon_threads = True
    if tls_cert and tls_key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(tls_cert, tls_key)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    return srv


# ====================================================================== CLI

def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="coordinator.py", description="gdws coordinator")
    ap.add_argument("--db", default=os.environ.get("GDWS_COORD_DB", "coordinator.db"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--bind", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--trust-proxy", action="store_true", help="read X-Forwarded-For from a loopback proxy")
    s.add_argument("--hb-timeout", type=float, default=900, help="seconds without a heartbeat before jobs requeue")
    s.add_argument("--tls-cert")
    s.add_argument("--tls-key")
    mp = sub.add_parser("machine")
    mp.add_argument("action", choices=("add", "rotate", "revoke", "list", "set-caps"))
    mp.add_argument("name", nargs="?")
    mp.add_argument("--caps", default=None)
    lp = sub.add_parser("lock")
    lp.add_argument("action", choices=("status", "break"))
    jp = sub.add_parser("jobs")
    jp.add_argument("action", choices=("list", "cancel"))
    jp.add_argument("id", nargs="?", type=int)
    jp.add_argument("--state")
    a = ap.parse_args(argv)

    os.umask(0o077)
    if a.cmd == "serve":
        store = Store(a.db, hb_timeout=a.hb_timeout)
        app = App(store, Notifier())
        srv = make_server(app, a.bind, a.port, a.trust_proxy, a.tls_cert, a.tls_key)
        print(f"gdws coordinator on {a.bind}:{srv.server_address[1]} ({'TLS' if a.tls_cert else 'loopback, behind a TLS proxy'}); "
              f"discord {'configured' if app.notifier.configured else 'not configured'}", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0
    store = Store(a.db)
    try:
        if a.cmd == "machine":
            if a.action == "list":
                for m in store.machines():
                    print(json.dumps(m))
                return 0
            if not a.name:
                print("a machine name is required", file=sys.stderr)
                return 2
            if a.action == "set-caps":
                if a.caps is None:
                    print("set-caps needs --caps (it replaces the list)", file=sys.stderr)
                    return 2
                print(f"machine {a.name}: caps now {store.set_caps(a.name, _caps(a.caps))}")
                return 0
            if a.action == "add":
                key = store.add_machine(a.name, _caps(a.caps or ""))
            elif a.action == "rotate":
                key = store.rotate(a.name)
            else:
                store.revoke(a.name)
                print(f"revoked {a.name}; its claimed jobs went back on the queue")
                return 0
            print(f"machine {a.name}: key (shown once; the server keeps only its hash):\n{key}")
            return 0
        if a.cmd == "lock":
            if a.action == "break":
                store.lock_break()
            print(json.dumps(store.lock_status()))
            return 0
        if a.cmd == "jobs":
            if a.action == "cancel":
                print("cancelled" if a.id and store.cancel(a.id) else "not cancelled (no such open job)")
                return 0
            for j in store.jobs(a.state, 200):
                print(json.dumps(j))
            return 0
    except Bad as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
