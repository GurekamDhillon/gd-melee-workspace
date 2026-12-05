"""The coordinator, in-process on 127.0.0.1 with throwaway keys. No VPS, no Discord.

  python -m pytest tools/gdws-mcp/tests -q
"""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "coordinator"))
os.environ["GDWS_COORD_QUIET"] = "1"

import coordinator as co  # noqa: E402


class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class FakeDiscord:
    def __init__(self):
        self.posts = []

    def __call__(self, req, timeout=10):
        self.posts.append({"url": req.full_url, "body": json.loads(req.data), "headers": dict(req.headers)})

        class R:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        return R()


@pytest.fixture
def coord(tmp_path):
    clock = Clock()
    store = co.Store(str(tmp_path / "coord.db"), now=clock, hb_timeout=900)
    disc = FakeDiscord()
    notifier = co.Notifier(env={"DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/123/abc-DEF"},
                           opener=disc, now=clock)
    app = co.App(store, notifier, per_machine_rpm=100000, auth_fail_per_10min=20)
    srv = co.make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    keys = {"desktop": store.add_machine("desktop", ["windows", "iso"]),
            "laptop": store.add_machine("laptop", ["linux"])}
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    yield {"url": url, "keys": keys, "store": store, "clock": clock, "discord": disc, "app": app}
    srv.shutdown()
    srv.server_close()


