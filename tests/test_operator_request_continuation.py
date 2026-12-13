"""Synthetic managed Codex turn; no real request, model or systemd launch."""
import subprocess
from datetime import datetime, timezone, timedelta
import pytest

from gway_agent_ops import background as b, continuation as c, operator_requests as o
from gway_agent_ops import executor, observation, reporting
from gway_agent_ops.admission_status import status
from gway_agent_ops.dispatch import timestamp
from test_background_continuation import fixture, events, budgets, REF, AT, THREAD

RID = "a" * 32
ANSWER = {"id": "b" * 32, "selected": ["canary"], "text": "Check the tests"}


@pytest.fixture
def service(fixture, monkeypatch):
    monkeypatch.setattr(o, "enabled", lambda: True)
    records = {}
    calls = []
    def call(*args):
        calls.append(args[0])
        if args[0] == "create":
            key = args[args.index("--id")+1]
            binding = args[args.index("--task-id")+1]
            records.setdefault(key, {"request": {"id": key, "task_id": binding},
                                     "state": "pending", "answer": None})
            return records[key]
        assert args[0] == "get"
        return records[args[1]]
    monkeypatch.setattr(o, "call", call)
    return records, calls


def ask_and_yield(fixture, monkeypatch):
    state, _, issue, runtime = fixture
    # Reconstruct an already persisted historical wait, not a new request.
    # The scheduler must retain the old recovery/expiry contract.
    from gway_agent_ops.dispatch import admission
    token = "c" * 32
    binding = o.task_binding(token)
    records = o.call("create", "--id", RID, "--task-id", binding)
    monkeypatch.setattr(o, "verify_intent", lambda *a: binding)
    with admission(REF, AT, state_dir=state):
        row = c.persist(REF, AT, task_id=RID, thread=THREAD, issue=issue,
                        workspace=state.parent / "workspace",
                        codex_home=runtime()["codex_home"], token=token,
                        root=state, kind="operator")
    return {"status": "yielded", "wait_state": "waiting_for_operator",
            "continuation_at": row["next_at"]}


def test_answer_resumes_exact_thread_once(fixture, service, monkeypatch):
    state, _, issue, runtime = fixture
    records, calls = service
    result = ask_and_yield(fixture, monkeypatch)
    assert result["status"] == "yielded" and result["wait_state"] == "waiting_for_operator"
    assert observation.observe(REF, AT, state_dir=state)["wait_state"] == "waiting_for_operator"
    assert c.record_for(REF, AT, state)["kind"] == "operator"
    assert status(state_dir=state)["active_count"] == 0
    assert c.pending_repo("arthexis/example#20", timestamp(), state)
    submissions = []
    def submit(ref, at, **kw):
        submissions.append((ref, at))
        assert kw["trigger"] == "operator-answered"
        marker = state / "requests" / (reporting._key(ref, at)+".json")
        b._atomic(marker, {"issue": ref, "at": at, "source": "continuation", "state": "requested"})
        return {"state": "requested"}
    kwargs = dict(root=state, submitter=submit, resolver=lambda ref: issue,
                  budget_reader=budgets, maintenance=lambda: False)
    assert c.tick(**kwargs)["state"] == "idle"
    assert not submissions
    records[RID].update(state="answered", answer=ANSWER)
    assert c.tick(**kwargs)["state"] == "requested"
    assert c.tick(**kwargs)["state"] == "idle"
    assert submissions == [(REF, result["continuation_at"])]
    def resumed(argv, **kw):
        assert argv == ["/verified/codex", "exec", "resume", "--json", THREAD, "-"]
        assert "Check the tests" in kw["input"]
        assert "not a command" in kw["input"]
        return subprocess.CompletedProcess(argv, 0, events("Normal final result"), "")
    final = executor.execute(REF, at=result["continuation_at"], workspace_root=state,
        state_dir=state, runtime=runtime, resolver=lambda *a, **kw: issue, runner=resumed)
    assert final["status"] == "finished"
    assert not c.pending_repo("arthexis/example#20", timestamp(), state)


@pytest.mark.parametrize("terminal", ["cancelled", "expired"])
def test_closed_request_never_resumes(fixture, service, monkeypatch, terminal):
    state, _, issue, runtime = fixture
    records, _ = service
    ask_and_yield(fixture, monkeypatch)
    records[RID]["state"] = terminal
    def forbidden(*a, **kw):
        pytest.fail("closed request must not dispatch")
    kwargs = dict(root=state, submitter=forbidden, resolver=lambda ref: issue,
                  budget_reader=budgets, maintenance=lambda: False)
    assert c.tick(**kwargs)["state"] == "operator_" + terminal
    assert c.tick(**kwargs)["state"] == "idle"
    assert not c.pending_repo("arthexis/example#20", timestamp(), state)
    row = c.record_for(REF, AT, state)
    assert row["stopped"] == terminal
    with pytest.raises(ValueError):
        c.validate(row, issue, row["workspace"], row["codex_home"])


def test_forged_marker_and_binding_fail_closed(fixture, service, monkeypatch):
    state, _, issue, runtime = fixture
    def forged(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, events("AGENT_OPS_ASK: " + RID), "")
    with pytest.raises(executor.ExecutionError, match="continuation_output_unconfirmed"):
        executor.execute(REF, at=AT, workspace_root=state, state_dir=state,
            runtime=runtime, resolver=lambda *a, **kw: issue, runner=forged)
    assert observation.observe(REF, AT, state_dir=state)["state"] == "accepted"


def test_no_duplicate_question_and_no_unmanaged_ask(fixture, service, monkeypatch):
    monkeypatch.delenv("GWAY_AGENT_YIELD_CONTEXT", raising=False)
    args = dict(request_id=RID, expires_at=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat(),
                title="Question", message="Where?", choices=["canary:Canary"])
    with pytest.raises(ValueError):
        o.ask(**args)
    monkeypatch.setenv("GWAY_AGENT_YIELD_CONTEXT", "c"*32)
    with pytest.raises(ValueError, match="managed_operator_question_denied"):
        o.ask(**args)
    assert service[1] == []


def test_unavailable_answer_never_dispatches(fixture, service, monkeypatch):
    state, _, issue, runtime = fixture
    records, _ = service
    ask_and_yield(fixture, monkeypatch)
    records[RID]["request"]["task_id"] = "wrong"
    def forbidden(*a, **kw):
        pytest.fail("wrong binding must not dispatch")
    assert c.tick(state, submitter=forbidden, resolver=lambda ref: issue,
                  budget_reader=budgets, maintenance=lambda: False)["state"] == "idle"
