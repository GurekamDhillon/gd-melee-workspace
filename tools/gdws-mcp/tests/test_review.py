"""agy review (docs/review.md): the queue, model choice, prompts, result extraction and soft-denial detection. agy is
mocked: a fake process layer writes stream-json files; nothing here runs agy, the game or the network.

  python -m pytest tools/gdws-mcp/tests/test_review.py -q
"""
from __future__ import annotations

import json
import shutil
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gdws import review as rv  # noqa: E402
from gdws.core import Refused  # noqa: E402
from gdws.store import read_json  # noqa: E402
from test_client import attach  # noqa: E402
from test_coordinator import FakeDiscord, co  # noqa: E402
from test_gdws import FakeProcs, commit, git, git_ws, make_ws, touch  # noqa: E402

SAMPLE = Path(__file__).parent / "data" / "agy_stream_sample.jsonl"    # a real run, trimmed
DENIAL = ('jetski: no output produced \u2014 a tool required the "command" permission that headless mode cannot '
          'prompt for, so it was auto-denied. Add an allow-rule under permissions.allow in settings.json')


def write_stream(path: Path, text: str, status: str = "SUCCESS", result_event: bool = True, narration: str = "Reading files") -> None:
    ev = [{"event": "init", "init": {"model": "m"}},
          {"event": "step_update", "step_update": {"step_index": 3, "state": "ACTIVE", "step_type": "agent_response", "text_delta": narration}}]
    for i in range(0, len(text), 40):
        ev.append({"event": "step_update", "step_update": {"step_index": 9, "state": "ACTIVE", "step_type": "agent_response",
                                                           "text_delta": text[i:i + 40]}})
    if result_event:
        ev.append({"event": "result", "result": {"status": status, "response": text}})
    Path(path).write_text("".join(json.dumps(e) + "\n" for e in ev), encoding="utf-8")


class FakeChild:
    def __init__(self, rc=0):
        self.rc = rc

    def poll(self):
        return self.rc

    def kill(self):
        pass


class AgyProcs(FakeProcs):
    """FakeProcs whose start_split plays a canned agy run: behaviour[model] = dict(text, err, rc, status, result_event)."""

    def __init__(self):
        super().__init__()
        self.agy_calls: list[dict] = []
        self.behaviour: dict[str, dict] = {}
        self.default = {"text": "Finding 1\nSeverity: low\n\nSEVERITY-SUMMARY: high=0 medium=0 low=1"}

    def start_split(self, cmd, cwd, env, out, err):
        self.agy_calls.append({"cmd": list(cmd), "cwd": str(cwd)})
        b = {**self.default, **self.behaviour.get(cmd[cmd.index("--model") + 1], {})}
        if b.get("raw") is not None:
            Path(out).write_text(b["raw"], encoding="utf-8")
        elif b.get("text") is not None:
            write_stream(out, b["text"], b.get("status", "SUCCESS"), b.get("result_event", True))
        else:
            Path(out).write_text("", encoding="utf-8")
        Path(err).write_text(b.get("err", ""), encoding="utf-8")
        return FakeChild(b.get("rc", 0))


def make_review_ws(tmp_path, git_repo: bool = False):
    if git_repo:
        ws, _, pub = git_ws(tmp_path)
    else:
        ws, _ = make_ws(tmp_path)
    ws.procs = AgyProcs()
    agy = tmp_path / "agy-bin" / "agy"
    touch(agy, b"fake")
    ws.cfg.agy_path = str(agy)
    ws.cfg.capabilities = ["windows", "iso", "review"]
    # Pin the models the runner tests' fake agy answers for (the defaults follow the usage budget).
    ws.cfg.review_models = {"code": ["gemini-4-hydrogen-xhigh"], "risky": ["gemini-4-hydrogen-xhigh", "gemini-4-carbon-high"],
                            "plan": ["gemini-4-neon-xhigh"], "write-plan": ["gemini-4-carbon-high"]}
    ws._reviewer = rv.Reviewer(ws, sleep=lambda s: None)
    ws._reviewer.poll_s = 0
    ws.notified = []
    ws.notify = lambda text, level="info": ws.notified.append((level, text)) or {"sent": True}
    return ws


def branch_with_change(ws, name="port/feat", fname="rust/a.rs", body="fn a() {}\n"):
    repo = ws.cfg.game_repo
    git(repo, "checkout", "-q", "-b", name)
    commit(repo, fname, body)
    git(repo, "checkout", "-q", "rust-port")
    return repo


# ======================================================================== models

def test_default_models_per_kind(tmp_path):
    ws = make_review_ws(tmp_path)
    ws.cfg.review_models = {}
    assert rv.models_for(ws.cfg, "code") == ["gemini-4-hydrogen-high"]
    assert rv.models_for(ws.cfg, "risky") == ["gemini-4-hydrogen-xhigh"]
    assert rv.models_for(ws.cfg, "plan") == ["gemini-4-neon-high"]
    assert rv.models_for(ws.cfg, "write-plan") == ["gemini-4-carbon-high"]
    with pytest.raises(rv.ReviewRefused):
        rv.models_for(ws.cfg, "other")


def test_models_come_from_config_and_argon_is_never_used(tmp_path):
    ws = make_review_ws(tmp_path)
    ws.cfg.review_models = {"code": ["gemini-4-neon-high"]}
    assert rv.models_for(ws.cfg, "code") == ["gemini-4-neon-high"]
    assert rv.models_for(ws.cfg, "plan") == ["gemini-4-neon-high"]     # unlisted kinds keep the default
    for bad in ("gemini-4-argon-high", "gemini-pro-orchestrator-argon", "GEMINI-4-ARGON-LOW"):
        ws.cfg.review_models = {"code": [bad]}
        with pytest.raises(rv.ReviewRefused, match="Argon"):
            rv.models_for(ws.cfg, "code")
        with pytest.raises(rv.ReviewRefused):
            rv.agy_command("agy", "p", bad, 1800)
    assert not any("argon" in m for ms in rv.DEFAULT_MODELS.values() for m in ms)


