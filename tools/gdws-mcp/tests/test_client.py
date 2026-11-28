"""gdws with a coordinator: lane/event/notify mirroring, the outbox when it is down, the fail-closed merge lock and the
queue tools. The coordinator runs in-process on 127.0.0.1 with throwaway keys.
"""
from __future__ import annotations

import json
import socket
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gdws import coord as coordmod  # noqa: E402
from gdws.core import Refused, Workspace  # noqa: E402
from test_coordinator import FakeDiscord, co  # noqa: E402
from test_gdws import commit, git, git_ws, make_ws, register_lane  # noqa: E402


@pytest.fixture
def server(tmp_path):
    store = co.Store(str(tmp_path / "coord.db"), hb_timeout=900)
    disc = FakeDiscord()
    app = co.App(store, co.Notifier(env={"DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1/a"}, opener=disc),
                 per_machine_rpm=100000)
    srv = co.make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    keys = {"desktop": store.add_machine("desktop", ["windows", "iso"]), "laptop": store.add_machine("laptop", ["linux"])}
    yield {"url": f"http://127.0.0.1:{srv.server_address[1]}", "keys": keys, "store": store, "discord": disc}
    srv.shutdown()
    srv.server_close()


def attach(ws: Workspace, url: str, key: str, machine: str = "desktop") -> Workspace:
    ws.cfg.machine = machine
    ws.cfg.coordinator_url = url
    ws.cfg.coordinator_key = key
    ws.coord = coordmod.CoordClient(url, key, ws.cfg.outbox_file)
    ws.ev.on_append = ws._mirror_event
    return ws


def dead_url() -> str:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                         # nothing listens there now
    return f"http://127.0.0.1:{port}"


def test_plain_http_refused_off_loopback():
    with pytest.raises(ValueError, match="https"):
        coordmod.CoordClient("http://coord.example.org", "gdws_x", Path("o.jsonl"))
    assert coordmod.CoordClient("https://coord.example.org/", "gdws_x", Path("o.jsonl")).url == "https://coord.example.org"
    with pytest.raises(ValueError, match="key"):
        coordmod.CoordClient("https://coord.example.org", "", Path("o.jsonl"))
    assert "gdws_x" not in repr(coordmod.CoordClient("https://c.example", "gdws_x", Path("o")))


def test_no_coordinator_by_default(tmp_path):
    ws, _ = make_ws(tmp_path)
    assert ws.coord is None
    with pytest.raises(Refused, match="coordinator"):
        ws.queue_status()


def test_events_and_lane_close_mirror(tmp_path, server):
    ws, procs = make_ws(tmp_path)
    attach(ws, server["url"], server["keys"]["desktop"])
    register_lane(ws, "lane1", ws.cfg.root / "worktrees" / "lane1")
    res = ws.lane_close("lane1")
    assert res["coordinator"] == {"sent": True}
    lanes = server["store"].lanes()
    assert lanes[0]["name"] == "lane1" and lanes[0]["status"] == "closed" and lanes[0]["machine"] == "desktop"
    evs = server["store"].events(0, 100)["events"]
    assert [e["kind"] for e in evs] == ["lane closed"] and evs[0]["data"] == {"lane": "lane1"}
    # local event data (paths) never leaves the machine
    ws.ev.append("disk low", r"E: under 25 GB at C:\Users\Gurek\x", "warn", drive="E:", path=r"C:\Users\Gurek\x")
    ev = server["store"].events(0, 100)["events"][-1]
    assert "Gurek" not in json.dumps(ev) and ev["data"] == {}


def test_lane_open_mirrors(tmp_path, server):
    ws, procs, pub = git_ws(tmp_path)
    attach(ws, server["url"], server["keys"]["laptop"], "laptop")
    out = ws.lane_open("feat", "port/feat")
    assert out["coordinator"] == {"sent": True}
    assert server["store"].lanes()[0] | {"updated": None} == {"name": "feat", "machine": "laptop", "branch": "port/feat",
                                                               "status": "open", "updated": None}


def test_notify_goes_via_coordinator(tmp_path, server):
    ws, _ = make_ws(tmp_path)
    attach(ws, server["url"], server["keys"]["desktop"])
    r = ws.notify("lane x merged for ABCD#123", "ok")
    assert r["sent"] and r["via"] == "coordinator"
    content = server["discord"].posts[-1]["body"]["content"]
    assert "[desktop]" in content and "ABCD#123" not in content


