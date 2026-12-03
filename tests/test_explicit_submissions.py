"""Explicit MCP lifecycle with a real temporary mailbox and a fake supervisor."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
from unittest.mock import Mock, patch

import pytest

from gway_agent_ops import coordination, mcp_stdio, nonblocking
from gway_agent_ops.admission_status import status
from gway_agent_ops.dispatch import admission, timestamp
from gway_agent_ops.observation import observe
from gway_agent_ops.reporting import _key, enqueue

REF = "arthexis/test#140"
NOW = datetime.now(timezone.utc)
AT = timestamp((NOW - timedelta(hours=1)).isoformat())
CONFIG = {"schema": 1, "epoch": "1" * 32, "members": ["gway-001", "gway-004"],
          "general_pickup_accepted": False}


@pytest.fixture
def lab(tmp_path, monkeypatch):
    def box():
        # Reopen SQLite on every call, including after simulated interruptions.
        return coordination.Mailbox(tmp_path, CONFIG, node="gway-001")

    monkeypatch.setattr(coordination, "configured", lambda root: box())
    monkeypatch.setattr(nonblocking, "timestamp", lambda value=None: timestamp(value or NOW.isoformat()))
    monkeypatch.setattr(nonblocking, "resolve", Mock(return_value={"labels": []}))
    monkeypatch.setattr(nonblocking, "_launch_prerequisites", lambda: "/usr/bin/agent")
    monkeypatch.setattr(nonblocking, "_same_user_runtime_dir", lambda: None)
    runner = Mock(return_value=Mock(returncode=0))

    def submit(ref=REF, trace="a" * 32):
        def local(*args, **kwargs):
            return nonblocking.submit(*args, **kwargs, state_dir=tmp_path, runner=runner)
        with patch.object(mcp_stdio, "issue_submit", local):
            reply = mcp_stdio.handle({"jsonrpc": "2.0", "id": trace, "method": "tools/call",
                                       "params": {"name": "submit", "arguments": {"ref": ref, "at": AT}}})
        return json.loads(reply["result"]["content"][0]["text"])

    def tick(*, at=NOW, remaining=90, supervisor=runner, maintenance=lambda: False):
        sample = {"available": True, "source": "fixture", "remaining_percent": remaining,
                  "observed_at": at.isoformat(), "resets_at": (at + timedelta(hours=1)).isoformat()}
        return nonblocking.tick_explicit(state_dir=tmp_path, runner=supervisor, now=at,
                                        budget_reader=lambda: {x: sample for x in ("five_hour", "weekly")},
                                        maintenance=maintenance)

    def decision(state="reserved"):
        row, = box().snapshot()
        box().apply([{**row, "state": state}])
        return row

    return tmp_path, box, runner, submit, tick, decision


def test_delayed_grant_starts_original_mcp_submission_once(lab):
    root, box, runner, submit, tick, decision = lab
    assert submit()["state"] == "awaiting_grant"
    assert tick()["processed"][0]["state"] == "awaiting_grant"
    assert submit(trace="b" * 32)["state"] == "awaiting_grant"
    pending = status(state_dir=root)
    assert pending["active_count"] == 0
    assert pending["explicit_submissions"] == [{"issue": REF, "at": AT, "state": "awaiting_grant"}]
    origin = observe(REF, AT, state_dir=root)
    assert origin["submission_trace_id"] == "a" * 32 and origin["trigger"] == "mcp-submit"
    original = decision()
    assert tick()["processed"] == [{"issue": REF, "at": AT, "state": "requested"}]
    assert tick() == {}
    assert submit()["state"] == "already_requested"
    runner.assert_called_once()
    assert runner.call_args.args[0][-5:] == ["issue", REF, "--at", AT, "--json"]
    with admission(REF, AT, state_dir=root) as accepted:
        assert accepted["coordination_claim"]["token"] == original["token"]
        assert observe(REF, AT, state_dir=root)["state"] == "accepted"
        enqueue(REF, AT, state_dir=root, status="finished", exit_code=0)
    assert box().snapshot() == [{**original, "state": "terminal"}]
    assert observe(REF, AT, state_dir=root)["state"] == "finished"


def test_central_contention_and_budget_are_distinct(lab):
    root, _, runner, submit, tick, decision = lab
    submit()
    decision("busy")
    assert tick()["processed"][0]["reason"] == "coordination_contention"
    decision()
    assert tick(remaining=0)["processed"][0]["reason"] == "budget_exhausted"
    assert observe(REF, AT, state_dir=root)["state"] == "awaiting_dispatch"
    assert tick(maintenance=lambda: True)["processed"][0]["reason"] == "maintenance"
    runner.assert_not_called()
    assert tick()["processed"][0]["state"] == "requested"
    runner.assert_called_once()


def test_request_survives_crash_before_mailbox_creation(lab):
    root, box, runner, submit, tick, decision = lab
    original = coordination.Mailbox.submission

    def fail_create(self, ref, at, **kwargs):
        if kwargs.get("create"):
            raise KeyboardInterrupt()
        return original(self, ref, at, **kwargs)
    with patch.object(coordination.Mailbox, "submission", fail_create), pytest.raises(KeyboardInterrupt):
        submit()
    assert observe(REF, AT, state_dir=root)["state"] == "awaiting_grant"
    assert box().snapshot() == []
    tick()
    decision()
    tick()
    runner.assert_called_once()


def test_coordination_outage_is_not_legacy_admission(lab):
    root, _, runner, submit, tick, decision = lab
    submit()
    with patch.object(coordination, "configured", return_value=None):
        assert tick()["processed"][0]["state"] == "coordination_unavailable"
    assert observe(REF, AT, state_dir=root)["state"] == "coordination_unavailable"
    runner.assert_not_called()
    decision()
    assert tick()["processed"][0]["state"] == "requested"


def test_legacy_row_has_no_implicit_authority(lab):
    _, box, runner, submit, tick, decision = lab
    box().reserve(REF, AT)
    decision()
    assert tick() == {}
    assert submit()["reason"] == "coordination_identity_owned"
    assert submit(ref="ARTHEXIS/TEST#140")["reason"] == "coordination_identity_owned"
    runner.assert_not_called()


def test_cancellation_never_starts_late_grant(lab):
    root, box, runner, submit, tick, decision = lab
    submit()
    result = nonblocking.release(REF, AT, pending_only=True, state_dir=root, runner=runner)
    assert result["state"] == "released" and not result["coordination_release_recorded"]
    assert observe(REF, AT, state_dir=root)["coordination_release_pending"]
    original = decision()
    tick()
    assert box().snapshot() == [{**original, "state": "terminal"}]
    assert observe(REF, AT, state_dir=root)["state"] == "released"
    runner.assert_not_called()


def test_expiry_disables_launch_but_does_not_drop_grant(lab):
    root, box, runner, submit, tick, decision = lab
    submit()
    original = decision()
    result = tick(at=NOW + timedelta(hours=24))
    assert result["processed"][0]["reason"] == "explicit_wait_expired"
    assert observe(REF, AT, state_dir=root)["state"] == "released"
    assert box().snapshot() == [{**original, "state": "terminal"}]
    runner.assert_not_called()


@pytest.mark.parametrize("failure", [KeyboardInterrupt, subprocess.TimeoutExpired("systemd-run", 5)])
def test_uncertain_launch_is_fenced_across_recovery(lab, failure):
    root, _, runner, submit, tick, decision = lab
    submit()
    decision()
    uncertain = Mock(side_effect=failure)
    if failure is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            tick(supervisor=uncertain)
    else:
        assert tick(supervisor=uncertain)["processed"][0]["state"] == "launch_unconfirmed"
    assert observe(REF, AT, state_dir=root)["state"] == "launch_unconfirmed"
    assert tick() == {}
    assert submit()["state"] == "already_requested"
    uncertain.assert_called_once()
    runner.assert_not_called()


def test_concurrent_ticks_and_same_identity_retry(lab):
    root, _, runner, submit, tick, decision = lab
    submit()
    decision()
    with ThreadPoolExecutor(max_workers=5) as pool:
        tasks = [pool.submit(tick) for _ in range(4)]
        tasks.append(pool.submit(nonblocking.submit, REF, AT, state_dir=root, runner=runner,
                                 source="remote-api", trigger="mcp-submit", trace_id="c"*32))
        for task in tasks:
            task.result(timeout=6)
    runner.assert_called_once()
    assert observe(REF, AT, state_dir=root)["submission_trace_id"] == "a" * 32


def test_waiting_grant_is_not_a_worker_authorization(lab):
    root, _, runner, submit, _, decision = lab
    submit()
    decision()
    with pytest.raises(coordination.CoordinationError), admission(REF, AT, state_dir=root):
        pytest.fail("pre-fence worker executed")
    runner.assert_not_called()
    record = json.loads((Path(root) / "requests" / (_key(REF, AT) + ".json")).read_text())
    assert "coordination_claim" not in record


def test_stale_recovery_uses_launch_time_not_older_invocation(lab):
    from gway_agent_ops.stale_recovery import reconcile_pending

    root, _, runner, submit, tick, decision = lab
    submit()
    decision()
    tick()
    # AT is an hour old, but the actual worker attempt only just occurred.
    assert reconcile_pending(state_dir=root, now=NOW, runner=runner) == {
        "recovered": [], "unresolved": []}
    runner.assert_called_once()


def test_workspace_drift_is_reported_without_exposing_path(lab, monkeypatch):
    root, _, runner, submit, tick, decision = lab
    monkeypatch.setenv("GWAY_AGENT_WORKSPACE_ROOT", "/private/original")
    submit()
    decision()
    monkeypatch.setenv("GWAY_AGENT_WORKSPACE_ROOT", "/private/other")
    assert tick()["processed"][0]["reason"] == "workspace_changed"
    assert "/private" not in json.dumps(status(state_dir=root))
    runner.assert_not_called()


def test_scheduler_command_connects_explicit_tick(monkeypatch, capsys):
    from gway_agent_ops import background, cli, continuation, daily_health_runtime
    from gway_agent_ops import pickup_runtime, recurring_runtime, scheduler, self_select_runtime

    for module, outcome in ((scheduler, {}), (background, {"enabled": False}),
                            (continuation, {"enabled": False}), (daily_health_runtime, {}),
                            (pickup_runtime, {}), (recurring_runtime, {"processed": 0}),
                            (self_select_runtime, {})):
        monkeypatch.setattr(module, "tick", Mock(return_value=outcome))
    pump = Mock(return_value={"processed": [{"issue": REF, "at": AT, "state": "requested"}]})
    monkeypatch.setattr(nonblocking, "tick_explicit", pump)
    assert cli.main(["schedule-tick", "--json"]) == 0
    pump.assert_called_once_with()
    assert json.loads(capsys.readouterr().out)["data"]["explicit_submissions"] == pump.return_value