def test_review_models_from_env_and_toml(tmp_path):
    from gdws import config
    c = config.load(root=tmp_path, env={"GDWS_REVIEW_MODELS": json.dumps({"code": ["a-b"], "risky": "x-y,z-w"})},
                    platform="linux", config_file=tmp_path / "none.toml")
    assert c.review_models == {"code": ["a-b"], "risky": ["x-y", "z-w"]}
    f = tmp_path / "c.toml"
    f.write_text('[gdws.review_models]\nplan = ["gemini-4-neon-xhigh"]\n', encoding="utf-8")
    assert config.load(root=tmp_path, env={}, platform="linux", config_file=f).review_models == {"plan": ["gemini-4-neon-xhigh"]}


def test_agy_command_is_the_proven_one():
    cmd = rv.agy_command("agy", "the prompt", "gemini-4-neon-xhigh", 1800)
    assert cmd == ["agy", "-p", "the prompt", "--model", "gemini-4-neon-xhigh", "--settings", rv.SETTINGS_JSON,
                   "--output-format", "stream-json", "--print-timeout", "1800s"]
    assert json.loads(rv.SETTINGS_JSON) == {"permissions": {"allow": [
        "command(git diff)", "command(git log)", "command(git show)", "command(git status)", "command(git grep)",
        "command(rg)", "command(grep)", "command(regex:git (diff|log|show|status|grep)( .*)?)"]}}
    assert "--mode" not in cmd and "--dangerously-skip-permissions" not in cmd


# ======================================================================== targets and the privacy filter

@pytest.mark.parametrize("target,kind,form", [
    ("port/waitbox", "code", "branch"), ("port/waitbox", "risky", "branch"), ("release-1", "code", "branch"),
    ("abc123..def456", "code", "range"), ("rust-port...port/x", "risky", "range"),
    ("docs/plans/x.md", "plan", "file"), ("tools/a.py", "code", "file"), ("E:/Projects/x/plan.md", "plan", "file"),
    ("C:\\a\\b.md", "plan", "file"),
    ("port/x:docs/plans/x.md", "plan", "branchfile"), ("-", "write-plan", "none"), ("anything", "write-plan", "none")])
def test_parse_target_forms(target, kind, form):
    assert rv.parse_target(target, kind)["form"] == form


@pytest.mark.parametrize("target", ["", "-rf", "a b;c", "x:../etc/passwd", "feat:/abs.md", "a..", "..b", "a\nb"])
def test_parse_target_refuses(target):
    with pytest.raises(rv.ReviewRefused):
        rv.parse_target(target, "code")


def test_secrets_and_tags_in_the_brief():
    key = "gdws_" + "A1b2C3d4" * 4
    for bad in (f"use {key} to log in", "DISCORD_BOT_TOKEN=" + "x" * 30, "Authorization: Bearer " + "a" * 40,
                "-----BEGIN RSA PRIVATE " + "KEY-----", 'api_key = "' + "k" * 30 + '"'):
        with pytest.raises(rv.ReviewRefused, match="secret"):
            rv.clean_focus(bad)
    assert rv.clean_focus("check ABCD#123 and xyz#9 please") == "check <code> and <code> please"
    assert rv.scan_secrets("nothing to see, user.json is just a name") is None
    with pytest.raises(rv.ReviewRefused, match="max"):
        rv.clean_focus("x" * 7000)


def test_brief_travels_as_ascii_lines():
    lines = rv.to_lines("caf\u00e9 " + "word " * 120 + "\nsecond line")
    assert all(len(l) <= rv.LINE_CHARS for l in lines) and lines[-1] == "second line"
    assert all(l.isascii() for l in lines)
    with pytest.raises(rv.ReviewRefused, match="too long"):
        rv.to_lines("line\n" * 100)


def test_sensitive_paths():
    for p in ("user.json", "a/b/User.JSON", ".env", "scratch/.env-discord", "x/game.iso", "r/a.slp", "r/b.SLPZ"):
        assert rv.sensitive_path(p), p
    for p in ("rust/src/replay.rs", "docs/user-json.md", "src/environment.rs"):
        assert rv.sensitive_path(p) is None, p


# ======================================================================== prompts

@pytest.mark.parametrize("kind", rv.KINDS)
def test_prompt_per_kind(tmp_path, kind):
    root = tmp_path / "ws"
    touch(root / "CLAUDE.md", b"x")
    touch(root / "tools" / "CLAUDE.md", b"x")
    repo = root / "melee"
    touch(repo / "CLAUDE.md", b"x")
    touch(repo / "docs" / "rust-port" / "STATUS.md", b"x")
    touch(repo / "docs" / "rust-port" / "notes" / "snapshots.md", b"x")
    ctx = {"target": "port/x", "artifact": str(tmp_path / "diff.patch"), "cwd": str(repo), "root": str(root), "repo": str(repo),
           "base": "pub/rust-port", "focus": "look at the timeout", "note": "NOTE-LINE"}
    p = rv.build_prompt(kind, ctx)
    assert "{{" not in p
    assert str(root / "CLAUDE.md") in p and str(repo / "docs" / "rust-port" / "STATUS.md") in p
    assert str(repo / "AGENTS.md") not in p                   # only paths that exist are named
    assert "READ-ONLY" in p and "file:line" in p and "Severity:" in p and "SEVERITY-SUMMARY" in p
    assert "look at the timeout" in p and "NOTE-LINE" in p
    assert "user.json" in p                                    # told not to open it
    if kind in ("code", "risky", "plan"):
        assert str(tmp_path / "diff.patch") in p
    if kind == "risky":
        assert str(repo / "docs" / "rust-port" / "notes" / "snapshots.md") in p and "rollback" in p.lower()
    if kind == "write-plan":
        assert "WRITE a plan" in p