def test_outbox_when_down_then_flush_in_order(tmp_path, server):
    ws, _ = make_ws(tmp_path)
    attach(ws, dead_url(), server["keys"]["desktop"])
    ws.coord.timeout = 2
    register_lane(ws, "lane1", ws.cfg.root / "worktrees" / "lane1")
    r = ws.lane_close("lane1")                         # local work goes on
    assert r["coordinator"]["queued"] and r["freed_bytes"] == 0
    n = ws.notify("hello", "info")
    assert n["queued"] and not n["sent"]
    assert ws.coord.pending() == 3                      # lane closed event, lane registry, notify
    assert server["keys"]["desktop"] not in ws.cfg.outbox_file.read_text()
    ws.coord.url = server["url"]                        # the coordinator is back
    assert ws.coord.flush() == {"flushed": 3, "pending": 0}
    assert not ws.cfg.outbox_file.exists()
    assert server["store"].lanes()[0]["status"] == "closed"
    assert [e["kind"] for e in server["store"].events(0, 100)["events"]] == ["lane closed", "notify"]


def test_merge_fails_closed_when_coordinator_down(tmp_path, server):
    ws, procs = make_ws(tmp_path)
    attach(ws, dead_url(), server["keys"]["desktop"])
    ws.coord.timeout = 2
    register_lane(ws, "m", ws.cfg.root / "worktrees" / "m")
    with pytest.raises(Refused, match="merge lock"):
        ws.merge("m")
    assert procs.calls == []                            # no check, no gate, no push


def test_merge_refused_while_another_machine_holds_lock(tmp_path, server):
    ws, procs = make_ws(tmp_path)
    attach(ws, server["url"], server["keys"]["desktop"])
    server["store"].lock_acquire("laptop", {"lane": "hero", "ttl_s": 600})
    register_lane(ws, "m", ws.cfg.root / "worktrees" / "m")
    with pytest.raises(Refused, match="laptop"):
        ws.merge("m")
    assert procs.calls == []


def test_merge_takes_and_releases_lock(tmp_path, server):
    ws, procs, pub = git_ws(tmp_path)
    attach(ws, server["url"], server["keys"]["desktop"])
    wt = Path(ws.lane_open("m", "port/m")["lane"]["worktree"])
    commit(wt, "a.txt", "feature: thing")
    seen = []
    procs.on_run = lambda cmd, cwd, env: seen.append(server["store"].lock_status())
    res = ws.merge("m")
    assert res["ok"] and res["pushed"], res
    assert seen and all(h and h["machine"] == "desktop" and h["lane"] == "m" for h in seen)
    assert server["store"].lock_status() is None
    assert git(pub, "rev-parse", "rust-port") == git(wt, "rev-parse", "HEAD")


def test_merge_releases_lock_on_failure(tmp_path, server):
    ws, procs, pub = git_ws(tmp_path)
    attach(ws, server["url"], server["keys"]["desktop"])
    wt = Path(ws.lane_open("g", "port/g")["lane"]["worktree"])
    commit(wt, "a.txt", "work")
    procs.rc = 1
    assert not ws.merge("g")["ok"]
    assert server["store"].lock_status() is None


def test_queue_tools_across_two_machines(tmp_path, server):
    ws_d, _ = make_ws(tmp_path / "d")
    ws_l, _ = make_ws(tmp_path / "l")
    attach(ws_d, server["url"], server["keys"]["desktop"])
    attach(ws_l, server["url"], server["keys"]["laptop"], "laptop")
    jid = ws_d.queue_add("test", {"lane": "hero", "cmd": "cargo test -p melee"}, needs=["linux"], weight="light")["id"]
    assert ws_d.queue_claim()["job"] is None             # the desktop lacks `linux`
    job = ws_l.queue_claim()["job"]
    assert job["id"] == jid and job["machine"] == "laptop"
    assert ws_l.queue_update(jid, "progress", "50%")["job"]["progress"] == "50%"
    with pytest.raises(Refused):
        ws_d.queue_update(jid, "finish")
    assert ws_l.queue_update(jid, "finish", "ok", {"passed": 12})["job"]["state"] == "done"
    assert ws_d.queue_status("done")["jobs"][0]["result"] == {"passed": 12}
    ms = {m["name"]: m for m in ws_d.machines()["machines"]}
    assert ms["laptop"]["alive"] and ms["laptop"]["capacity"]["light"] == 2


def test_queue_claim_refused_while_owner_plays(tmp_path, server):
    ws, procs = make_ws(tmp_path)
    attach(ws, server["url"], server["keys"]["desktop"])
    ws.queue_add("build", {"lane": "x"})
    ws.cfg.state.mkdir(parents=True, exist_ok=True)
    ws.cfg.owner_file.write_text(json.dumps({"active": True, "exe": "melee.exe"}))
    procs.images.add("melee.exe")
    assert ws.queue_claim()["job"] is None


def test_watch_once_heartbeats(tmp_path, server):
    ws, _ = make_ws(tmp_path)
    attach(ws, server["url"], server["keys"]["desktop"])
    ws.watch_once()
    ms = {m["name"]: m for m in server["store"].machines()}
    assert ms["desktop"]["alive"] and ms["desktop"]["platform"] == "windows"
