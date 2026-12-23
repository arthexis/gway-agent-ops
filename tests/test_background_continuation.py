"""Continuation acceptance using a fake Codex JSONL process and real journals."""
import json
import subprocess
from datetime import datetime, timezone, timedelta

import pytest

from gway_agent_ops import background as b, continuation as c
from gway_agent_ops import executor, observation, capacity, coordination, reporting
from gway_agent_ops.dispatch import timestamp, Busy, admission
from gway_agent_ops.admission_status import status

REF = "arthexis/example#19"
THREAD = "12345678-1234-1234-1234-123456789abc"
AT = "2026-10-13T01:00:00.000000Z"


def events(message, thread=THREAD):
    return "\n".join(json.dumps(event) for event in [
        {"type": "thread.started", "thread_id": thread},
        {"type": "item.completed", "item": {"type": "agent_message", "text": message}},
        {"type": "turn.completed"},
    ])


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    monkeypatch.setattr("gway_agent_ops.noninteractive.validate_effective", lambda *a: None)
    state, config, data = tmp_path / "state", tmp_path / "config" / "background.json", tmp_path / "data"
    data.mkdir(mode=0o700)
    # No background.json: continuation and private downloads are default-on.
    monkeypatch.setattr(b, "DOWNLOAD_ROOT", data)
    monkeypatch.setattr(b, "STATE", tmp_path / "background")
    monkeypatch.setattr(b, "CONFIG", config)
    monkeypatch.setattr(b, "_pressure", lambda *args: None)
    monkeypatch.setitem(b.DEFAULTS, "min_disk_bytes", 1)
    monkeypatch.setattr(coordination, "configured", lambda *a, **kw: None)
    import zipfile
    archive = data / "test.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("test", "content")
    task = b.start("extract", str(archive), str(data / "target"))
    checkout = tmp_path / "workspace"
    checkout.mkdir()
    home = tmp_path / "codex"
    home.mkdir()
    (home / "config.toml").write_text('approval_policy = "never"\n')
    issue = {"repository": "arthexis/example", "number": 19, "title": "Synthetic",
             "body": "No real work", "comments": 0, "labels": ["agentops:implementation"],
             "url": "https://github.com/arthexis/example/issues/19"}
    def provision(*args, gate_fd):
        import os
        gate = state / "requests/submission.lock"
        assert os.fstat(gate_fd).st_ino == gate.stat().st_ino
        assert capacity.locked(gate)
        return checkout
    monkeypatch.setattr("gway_agent_ops.workspace.provision", provision)
    monkeypatch.setattr(executor, "resolve_codex_binary", lambda **kw: "/verified/codex")
    runtime = lambda: {"authentication_available": True, "codex_home": str(home),
                        "environment": {"CODEX_HOME": str(home)}}
    return state, task, issue, runtime


def _yield(fixture, monkeypatch, *, complete=False, fabricate=False):
    state, task, issue, runtime = fixture
    if complete:
        b.worker(task["task_id"])

    def runner(argv, **kw):
        assert argv == ["/verified/codex", "exec", "--json", "-"]
        if not fabricate:
            monkeypatch.setenv("GWAY_AGENT_YIELD_CONTEXT", kw["env"]["GWAY_AGENT_YIELD_CONTEXT"])
            marker = c.yield_marker(task["task_id"])
        else:
            marker = "AGENT_OPS_YIELD: " + task["task_id"]
        return subprocess.CompletedProcess(argv, 0, events(marker), "")
    result = executor.execute(REF, at=AT, workspace_root=state, state_dir=state,
        runtime=runtime, resolver=lambda *a, **kw: issue, runner=runner)
    return result


def budgets():
    now = datetime.now(timezone.utc).isoformat()
    return {w: {"remaining_percent": 100, "observed_at": now,
                "available": True, "plan": "plus", "applicable": True, "source": "codex_app_server_rate_limits",
                "resets_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()} for w in ("five_hour", "weekly")}


@pytest.mark.parametrize("complete", [False, True])
def test_yield_releases_slot_and_resumes_exact_thread(fixture, monkeypatch, complete):
    state, task, issue, runtime = fixture
    result = _yield(fixture, monkeypatch, complete=complete)
    assert result["status"] == "yielded"
    obs = observation.observe(REF, AT, state_dir=state)
    assert obs["state"] == "yielded" and obs["execution_terminal"] is False
    assert status(state_dir=state)["active_count"] == 0
    assert not (state / "outbox" / (reporting._key(REF, AT)+".json")).exists()
    with pytest.raises(Busy):
        with admission("arthexis/example#20", timestamp(), state_dir=state):
            pass
    calls = []
    def submit(ref, at, **kw):
        calls.append((ref, at))
        assert kw["source"] == "continuation"
        marker = state / "requests" / (reporting._key(ref, at) + ".json")
        b._atomic(marker, {"issue": ref, "at": at, "source": "continuation", "state": "requested"})
        return {"state": "requested"}
    kwargs = dict(root=state, submitter=submit, resolver=lambda ref: issue,
                  budget_reader=budgets, maintenance=lambda: False)
    if not complete:
        assert c.tick(**kwargs)["state"] == "idle"
        assert not calls
        b.worker(task["task_id"])
    assert c.tick(**kwargs)["state"] == "requested"
    assert c.tick(**kwargs)["state"] == "idle"
    assert calls == [(REF, result["continuation_at"])]

    def resumed(argv, **kw):
        assert argv == ["/verified/codex", "exec", "resume", "--json", THREAD, "-"]
        assert task["task_id"] in kw["input"] and '"state": "succeeded"' in kw["input"]
        return subprocess.CompletedProcess(argv, 0, events("Normal final result"), "")
    final = executor.execute(REF, at=result["continuation_at"], workspace_root=state,
        state_dir=state, runtime=runtime, resolver=lambda *a, **kw: issue, runner=resumed)
    assert final["status"] == "finished"
    assert status(state_dir=state)["active_count"] == 0
    assert not c.pending_repo("arthexis/example#20", timestamp(), state)


def test_yield_without_intent_fails_closed(fixture, monkeypatch):
    state, task, issue, runtime = fixture
    with pytest.raises(executor.ExecutionError, match="continuation_output_unconfirmed"):
        _yield(fixture, monkeypatch, fabricate=True)
    assert observation.observe(REF, AT, state_dir=state)["state"] == "accepted"


def test_cancel_wakes_but_quota_and_changed_authorization_defer(fixture, monkeypatch):
    state, task, issue, runtime = fixture
    _yield(fixture, monkeypatch)
    b.cancel(task["task_id"])
    b.worker(task["task_id"])
    assert b.status(task["task_id"])["state"] == "cancelled"
    assert c.tick(state, budget_reader=lambda: {}, maintenance=lambda: False)["state"] == "quota_deferred"
    changed = dict(issue, comments=1)
    assert c.tick(state, resolver=lambda ref: changed, budget_reader=budgets,
                  maintenance=lambda: False)["state"] == "authorization_changed"
    assert c.tick(state, resolver=lambda ref: issue, budget_reader=budgets,
                  maintenance=lambda: True)["state"] == "maintenance"
    result = c.tick(state, resolver=lambda ref: issue, budget_reader=budgets,
                    maintenance=lambda: False, submitter=lambda *a, **kw: {"state": "busy"})
    assert result["state"] == "busy"


def test_no_thread_or_wrong_thread_does_not_guess():
    assert c.parse_events(events("done")) == (THREAD, "done")
    with pytest.raises(ValueError, match="invalid_codex_thread"):
        c.parse_events(events("done", "not-a-thread"))
