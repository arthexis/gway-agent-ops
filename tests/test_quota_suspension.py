import subprocess

import pytest

from gway_agent_ops import executor, managed_app_server as m, observation, reporting
from gway_agent_ops import quota_suspension as q, coordination
from gway_agent_ops.admission_status import status
from gway_agent_ops.dispatch import admission, Busy, timestamp
from gway_agent_ops.app_server_journal import Journal
from test_background_continuation import fixture, REF, AT, THREAD, events
from test_managed_app_server import TURN


def test_quota_suspends_and_retains_repo_without_using_local_slot(fixture, monkeypatch):
    state, _, issue, runtime = fixture
    monkeypatch.setattr(m, "enabled", lambda: True)
    monkeypatch.setattr(m, "verify_version", lambda *a: None)
    monkeypatch.setattr("gway_agent_ops.adaptive_budget.context_id", lambda **kw: "a"*64)
    def run(*a, **kw):
        on = kw["on_identity"]
        on("launch_pending", thread_id=THREAD)
        on("acknowledged", thread_id=THREAD, turn_id=TURN)
        on("terminal_observed", thread_id=THREAD, turn_id=TURN,
           status="failed", error_code="usageLimitExceeded")
        on("process_reaped")
        return subprocess.CompletedProcess([], 1, events(""), "")
    monkeypatch.setattr(m, "run", run)
    result = executor.execute(REF, at=AT, workspace_root=state, state_dir=state,
        runtime=runtime, resolver=lambda *a, **kw: issue,
        runner=lambda *a, **kw: pytest.fail("legacy retry"))
    assert result["status"] == "quota_suspended"
    assert observation.observe(REF, AT, state_dir=state)["execution_terminal"] is False
    view = status(state_dir=state)
    assert view["active_count"] == 0 and view["quota_suspensions"][0]["issue"] == REF
    assert "account" not in view["quota_suspensions"][0]
    assert not (state / "outbox" / (reporting._key(REF, AT)+".json")).exists()
    with pytest.raises(Busy):
        with admission("arthexis/example#20", timestamp(), state_dir=state):
            pytest.fail("suspended repository reused")
    with admission("arthexis/other#1", timestamp(), state_dir=state):
        assert status(state_dir=state)["active_count"] == 1
    j = Journal(REF, AT, root=state)
    assert q.persist(j) == q.record_for(REF, AT, state)


def test_failed_persistence_keeps_original_acceptance(tmp_path, monkeypatch):
    monkeypatch.setattr(coordination, "configured", lambda *a, **kw: None)
    with admission(REF, AT, state_dir=tmp_path):
        j = Journal(REF, AT, root=tmp_path).create(workspace=tmp_path, codex_home=tmp_path,
            policy="a"*64, account="b"*64)
        j.transition("launch_pending", thread_id=THREAD)
        j.transition("acknowledged", thread_id=THREAD, turn_id=TURN)
        j.transition("terminal_observed", thread_id=THREAD, turn_id=TURN,
                     status="failed", error_code="usageLimitExceeded")
        j.transition("process_reaped")
        with monkeypatch.context() as patch:
            patch.setattr(q.background, "_atomic", lambda *a: (_ for _ in ()).throw(OSError("disk")))
            with pytest.raises(m.Unconfirmed):
                q.persist(j)
    assert observation.observe(REF, AT, state_dir=tmp_path)["state"] == "accepted"
    assert status(state_dir=tmp_path)["active_count"] == 1