def req(c, method, path, body=None, key="desktop", raw: bytes | None = None, headers=None):
    k = c["keys"].get(key, key) if key else None
    data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
    h = {"Content-Type": "application/json", **(headers or {})}
    if k:
        h["Authorization"] = f"Bearer {k}"
    r = urllib.request.Request(c["url"] + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def beat(c, key, **kw):
    body = {"load": 1.0, "free_gb": 100, "running_jobs": 0, "capacity": {"heavy": 1, "light": 2}, **kw}
    return req(c, "POST", "/v1/heartbeat", body, key=key)


# ======================================================================== auth

def test_health_needs_no_key(coord):
    st, body = req(coord, "GET", "/v1/health", key=None)
    assert st == 200 and body["ok"] is True and "claim-kind" in body["features"]


@pytest.mark.parametrize("key", [None, "nope", "gdws_" + "A" * 43, "Bearer x"])
def test_auth_refused(coord, key):
    st, body = req(coord, "GET", "/v1/machines", key=key)
    assert st == 401 and body == {"error": "unauthorized"}


def test_revoked_key_refused_and_rotate(coord):
    old = coord["keys"]["laptop"]
    assert req(coord, "GET", "/v1/lanes", key="laptop")[0] == 200
    coord["store"].revoke("laptop")
    assert req(coord, "GET", "/v1/lanes", key=old)[0] == 401
    new = coord["store"].rotate("laptop")
    assert req(coord, "GET", "/v1/lanes", key=new)[0] == 200
    assert req(coord, "GET", "/v1/lanes", key=old)[0] == 401


def test_keys_stored_hashed(coord, tmp_path):
    rows = coord["store"].db.execute("SELECT key_hash FROM machines").fetchall()
    raw = (tmp_path / "coord.db").read_bytes()
    for k in coord["keys"].values():
        assert k.encode() not in raw
        assert co.key_hash(k) in {r[0] for r in rows}


def test_auth_failures_rate_limited(coord):
    codes = [req(coord, "GET", "/v1/machines", key="gdws_wrong")[0] for _ in range(25)]
    assert codes[:20] == [401] * 20 and 429 in codes[20:]


def test_per_machine_rate_limit(tmp_path):
    store = co.Store(":memory:")
    key = store.add_machine("m1", [])
    app = co.App(store, co.Notifier(env={}), per_machine_rpm=8)
    h = {"Authorization": f"Bearer {key}"}
    codes = [app.handle("GET", "/v1/lanes", h, b"", "127.0.0.1")[0] for _ in range(5)]
    assert codes[:2] == [200, 200] and 429 in codes


def test_body_cap_and_json_only(coord):
    st, _ = req(coord, "POST", "/v1/events", raw=b'{"kind":"x","text":"' + b"a" * (co.MAX_BODY + 10) + b'"}')
    assert st == 413
    st, _ = req(coord, "POST", "/v1/events", raw=b"kind=x", headers={"Content-Type": "text/plain"})
    assert st == 415
    st, _ = req(coord, "POST", "/v1/events", raw=b"[1,2]")
    assert st == 400


def test_non_loopback_bind_refused_without_tls():
    store = co.Store(":memory:")
    with pytest.raises(SystemExit):
        co.make_server(co.App(store, co.Notifier(env={})), "0.0.0.0", 0)


# ======================================================================== jobs

def test_claim_by_capability(coord):
    st, r = req(coord, "POST", "/v1/jobs", {"kind": "build", "spec": {"lane": "a"}, "needs": ["windows"]}, key="laptop")
    assert st == 200
    beat(coord, "laptop")
    beat(coord, "desktop")
    assert req(coord, "POST", "/v1/jobs/claim", {}, key="laptop")[1]["job"] is None
    job = req(coord, "POST", "/v1/jobs/claim", {}, key="desktop")[1]["job"]
    assert job["id"] == r["id"] and job["machine"] == "desktop" and job["state"] == "claimed"


def test_claim_respects_capacity_and_owner_play(coord):
    for _ in range(3):
        req(coord, "POST", "/v1/jobs", {"kind": "test", "weight": "heavy"})
    beat(coord, "laptop", capacity={"heavy": 2, "light": 0})
    got = [req(coord, "POST", "/v1/jobs/claim", {}, key="laptop")[1]["job"] for _ in range(3)]
    assert [g is not None for g in got] == [True, True, False]
    beat(coord, "desktop", owner_playing=True)
    assert req(coord, "POST", "/v1/jobs/claim", {}, key="desktop")[1]["job"] is None


def test_claim_race_exactly_one_wins(coord):
    """Two machines claiming at once, many times over: every job goes to exactly one of them."""
    n = 40
    for i in range(n):
        req(coord, "POST", "/v1/jobs", {"kind": "test", "weight": "light", "spec": {"i": i}})
    for k in ("desktop", "laptop"):
        beat(coord, k, capacity={"heavy": 0, "light": 8})
    got = {"desktop": [], "laptop": []}
    start = threading.Barrier(2)

    def worker(k):
        start.wait()
        for _ in range(n):
            st, r = req(coord, "POST", "/v1/jobs/claim", {}, key=k)
            assert st == 200
            if r["job"]:
                got[k].append(r["job"]["id"])
                req(coord, "POST", f"/v1/jobs/{r['job']['id']}/finish", {"note": "ok"}, key=k)

    ts = [threading.Thread(target=worker, args=(k,)) for k in got]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    ids = got["desktop"] + got["laptop"]
    assert len(ids) == n and len(set(ids)) == n


def test_claim_race_single_job(coord):
    st, r = req(coord, "POST", "/v1/jobs", {"kind": "merge", "weight": "heavy"})
    for k in ("desktop", "laptop"):
        beat(coord, k)
    out, start = [], threading.Barrier(2)

    def worker(k):
        start.wait()
        out.append(req(coord, "POST", "/v1/jobs/claim", {}, key=k)[1]["job"])

    ts = [threading.Thread(target=worker, args=(k,)) for k in ("desktop", "laptop")]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    winners = [j for j in out if j]
    assert len(winners) == 1 and winners[0]["id"] == r["id"]


def test_only_holder_updates_job(coord):
    jid = req(coord, "POST", "/v1/jobs", {"kind": "build"})[1]["id"]
    beat(coord, "laptop")
    req(coord, "POST", "/v1/jobs/claim", {}, key="laptop")
    assert req(coord, "POST", f"/v1/jobs/{jid}/finish", {}, key="desktop")[0] == 409
    st, r = req(coord, "POST", f"/v1/jobs/{jid}/fail", {"note": "rc=101", "result": {"rc": 101}}, key="laptop")
    assert st == 200 and r["job"]["state"] == "failed" and r["job"]["result"] == {"rc": 101}


def test_release_on_heartbeat_timeout(coord):
    jid = req(coord, "POST", "/v1/jobs", {"kind": "build"})[1]["id"]
    beat(coord, "laptop")
    assert req(coord, "POST", "/v1/jobs/claim", {}, key="laptop")[1]["job"]["id"] == jid
    coord["clock"].t += 1000        # past hb_timeout (900 s) with no word from the laptop
    beat(coord, "desktop")
    jobs = req(coord, "GET", "/v1/jobs?state=queued")[1]["jobs"]
    assert [j["id"] for j in jobs] == [jid] and jobs[0]["attempts"] == 1
    assert req(coord, "POST", "/v1/jobs/claim", {}, key="desktop")[1]["job"]["id"] == jid
    kinds = [e["kind"] for e in req(coord, "GET", "/v1/events?since=0")[1]["events"]]
    assert "job released" in kinds


def test_job_fails_after_max_attempts(coord):
    jid = req(coord, "POST", "/v1/jobs", {"kind": "build"})[1]["id"]
    for _ in range(3):
        beat(coord, "laptop")
        req(coord, "POST", "/v1/jobs/claim", {}, key="laptop")
        coord["clock"].t += 1000
        coord["store"].release_stale()
    j = [x for x in req(coord, "GET", "/v1/jobs")[1]["jobs"] if x["id"] == jid][0]
    assert j["state"] == "failed"


def test_bad_job_fields_refused(coord):
    assert req(coord, "POST", "/v1/jobs", {"kind": "Rm -rf"})[0] == 400
    assert req(coord, "POST", "/v1/jobs", {"kind": "build", "weight": "huge"})[0] == 400
    assert req(coord, "POST", "/v1/jobs", {"kind": "build", "needs": ["Windows!"]})[0] == 400
    assert req(coord, "POST", "/v1/jobs", {"kind": "build", "spec": {"x": "a" * 300, "y": ["b" * 300] * 30}})[0] == 413


# ======================================================================== merge lock

def test_merge_lock_one_holder(coord):
    st, r = req(coord, "POST", "/v1/merge-lock/acquire", {"lane": "hero", "ttl_s": 600}, key="laptop")
    assert r["ok"] and r["holder"]["machine"] == "laptop"
    st, r = req(coord, "POST", "/v1/merge-lock/acquire", {"lane": "other"}, key="desktop")
    assert not r["ok"] and r["holder"]["lane"] == "hero"
    assert req(coord, "POST", "/v1/merge-lock/release", {"lane": "hero"}, key="desktop")[0] == 409
    assert req(coord, "POST", "/v1/merge-lock/release", {"lane": "hero"}, key="laptop")[1]["ok"]
    assert req(coord, "POST", "/v1/merge-lock/acquire", {"lane": "other"}, key="desktop")[1]["ok"]


def test_merge_lock_ttl_expiry(coord):
    assert req(coord, "POST", "/v1/merge-lock/acquire", {"lane": "hero", "ttl_s": 60}, key="laptop")[1]["ok"]
    coord["clock"].t += 59
    assert not req(coord, "POST", "/v1/merge-lock/acquire", {"lane": "x"}, key="desktop")[1]["ok"]
    coord["clock"].t += 2
    r = req(coord, "POST", "/v1/merge-lock/acquire", {"lane": "x"}, key="desktop")[1]
    assert r["ok"] and r["holder"]["machine"] == "desktop"
    assert req(coord, "GET", "/v1/merge-lock")[1]["holder"]["lane"] == "x"


def test_merge_lock_race(coord):
    out, start = [], threading.Barrier(2)

    def worker(k):
        start.wait()
        out.append(req(coord, "POST", "/v1/merge-lock/acquire", {"lane": k}, key=k)[1]["ok"])

    ts = [threading.Thread(target=worker, args=(k,)) for k in ("desktop", "laptop")]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert sorted(out) == [False, True]


# ======================================================================== lanes, events, notify

def test_lane_registry(coord):
    assert req(coord, "POST", "/v1/lanes", {"name": "hero", "branch": "port/hero", "status": "open"}, key="laptop")[0] == 200
    assert req(coord, "POST", "/v1/lanes", {"name": "hero", "branch": "port/x", "status": "open"})[0] == 409
    assert req(coord, "POST", "/v1/lanes", {"name": "Bad Name", "branch": "x"})[0] == 400
    assert req(coord, "POST", "/v1/lanes", {"name": "ok", "branch": "../../etc"})[0] == 400
    req(coord, "POST", "/v1/lanes", {"name": "hero", "branch": "port/hero", "status": "closed"}, key="laptop")
    lanes = req(coord, "GET", "/v1/lanes")[1]["lanes"]
    assert lanes == [{"name": "hero", "machine": "laptop", "branch": "port/hero", "status": "closed",
                      "updated": lanes[0]["updated"]}]


def test_events_append_and_since(coord):
    s1 = req(coord, "POST", "/v1/events", {"kind": "lane opened", "text": "lane a opened", "data": {"lane": "a"}})[1]["seq"]
    req(coord, "POST", "/v1/events", {"kind": "disk low", "level": "warn", "text": "E: low"}, key="laptop")
    r = req(coord, "GET", f"/v1/events?since={s1}")[1]
    assert [e["kind"] for e in r["events"]] == ["disk low"] and r["events"][0]["machine"] == "laptop"
    assert r["next"] == r["events"][-1]["seq"]
    assert req(coord, "GET", f"/v1/events?since={r['next']}")[1] == {"events": [], "next": r["next"]}
    assert req(coord, "POST", "/v1/events", {"kind": "x", "level": "fatal"})[0] == 400


TAGGY = r"lane x: beat ABCD#123 and FOX#7 at C:\Users\Gurek\melee\a.slp, /home/gd/melee_replays/s1/Game_1.slp, ~/x, " \
        r"\\nas\share\d, disc E:/iso/GALE01.iso, ping @everyone <@123> mail a.b@c.com"


@pytest.mark.parametrize("bad", ["ABCD#123", "FOX#7", "Gurek", "/home/gd", "melee_replays", ".slp", ".iso",
                                 "@everyone", "<@123>", "a.b@c.com", "\\\\nas", "~/x"])
def test_events_strip_tags_and_paths(coord, bad):
    seq = req(coord, "POST", "/v1/events", {"kind": "note", "text": TAGGY, "data": {"lane": "x", "path": "/home/gd/a"}})[1]["seq"]
    ev = req(coord, "GET", f"/v1/events?since={seq - 1}")[1]["events"][0]
    assert bad not in ev["text"]
    assert ev["data"] == {"lane": "x"}
    assert "<code>" in ev["text"] and "<path>" in ev["text"]


def test_job_spec_scrubbed(coord):
    spec = {"lane": "hero", "branch": "port/hero", "note": "for ABCD#123 from /home/gd/melee_rust", "path": "C:\\Users\\Gurek\\x"}
    jid = req(coord, "POST", "/v1/jobs", {"kind": "build", "spec": spec, "note": "replay Game_20261128.slp"})[1]["id"]
    j = [x for x in req(coord, "GET", "/v1/jobs")[1]["jobs"] if x["id"] == jid][0]
    blob = json.dumps(j)
    for bad in ("ABCD#123", "/home/gd", "Gurek", ".slp"):
        assert bad not in blob
    assert j["spec"]["lane"] == "hero" and j["spec"]["branch"] == "port/hero"


def test_notify_fans_out_scrubbed(coord):
    st, r = req(coord, "POST", "/v1/notify", {"text": "laptop build done for ABCD#123 at /home/gd/x @here", "level": "ok"},
                key="laptop")
    assert st == 200 and r["sent"]
    post = coord["discord"].posts[-1]
    content = post["body"]["content"]
    assert post["url"].startswith("https://discord.com/api/webhooks/")
    assert post["body"]["allowed_mentions"] == {"parse": []}
    assert "[laptop]" in content and "ABCD#123" not in content and "/home/gd" not in content and "@here" not in content


def test_notify_unconfigured_and_limited(tmp_path):
    store = co.Store(":memory:")
    key = store.add_machine("m1", [])
    h = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    app = co.App(store, co.Notifier(env={}))
    st, r = app.handle("POST", "/v1/notify", h, b'{"text":"hi"}', "127.0.0.1")
    assert st == 200 and not r["sent"] and "not configured" in r["reason"]
    disc = FakeDiscord()
    app = co.App(store, co.Notifier(env={"DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1/a"}, opener=disc,
                                    per_hour=3))
    sent = [app.handle("POST", "/v1/notify", h, b'{"text":"hi"}', "127.0.0.1")[1]["sent"] for _ in range(5)]
    assert sent == [True, True, True, False, False]


def test_bad_webhook_url_ignored():
    n = co.Notifier(env={"DISCORD_WEBHOOK_URL": "https://evil.example/api/webhooks/1/a"})
    assert not n.configured


def test_machines_listing(coord):
    beat(coord, "laptop", platform="linux", caps=["linux"])
    ms = {m["name"]: m for m in req(coord, "GET", "/v1/machines")[1]["machines"]}
    assert ms["laptop"]["alive"] and ms["laptop"]["platform"] == "linux" and ms["laptop"]["caps"] == ["linux"]
    assert "key_hash" not in json.dumps(ms)


def test_admin_cli(tmp_path, capsys):
    db = str(tmp_path / "c.db")
    assert co.main(["--db", db, "machine", "add", "desktop", "--caps", "windows,iso"]) == 0
    key = capsys.readouterr().out.strip().splitlines()[-1]
    assert key.startswith("gdws_")
    assert co.main(["--db", db, "machine", "add", "desktop"]) == 1
    assert co.main(["--db", db, "machine", "revoke", "desktop"]) == 0
    assert co.Store(db).auth(key) is None
    assert co.main(["--db", db, "lock", "status"]) == 0