def test_prompt_with_a_leftover_placeholder_is_refused(tmp_path):
    pd = tmp_path / "p"
    pd.mkdir()
    (pd / "_common.md").write_text("{{ROOT}}", encoding="utf-8")
    (pd / "code.md").write_text("{{COMMON}} {{NOPE}}", encoding="utf-8")
    with pytest.raises(rv.ReviewRefused, match="placeholders"):
        rv.build_prompt("code", {"root": str(tmp_path)}, pd)


# ======================================================================== stream extraction

def test_extract_from_a_recorded_run():
    info = rv.extract_stream(SAMPLE)
    assert info["source"] == "result" and info["status"] == "SUCCESS" and info["steps"] > 5
    assert info["text"].startswith("Reading the full notes")
    assert len(info["text"]) > 5000
    assert info["tool_denied"] == 0                             # the recorded TOOL_ERROR is "file does not exist", not a denial
    assert not rv.soft_denied("", info, info["text"])


def test_extract_falls_back_to_the_final_steps_deltas(tmp_path):
    full = rv.extract_stream(SAMPLE)["text"]
    no_result = tmp_path / "noresult.jsonl"
    no_result.write_text("".join(l for l in SAMPLE.read_text(encoding="utf-8").splitlines(True)
                                 if '"event": "result"' not in l), encoding="utf-8")
    info = rv.extract_stream(no_result)
    assert info["source"] == "deltas" and info["text"] == full.strip()   # the narration steps are not mixed in


def test_extract_tolerates_garbage_and_missing_files(tmp_path):
    p = tmp_path / "x.jsonl"
    write_stream(p, "hello world", result_event=False)
    p.write_text("not json\n{broken\n\ufeff" + p.read_text(encoding="utf-8") + "\n[1,2]\n", encoding="utf-8")
    info = rv.extract_stream(p)
    assert info["text"] == "hello world" and info["source"] == "deltas"
    assert rv.extract_stream(tmp_path / "missing")["text"] is None
    (tmp_path / "empty").write_text("")
    assert rv.extract_stream(tmp_path / "empty")["text"] is None


def test_result_event_wins_over_deltas(tmp_path):
    p = tmp_path / "x.jsonl"
    write_stream(p, "from deltas")
    lines = p.read_text(encoding="utf-8").splitlines()
    lines[-1] = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "from result"}})
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert rv.extract_stream(p)["text"] == "from result"


# ======================================================================== soft denial

def test_soft_denial_signs():
    clean = {"tool_denied": 0}
    assert rv.soft_denied(DENIAL, clean)
    assert rv.soft_denied("some noise\n" + DENIAL.upper(), clean)
    assert rv.soft_denied("", clean, DENIAL)                    # the message as the whole output
    assert rv.soft_denied("", {"tool_denied": 1})
    assert not rv.soft_denied("exit 0\ndone\n", clean, "A normal review that mentions permissions in a diff.")
    assert not rv.soft_denied("", clean, "x" * 1000 + DENIAL)   # only the head of the text counts


def test_a_denied_tool_step_is_counted(tmp_path):
    p = tmp_path / "x.jsonl"
    p.write_text(json.dumps({"event": "step_update", "step_update": {"step_index": 4, "state": "ERROR", "step_type": "tool",
                                                                      "tool_info": {"error": {"type": "PERMISSION_DENIED", "message": "x"}}}}) + "\n"
                 + json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "r"}}) + "\n", encoding="utf-8")
    assert rv.extract_stream(p)["tool_denied"] == 1


def test_severity_counts():
    assert rv.parse_severity("a\nSEVERITY-SUMMARY: high=2 medium=1 low=0\n")["high"] == 2
    assert rv.parse_severity("SEVERITY-SUMMARY: high=0, medium=3, low=4")["medium"] == 3
    t = "1. x\nSeverity: High\n2. y\n**Severity:** medium\n3. z\n- Severity: low\nNo high-severity issue elsewhere."
    s = rv.parse_severity(t)
    assert (s["high"], s["medium"], s["low"], s["source"]) == (1, 1, 1, "lines")
    assert rv.parse_severity("nothing here") == {"high": 0, "medium": 0, "low": 0, "source": "lines"}
    assert rv.parse_severity("SEVERITY-SUMMARY: high=9 medium=0 low=0\nlater\nSEVERITY-SUMMARY: high=1 medium=0 low=0")["high"] == 1


def test_digest_is_short_ascii_and_marks_truncation():
    text = "\n".join(f"finding {i} \u2014 " + "w" * 150 for i in range(200))
    d = rv.digest_lines([("m1", text), ("m2", "short")])
    assert len(d) <= rv.DIGEST_LINES + 2 and sum(len(x) for x in d) < 8000
    assert all(x.isascii() and len(x) <= rv.LINE_CHARS for x in d)
    assert any("truncated" in x for x in d) and "== m2" in d


# ======================================================================== the slot pool

def test_slot_pool_caps_concurrency(tmp_path):
    alive = {1, 2, 3}
    pool = rv.SlotPool(tmp_path / "slots", 2, lambda pid: pid in alive, 3600)
    a, b = pool.try_acquire("a", 1), pool.try_acquire("b", 2)
    assert {a, b} == {0, 1} and pool.try_acquire("c", 3) is None and pool.held() == 2
    pool.release(a, "wrong-owner")
    assert pool.try_acquire("c", 3) is None
    pool.release(a, "a")
    assert pool.try_acquire("c", 3) == a


def test_slot_pool_takes_over_dead_and_stale(tmp_path):
    clock = [1000.0]
    alive = {1, 2}
    pool = rv.SlotPool(tmp_path / "slots", 2, lambda pid: pid in alive, 100, now=lambda: clock[0])
    alive.add(3)
    pool.try_acquire("a", 1)
    pool.try_acquire("b", 2)
    assert pool.try_acquire("c", 3) is None
    alive.update({4, 5})
    alive.discard(1)                                        # a's process died
    assert pool.try_acquire("c", 3) == 0
    clock[0] += 500                                         # b is alive but older than the run timeout
    assert pool.try_acquire("d", 4) is not None and pool.try_acquire("e", 5) is not None


