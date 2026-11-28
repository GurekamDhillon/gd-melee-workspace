"""The gdws side of the coordinator (tools/gdws-mcp/coordinator/): one shared queue, lock, lane registry and event
stream for several machines.

Mirror updates (lane registry, events, notify) never block local work: when the coordinator can't be reached they
go to <state>/coord-outbox.jsonl and are sent, in order, on the next successful call. The merge lock is different:
it fails closed (core.merge refuses without it).

Plain HTTP is refused unless the host is loopback (tests, an SSH tunnel). The key is a bearer token; it is never
logged and never written to the outbox.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .rules import scrub

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
MAX_OUTBOX = 2000


class CoordError(Exception):
    """The coordinator could not be reached, or answered with an error."""

    def __init__(self, msg: str, status: int | None = None, body: dict | None = None):
        super().__init__(msg)
        self.status = status
        self.body = body or {}

    @property
    def unreachable(self) -> bool:
        return self.status is None


def check_url(url: str) -> str:
    u = urllib.parse.urlsplit(url)
    if u.scheme == "https":
        return url.rstrip("/")
    if u.scheme == "http" and (u.hostname or "").lower() in LOOPBACK:
        return url.rstrip("/")
    raise ValueError("coordinator_url must be https:// (plain http only to 127.0.0.1/localhost)")


class CoordClient:
    def __init__(self, url: str, key: str, outbox: Path, opener=None, timeout: float = 8.0):
        if not key:
            raise ValueError("a coordinator_url is set but no key: set coordinator_key_file or GDWS_COORDINATOR_KEY")
        self.url = check_url(url)
        self._key = key
        self.outbox = Path(outbox)
        self.opener = opener or urllib.request.build_opener(urllib.request.HTTPSHandler())
        self.timeout = timeout
        self.backoff_s = 60.0
        self._down_until = 0.0

    def __repr__(self) -> str:      # never show the key
        return f"CoordClient({self.url!r})"

    # ------------------------------------------------------------ transport
    def call(self, method: str, path: str, body: dict | None = None, query: dict | None = None) -> dict:
        url = self.url + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        data = None if body is None else json.dumps(scrub(body)).encode()
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self._key}", "Content-Type": "application/json",
            "User-Agent": "gdws-client/1", "Accept": "application/json"})
        try:
            with self.opener.open(req, timeout=self.timeout) as r:
                raw = r.read()
                return json.loads(raw or b"{}")
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read() or b"{}")
            except (ValueError, OSError):
                payload = {}
            raise CoordError(f"coordinator HTTP {e.code}: {payload.get('error', '')}".strip(), e.code, payload) from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            self._down_until = time.monotonic() + self.backoff_s
            raise CoordError(f"coordinator unreachable: {type(e).__name__}") from None

    # ------------------------------------------------------------ mirror with an outbox
    def mirror(self, method: str, path: str, body: dict) -> dict:
        """Send now if possible (after the queued backlog); otherwise queue it. Returns {sent|queued}.
        After an unreachable error, mirrors go straight to the outbox for backoff_s (tools stay fast while it's down)."""
        if time.monotonic() < self._down_until:
            self._enqueue(method, path, body)
            return {"sent": False, "queued": True, "reason": "coordinator unreachable (backing off)"}
        try:
            self.flush()
            if self.pending():
                raise CoordError("backlog still queued")
            self.call(method, path, body)
            return {"sent": True}
        except CoordError as e:
            if e.status is not None and e.status < 500 and e.status != 429:
                return {"sent": False, "rejected": str(e)}      # a 4xx won't get better by retrying
            self._enqueue(method, path, body)
            return {"sent": False, "queued": True, "reason": str(e)}

    def _enqueue(self, method: str, path: str, body: dict) -> None:
        self.outbox.parent.mkdir(parents=True, exist_ok=True)
        lines = self._read()
        lines.append({"method": method, "path": path, "body": scrub(body)})
        lines = lines[-MAX_OUTBOX:]
        self._write(lines)

    def _read(self) -> list[dict]:
        try:
            return [json.loads(l) for l in self.outbox.read_text(encoding="utf-8").splitlines() if l.strip()]
        except FileNotFoundError:
            return []

    def _write(self, items: list[dict]) -> None:
        tmp = self.outbox.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text("".join(json.dumps(i) + "\n" for i in items), encoding="utf-8")
        os.replace(tmp, self.outbox)

    def pending(self) -> int:
        return len(self._read())

    def flush(self) -> dict:
        items = self._read()
        sent = 0
        while items:
            it = items[0]
            try:
                self.call(it["method"], it["path"], it["body"])
            except CoordError as e:
                if e.status is None or e.status >= 500 or e.status == 429:
                    break                      # still down: keep the rest in order
                # a 4xx: the coordinator will never take it; drop it
            items.pop(0)
            sent += 1
            self._write(items)
        if not items and self.outbox.exists():
            self.outbox.unlink()
        return {"flushed": sent, "pending": len(items)}


def from_config(cfg) -> CoordClient | None:
    if not cfg.coordinator_url:
        return None
    return CoordClient(cfg.coordinator_url, cfg.coordinator_key, cfg.outbox_file)