def test_slot_pool_is_safe_across_threads(tmp_path):
    pool = rv.SlotPool(tmp_path / "slots", 2, lambda pid: True, 3600)
    got = []
    ts = [threading.Thread(target=lambda i=i: got.append(pool.try_acquire(f"o{i}", 100 + i))) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(g for g in got if g is not None) == [0, 1] and got.count(None) == 6


# ======================================================================== the local queue and a full run

def test_local_request_queues_and_spawns_one_runner(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    branch_with_change(ws)
    out = ws.review("port/feat", "code", "check the new fn")
    rid = out["id"]
    assert out["via"] == "local" and rid.startswith("rv-") and out["models"] == ["gemini-4-hydrogen-xhigh"]
    d = ws.cfg.review_dir / rid
    assert read_json(d / "request.json", {})["focus"] == "check the new fn"
    spawns = [c for c in ws.procs.calls if c.get("spawn")]
    assert len(spawns) == 1 and "review_run" in spawns[0]["cmd"] and json.loads(spawns[0]["cmd"][-1]) == {"id": rid}
    assert ws.review_status(rid)["state"] == "running"
    assert ws.review_work()["started"] == []                  # not started twice
    assert ws.review_status(rid)["kind"] == "code"


def test_full_run_code_review(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    repo = branch_with_change(ws)
    rid = ws.review("port/feat", "code")["id"]
    res = ws.review_run(rid)
    assert res["state"] == "done" and res["low"] == 1 and res["high"] == 0
    d = ws.cfg.review_dir / rid
    assert (d / "gemini-4-hydrogen-xhigh.jsonl").is_file() and (d / "gemini-4-hydrogen-xhigh.err").is_file()
    diff = (d / "diff.patch").read_text(encoding="utf-8")
    assert "rust/a.rs" in diff and "fn a()" in diff
    call = ws.procs.agy_calls[0]
    assert call["cmd"][0] == ws.cfg.agy_path and "--dangerously-skip-permissions" not in call["cmd"]
    assert str(d / "diff.patch") in call["cmd"][2] and call["cwd"] == str(repo)   # no worktree for it: the repo
    assert "Severity: low" in ws.review_result(rid)["text"]
    ev = [e for e in ws.events()["events"] if e["kind"] == "review_done"]
    assert len(ev) == 1 and "done" in ev[0]["text"] and rid in ev[0]["text"] and ev[0]["level"] == "ok"
    assert ws.notified == []                                   # code reviews never alert
    assert read_json(d / "result.json", {})["state"] == "done"


def test_run_uses_the_branchs_worktree(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    repo = ws.cfg.game_repo
    wt = tmp_path / "wt-feat"
    git(repo, "worktree", "add", "-q", "-b", "port/wt", str(wt), "rust-port")
    commit(wt, "rust/w.rs", "fn w() {}\n")
    rid = ws.review("port/wt", "code")["id"]
    ws.review_run(rid)
    assert ws.procs.agy_calls[0]["cwd"] == str(wt)


def test_merged_branch_reviews_its_tip_and_says_so(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    repo = ws.cfg.game_repo
    commit(repo, "rust/m.rs", "fn m() {}\n")                   # rust-port itself moves on: the branch is merged
    git(repo, "push", "-q", "pub", "rust-port")
    git(repo, "branch", "port/merged")
    rid = ws.review("port/merged", "code")["id"]
    res = ws.review_run(rid)
    assert res["state"] == "done"
    assert "already merged" in read_json(ws.cfg.review_dir / rid / "result.json", {})["note"]
    assert "fn m()" in (ws.cfg.review_dir / rid / "diff.patch").read_text(encoding="utf-8")


def test_range_target(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    repo = ws.cfg.game_repo
    a = git(repo, "rev-parse", "HEAD")
    commit(repo, "rust/r.rs", "fn r() {}\n")
    rid = ws.review(f"{a}..HEAD", "code")["id"]
    assert ws.review_run(rid)["state"] == "done"
    assert "fn r()" in (ws.cfg.review_dir / rid / "diff.patch").read_text(encoding="utf-8")


def test_diff_leaves_out_secret_and_data_files_and_refuses_secrets(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    repo = ws.cfg.game_repo
    git(repo, "checkout", "-q", "-b", "port/leaky")
    touch(repo / "user.json", b'{"tag": "ABC#123"}')
    touch(repo / "sub" / ".env.local", b"A=1")
    touch(repo / "r" / "game.slp", b"x")
    commit(repo, "rust/ok.rs", "fn ok() {}\n")
    git(repo, "checkout", "-q", "rust-port")
    rid = ws.review("port/leaky", "code")["id"]
    ws.review_run(rid)
    diff = (ws.cfg.review_dir / rid / "diff.patch").read_text(encoding="utf-8")
    assert "fn ok()" in diff and "ABC#123" not in diff and ".env.local" not in diff and "game.slp" not in diff
    # a secret in the code: nothing is run, the review fails naming the pattern but not the value
    key = "gdws_" + "Zy9x8W7v" * 4
    branch_with_change(ws, "port/key", "rust/k.rs", f'const K: &str = "{key}";\n')
    n = len(ws.procs.agy_calls)
    rid2 = ws.review("port/key", "code")["id"]
    res = ws.review_run(rid2)
    assert res["state"] == "failed" and len(ws.procs.agy_calls) == n
    txt = (ws.cfg.review_dir / rid2 / "result.md").read_text(encoding="utf-8")
    assert "coordinator key" in txt and key not in txt


def test_prompt_never_carries_the_diff_or_secrets(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    branch_with_change(ws, body="fn unique_marker_fn() {}\n")
    rid = ws.review("port/feat", "code", "ping ABCD#123")["id"]
    ws.review_run(rid)
    p = ws.procs.agy_calls[0]["cmd"][2]
    assert "unique_marker_fn" not in p and "ABCD#123" not in p and "<code>" in p


def test_risky_runs_two_models_and_alerts_on_high(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    branch_with_change(ws)
    ws.procs.behaviour["gemini-4-carbon-high"] = {"text": "1. desync\nSeverity: high\n\nSEVERITY-SUMMARY: high=1 medium=0 low=0"}
    rid = ws.review("port/feat", "risky")["id"]
    res = ws.review_run(rid)
    assert sorted(c["cmd"][c["cmd"].index("--model") + 1] for c in ws.procs.agy_calls) == \
        ["gemini-4-carbon-high", "gemini-4-hydrogen-xhigh"]
    assert res["state"] == "done" and res["high"] == 1 and res["low"] == 1
    assert ws.notified == [("action", ws.notified[0][1])] and rid in ws.notified[0][1] and "1 high" in ws.notified[0][1]
    assert "/" not in ws.notified[0][1]                         # nothing from the review text, no paths
    text = ws.review_result(rid)["text"]
    assert "## gemini-4-carbon-high (done)" in text and "## gemini-4-hydrogen-xhigh (done)" in text


def test_risky_without_a_high_finding_is_quiet_and_other_kinds_never_alert(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    branch_with_change(ws)
    ws.review_run(ws.review("port/feat", "risky")["id"])
    assert ws.notified == []
    ws.procs.default = {"text": "x\nSEVERITY-SUMMARY: high=3 medium=0 low=0"}
    ws.review_run(ws.review("port/feat", "code")["id"])
    assert ws.notified == []


def test_soft_denial_marks_the_review_incomplete(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    branch_with_change(ws)
    ws.procs.behaviour["gemini-4-hydrogen-xhigh"] = {"text": "partial\nSEVERITY-SUMMARY: high=0 medium=0 low=0", "err": DENIAL}
    rid = ws.review("port/feat", "code")["id"]
    res = ws.review_run(rid)
    assert res["state"] == "incomplete"
    r = ws.review_result(rid)
    assert r["state"] == "incomplete" and "INCOMPLETE" in r["text"] and "soft-denied" in r["text"]
    ev = [e for e in ws.events()["events"] if e["kind"] == "review_done"][0]
    assert ev["level"] == "warn" and "incomplete" in ev["text"]


def test_soft_denial_with_no_output_at_all(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    branch_with_change(ws)
    ws.procs.behaviour["gemini-4-hydrogen-xhigh"] = {"text": None, "err": DENIAL, "rc": 0}
    res = ws.review_run(ws.review("port/feat", "code")["id"])
    assert res["state"] == "incomplete"


def test_failures(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    branch_with_change(ws)
    ws.procs.behaviour["gemini-4-hydrogen-xhigh"] = {"text": None, "err": "boom\n", "rc": 2}
    res = ws.review_run(ws.review("port/feat", "code")["id"])
    assert res["state"] == "failed"
    ev = [e for e in ws.events()["events"] if e["kind"] == "review_done"][-1]
    assert ev["level"] == "error"
    res = ws.review_run(ws.review("port/nope", "code")["id"])          # an unknown branch
    assert res["state"] == "failed" and "cannot find" in (ws.cfg.review_dir / res["id"] / "result.md").read_text(encoding="utf-8")


def test_one_run_ok_one_failed_is_incomplete(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    branch_with_change(ws)
    ws.procs.behaviour["gemini-4-carbon-high"] = {"text": None, "err": "", "rc": 1}
    assert ws.review_run(ws.review("port/feat", "risky")["id"])["state"] == "incomplete"


def test_abnormal_exit_is_incomplete_not_done(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    branch_with_change(ws)
    ws.procs.behaviour["gemini-4-hydrogen-xhigh"] = {"text": "t", "rc": 1}
    assert ws.review_run(ws.review("port/feat", "code")["id"])["state"] == "incomplete"
    ws.procs.behaviour["gemini-4-hydrogen-xhigh"] = {"text": "t", "result_event": False}
    assert ws.review_run(ws.review("port/feat", "code")["id"])["state"] == "incomplete"


def test_plan_and_write_plan(tmp_path):
    ws = make_review_ws(tmp_path)
    plan = ws.cfg.root / "docs" / "plan.md"
    touch(plan, b"# plan\nstep 1\n")
    rid = ws.review("docs/plan.md", "plan", "is step 1 safe?")["id"]
    assert ws.review_run(rid)["state"] == "done"
    c = ws.procs.agy_calls[-1]
    assert c["cmd"][c["cmd"].index("--model") + 1] == "gemini-4-neon-xhigh" and c["cwd"] == str(ws.cfg.root)
    assert "step 1" in (ws.cfg.review_dir / rid / "target" / "plan.md").read_text(encoding="utf-8")
    rid = ws.review("-", "write-plan", "Write a plan for X. Constraints: Y.")["id"]
    assert ws.review_run(rid)["state"] == "done"
    c = ws.procs.agy_calls[-1]
    assert c["cmd"][c["cmd"].index("--model") + 1] == "gemini-4-carbon-high" and "Write a plan for X" in c["cmd"][2]
    with pytest.raises(Refused, match="brief"):
        ws.review("-", "write-plan", "")


def test_file_targets_are_confined_and_filtered(tmp_path):
    ws = make_review_ws(tmp_path)
    touch(ws.cfg.root / "user.json", b"{}")
    touch(tmp_path / "outside.md", b"x")
    touch(ws.cfg.root / "docs" / "k.md", ("token = '" + "a" * 30 + "'\n").encode())
    for target in ("user.json", "../outside.md", "docs/missing.md", "docs/k.md"):
        rid = ws.review(target, "plan")["id"]
        assert ws.review_run(rid)["state"] == "failed", target
    assert ws.procs.agy_calls == []
    with pytest.raises(Refused, match="branch"):
        ws.review("some-branch", "plan")


def test_branchfile_target_reads_the_committed_file(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    repo = ws.cfg.game_repo
    git(repo, "checkout", "-q", "-b", "docs/p")
    commit(repo, "docs/plans/x.md", "# committed plan\n")
    git(repo, "checkout", "-q", "rust-port")
    rid = ws.review("docs/p:docs/plans/x.md", "plan")["id"]
    assert ws.review_run(rid)["state"] == "done"
    assert "committed plan" in (ws.cfg.review_dir / rid / "target" / "x.md").read_text(encoding="utf-8")


def test_refused_without_agy_or_with_bad_input(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "nolocal"))
    ws = make_review_ws(tmp_path)
    ws.cfg.agy_path = str(tmp_path / "gone")
    import shutil as sh
    orig = sh.which
    sh.which = lambda n: None
    try:
        with pytest.raises(Refused, match="agy is not installed"):
            ws.review("port/x", "code")
    finally:
        sh.which = orig
    ws = make_review_ws(tmp_path / "b")
    with pytest.raises(Refused, match="kind"):
        ws.review("port/x", "nope")
    with pytest.raises(Refused, match="secret"):
        ws.review("port/x", "code", "key is gdws_" + "A" * 30)
    with pytest.raises(Refused, match="bad review id"):
        ws.review_status("../../etc")
    with pytest.raises(Refused, match="no review"):
        ws.review_status("rv-20260101-000000-abcd")


def test_runs_wait_for_a_free_slot_and_never_exceed_two(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    branch_with_change(ws)
    rv_ = ws._reviewer
    pids = {111, 222}
    ws.procs.alive |= pids
    rv_.pool.try_acquire("other1", 111)
    rv_.pool.try_acquire("other2", 222)
    waits = []

    def sleep(s):
        waits.append(s)
        if len(waits) == 3:                                  # another review finishes
            rv_.pool.release(0, "other1")
    rv_.sleep = sleep
    rid = ws.review("port/feat", "code")["id"]
    assert ws.review_run(rid)["state"] == "done" and len(waits) >= 3
    assert rv_.pool.held() == 1                              # our slot is released again


def test_a_dead_runner_is_reaped(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    branch_with_change(ws)
    rid = ws.review("port/feat", "code")["id"]
    ws.procs.alive.clear()                                   # the runner process is gone
    assert ws.review_work()["started"] == []
    assert ws.review_status(rid)["state"] == "failed"
    assert any(e["kind"] == "review_done" and e["level"] == "error" for e in ws.events()["events"])


def test_watcher_pass_starts_queued_reviews(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    branch_with_change(ws)
    ws.cfg.review_max_runs = 1
    r1 = ws.review("port/feat", "code")["id"]
    r2 = ws.review("port/feat", "code")["id"]
    assert ws.review_status(r1)["state"] == "running" and ws.review_status(r2)["state"] == "queued"
    ws.procs.alive.clear()
    ws.watch_once()
    assert ws.review_status(r1)["state"] == "failed"
    assert ws.review_status(r2)["state"] == "running"


# ======================================================================== with a coordinator

@pytest.fixture
def server(tmp_path):
    store = co.Store(str(tmp_path / "coord.db"), hb_timeout=900)
    disc = FakeDiscord()
    app = co.App(store, co.Notifier(env={"DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1/a"}, opener=disc),
                 per_machine_rpm=100000)
    srv = co.make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    keys = {"desktop": store.add_machine("desktop", ["windows", "iso", "review"]), "laptop": store.add_machine("laptop", ["linux"])}
    yield {"url": f"http://127.0.0.1:{srv.server_address[1]}", "keys": keys, "store": store, "discord": disc}
    srv.shutdown()
    srv.server_close()


def two_machines(tmp_path, server):
    desk = make_review_ws(tmp_path / "d", git_repo=True)
    attach(desk, server["url"], server["keys"]["desktop"], "desktop")
    lap, _ = make_ws(tmp_path / "l")
    lap.cfg.platform, lap.cfg.capabilities = "linux", ["linux"]
    attach(lap, server["url"], server["keys"]["laptop"], "laptop")
    return desk, lap


def test_laptop_request_is_run_by_the_desktop_and_visible_to_both(tmp_path, server):
    desk, lap = two_machines(tmp_path, server)
    branch_with_change(desk)
    out = lap.review("port/feat", "risky", "focus on the new fn\nand its ordering")
    rid = out["id"]
    assert out["via"] == "coordinator" and rid.startswith("rv") and rid[2:].isdigit()
    job = server["store"].jobs("queued", 10)[0]
    assert job["kind"] == "review" and job["needs"] == ["review"] and job["weight"] == "light"
    assert job["spec"]["kind"] == "risky" and job["spec"]["focus"] == ["focus on the new fn", "and its ordering"]
    assert lap.review_status(rid)["state"] == "queued"
    assert lap.procs.calls == []                                # the laptop starts nothing
    assert lap.review_work()["started"] == [] and lap.reviewer.work()["skipped"]
    # the desktop's worker claims and starts a runner
    w = desk.review_work()
    assert w["started"] == [rid]
    assert lap.review_status(rid)["state"] == "running"
    desk.procs.behaviour["gemini-4-carbon-high"] = {"text": "x\nSeverity: high\nSEVERITY-SUMMARY: high=1 medium=0 low=0"}
    res = desk.review_run(rid)
    assert res["state"] == "done" and res["high"] == 1
    st = lap.review_status(rid)
    assert st["state"] == "done" and st["high"] == 1 and st["result_on"] == "desktop"
    r = lap.review_result(rid)
    assert "high" in r["digest"] or "Severity" in r["digest"]
    assert "desktop" in r["note"] and "text" not in r
    assert "text" in desk.review_result(rid)                  # the full text is where agy ran
    evs = server["store"].events(0, 100)["events"]
    assert any(e["kind"] == "review_done" for e in evs)
    assert desk.notified and desk.notified[0][0] == "action"
    job = server["store"].jobs("done", 10)[0]
    assert job["result"]["digest"] and job["result"]["machine"] == "desktop"


def test_laptop_cannot_send_a_bare_file(tmp_path, server):
    desk, lap = two_machines(tmp_path, server)
    with pytest.raises(Refused, match="push"):
        lap.review("docs/p.md", "plan")
    out = lap.review("port/p:docs/p.md", "plan")
    assert out["id"].startswith("rv")


def test_without_the_review_capability_the_laptop_never_claims(tmp_path, server):
    desk, lap = two_machines(tmp_path, server)
    lap.cfg.capabilities = ["linux", "review"]               # even if it wrongly thinks it may: no agy, and the
    lap.review("-", "write-plan", "a brief")                 # coordinator would not give it the job (caps are admin-set)
    assert lap.review_work()["started"] == []
    assert server["store"].jobs("queued", 10)


def test_worker_does_not_claim_other_kinds(tmp_path, server):
    desk, lap = two_machines(tmp_path, server)
    jid = desk.queue_add("build", {"lane": "x"}, [], "light")["id"]
    rid = lap.review("-", "write-plan", "brief")["id"]
    started = desk.review_work()["started"]
    assert started == [rid]
    assert server["store"].jobs("queued", 10)[0]["id"] == jid         # the build is untouched, still queued


def test_worker_refuses_a_coordinator_without_claim_kind(tmp_path, server):
    desk, lap = two_machines(tmp_path, server)
    jid = desk.queue_add("build", {}, [], "light")["id"]
    orig = desk.coord.call

    def old(method, path, body=None, query=None):
        r = orig(method, path, body, query)
        if path == "/v1/health":
            r.pop("features", None)
        return r
    desk.coord.call = old
    w = desk.review_work()
    assert w["started"] == [] and "too old" in w["skipped"]
    assert server["store"].jobs("queued", 10)[0]["id"] == jid


def test_old_coordinator_result_cap_degrades_to_counts(tmp_path, server, monkeypatch):
    desk, lap = two_machines(tmp_path, server)
    branch_with_change(desk)
    monkeypatch.setattr(co, "MAX_RESULT_REVIEW", 2048)         # what a coordinator without this change enforces
    desk.procs.default = {"text": "\n".join(f"finding {i}: " + "w" * 200 for i in range(30)) + "\nSEVERITY-SUMMARY: high=0 medium=0 low=0"}
    rid = lap.review("port/feat", "code")["id"]
    desk.review_work()
    assert desk.review_run(rid)["state"] == "done"
    job = server["store"].jobs("done", 10)[0]
    assert job["state"] == "done" and "digest" not in job["result"] and job["result"]["state"] == "done"


def test_coordinator_down_falls_back_locally_on_the_desktop_only(tmp_path, server):
    from test_client import dead_url
    desk, lap = two_machines(tmp_path, server)
    branch_with_change(desk)
    for ws in (desk, lap):
        ws.coord.url = dead_url()
        ws.coord.timeout = 2
    with pytest.raises(Refused, match="unreachable"):
        lap.review("port/feat", "code")
    out = desk.review("port/feat", "code")
    assert out["via"] == "local" and out["id"].startswith("rv-")


def test_runner_death_fails_the_job(tmp_path, server):
    desk, lap = two_machines(tmp_path, server)
    rid = lap.review("-", "write-plan", "brief")["id"]
    desk.review_work()
    desk.procs.alive.clear()
    desk.review_work()
    assert server["store"].jobs("failed", 10)[0]["id"] == int(rid[2:])
    assert lap.review_status(rid)["state"] == "failed"


# ======================================================================== the coordinator's own changes

def _req(server, method, path, body=None, key="desktop"):
    import urllib.request
    import urllib.error
    r = urllib.request.Request(server["url"] + path, data=None if body is None else json.dumps(body).encode(), method=method,
                               headers={"Content-Type": "application/json", "Authorization": f"Bearer {server['keys'][key]}"})
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_coordinator_health_lists_features(server):
    import urllib.request
    with urllib.request.urlopen(server["url"] + "/v1/health", timeout=10) as r:
        assert "claim-kind" in json.loads(r.read())["features"]


def test_claim_kind_filter_and_caps(server):
    s1, a = _req(server, "POST", "/v1/jobs", {"kind": "build", "needs": [], "weight": "light"})
    s2, b = _req(server, "POST", "/v1/jobs", {"kind": "review", "needs": ["review"], "weight": "light", "spec": {"kind": "code"}})
    _req(server, "POST", "/v1/heartbeat", {"capacity": {"heavy": 1, "light": 2}})
    _, c = _req(server, "POST", "/v1/jobs/claim", {"weight": "light", "kind": "review"})
    assert c["job"]["id"] == b["id"]
    _, c2 = _req(server, "POST", "/v1/jobs/claim", {"weight": "light", "kind": "review"})
    assert c2["job"] is None                                  # the build is not a review
    # the laptop (no review cap) can never get a review job
    _, b2 = _req(server, "POST", "/v1/jobs", {"kind": "review", "needs": ["review"], "weight": "light"}, key="laptop")
    _req(server, "POST", "/v1/heartbeat", {"capacity": {"heavy": 1, "light": 2}}, key="laptop")
    _, c3 = _req(server, "POST", "/v1/jobs/claim", {"kind": "review"}, key="laptop")
    assert c3["job"] is None
    assert _req(server, "POST", "/v1/jobs/claim", {"kind": "Bad Kind!"})[0] == 400


def test_review_jobs_get_bigger_caps_other_jobs_do_not(server):
    big = {"digest": [("x" * 250)] * 28}
    _, j = _req(server, "POST", "/v1/jobs", {"kind": "review", "needs": ["review"], "weight": "light"})
    _req(server, "POST", "/v1/heartbeat", {"capacity": {"heavy": 1, "light": 2}})
    _req(server, "POST", "/v1/jobs/claim", {"kind": "review"})
    s, r = _req(server, "POST", f"/v1/jobs/{j['id']}/finish", {"note": "ok", "result": big})
    assert s == 200 and len(r["job"]["result"]["digest"]) == 28
    _, k = _req(server, "POST", "/v1/jobs", {"kind": "build", "weight": "light"})
    _req(server, "POST", "/v1/jobs/claim", {"kind": "build"})
    assert _req(server, "POST", f"/v1/jobs/{k['id']}/finish", {"result": big})[0] == 413
    assert _req(server, "POST", "/v1/jobs", {"kind": "build", "spec": {"a": ["y" * 250] * 20}})[0] == 413
    assert _req(server, "POST", "/v1/jobs", {"kind": "review", "spec": {"focus": ["y" * 250] * 24}})[0] == 200


def test_set_caps(server):
    store = server["store"]
    assert store.set_caps("laptop", ["linux", "review"]) == ["linux", "review"]
    assert [m for m in store.machines() if m["name"] == "laptop"][0]["caps"] == ["linux", "review"]
    with pytest.raises(co.Bad):
        store.set_caps("nobody", ["x"])


# ======================================================================== fixes from agy's design review

def test_a_generic_claim_never_takes_a_review_job(server):
    _req(server, "POST", "/v1/jobs", {"kind": "review", "needs": ["review"], "weight": "light"})
    _req(server, "POST", "/v1/heartbeat", {"capacity": {"heavy": 1, "light": 2}})
    assert _req(server, "POST", "/v1/jobs/claim", {})[1]["job"] is None
    assert _req(server, "POST", "/v1/jobs/claim", {"weight": "light"})[1]["job"] is None
    assert _req(server, "POST", "/v1/jobs/claim", {"kind": "review"})[1]["job"]["kind"] == "review"


def test_kind_claim_is_not_starved_by_other_jobs(server):
    for _ in range(205):
        server["store"].enqueue("desktop", {"kind": "build", "weight": "light"})
    rid = _req(server, "POST", "/v1/jobs", {"kind": "review", "needs": ["review"], "weight": "light"})[1]["id"]
    _req(server, "POST", "/v1/heartbeat", {"capacity": {"heavy": 1, "light": 2}})
    assert _req(server, "POST", "/v1/jobs/claim", {"kind": "review"})[1]["job"]["id"] == rid


def test_set_caps_cli_needs_caps(server, tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    co.Store(db).add_machine("m1", ["windows"])
    assert co.main(["--db", db, "machine", "set-caps", "m1"]) == 2
    assert co.main(["--db", db, "machine", "set-caps", "m1", "--caps", "windows,review"]) == 0
    assert co.Store(db).machines()[0]["caps"] == ["windows", "review"]


def test_argon_refused_at_config_load(tmp_path):
    from gdws import config
    for env in ({"GDWS_REVIEW_MODELS": json.dumps({"code": ["gemini-4-argon-high"]})}, {"GDWS_REVIEW_MODELS": "[1]"},
                {"GDWS_REVIEW_MODELS": json.dumps({"code": ["../x"]})}):
        with pytest.raises(ValueError):
            config.load(root=tmp_path, env=env, platform="linux", config_file=tmp_path / "none.toml")
    assert config.load(root=tmp_path, env={"GDWS_REVIEW_MAX_RUNS": "9"}, platform="linux",
                       config_file=tmp_path / "none.toml").review_max_runs == 2


def test_absolute_file_target_travels_relative_in_coordinator_mode(tmp_path, server):
    desk, lap = two_machines(tmp_path, server)
    plan = desk.cfg.root / "docs" / "p.md"
    touch(plan, b"# p\n")
    desk.review(str(plan), "plan")
    assert server["store"].jobs(None, 10)[0]["spec"]["target"] == "docs/p.md"
    with pytest.raises(Refused, match="inside the workspace"):
        desk.review(str(tmp_path / "elsewhere.md"), "plan")


def test_unupdated_coordinator_is_refused_up_front(tmp_path, server):
    desk, lap = two_machines(tmp_path, server)
    orig = lap.coord.call

    def old(method, path, body=None, query=None):
        r = orig(method, path, body, query)
        if path == "/v1/health":
            r.pop("features", None)
        return r
    lap.coord.call = old
    with pytest.raises(Refused, match="not been updated"):
        lap.review("-", "write-plan", "a brief")
    assert not server["store"].jobs("queued", 10)


def test_agy_does_not_inherit_coordinator_or_discord_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("GDWS_COORDINATOR_KEY", "k")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
    env = rv.child_env()
    assert env["GDWS_COORDINATOR_KEY"] is None and env["DISCORD_BOT_TOKEN"] is None
    ws = make_review_ws(tmp_path, git_repo=True)
    branch_with_change(ws)
    seen = {}
    orig = ws.procs.start_split
    ws.procs.start_split = lambda cmd, cwd, env, out, err: seen.update(env=env) or orig(cmd, cwd, env, out, err)
    ws.review_run(ws.review("port/feat", "code")["id"])
    assert seen["env"]["GDWS_COORDINATOR_KEY"] is None


def test_a_secret_line_in_a_result_is_not_sent_to_the_coordinator():
    key = "gdws_" + "Qw3rTy9u" * 4
    d = rv.digest_lines([("m", f"finding\nthe key is {key}\nmore")])
    assert key not in "\n".join(d) and any("removed" in x for x in d)


def test_diff_with_non_ascii_text_survives(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    branch_with_change(ws, body="// arrow → and dash —\nfn u() {}\n")
    rid = ws.review("port/feat", "code")["id"]
    assert ws.review_run(rid)["state"] == "done"
    assert "→" in (ws.cfg.review_dir / rid / "diff.patch").read_text(encoding="utf-8")


def test_uppercase_secret_file_names_are_excluded_from_the_diff(tmp_path):
    ws = make_review_ws(tmp_path, git_repo=True)
    repo = ws.cfg.game_repo
    git(repo, "checkout", "-q", "-b", "port/case")
    touch(repo / "Dir" / "User.JSON", b"SECRETDATA")
    touch(repo / "Dir" / ".ENV", b"SECRETDATA2")
    commit(repo, "rust/c.rs", "fn c() {}\n")
    git(repo, "checkout", "-q", "rust-port")
    rid = ws.review("port/case", "code")["id"]
    ws.review_run(rid)
    assert "SECRETDATA" not in (ws.cfg.review_dir / rid / "diff.patch").read_text(encoding="utf-8")
