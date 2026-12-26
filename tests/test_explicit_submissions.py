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
        return coordination.Mailbox(tmp_path, {**CONFIG, "explicit_mcp_local_admission": False}, node="gway-001")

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
                                       "params": {"name": "submit", "arguments": {"ref": ref, "at": AT, "execution_mode": "automatic"}}})
        return json.loads(reply["result"]["content"][0]["text"])

    def tick(*, at=NOW, remaining=90, supervisor=runner, maintenance=lambda: False):
        sample = {"available": True, "plan": "plus", "applicable": True, "source": "codex_app_server_rate_limits", "remaining_percent": remaining,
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


@pytest.fixture
def on_node(lab, monkeypatch):
    from gway_agent_ops import managed_app_server
    root = lab[0]
    policy = {**CONFIG, "explicit_mcp_local_admission": True}
    monkeypatch.setattr(coordination, "configured",
                        lambda _: coordination.Mailbox(root, policy, node="gway-001"))
    monkeypatch.setattr(managed_app_server, "enabled", lambda: False)
    return policy


def test_destination_admits_without_a_central_grant(lab, on_node):
    root, _, runner, submit, tick, _ = lab
    with patch.object(coordination.Mailbox, "reserve", side_effect=AssertionError("central reserve")):
        assert submit() == {"issue": REF, "at": AT, "state": "awaiting_dispatch",
                            "admission_owner": "node", "mcp_trace_id": "a" * 32}
        assert submit(trace="b" * 32)["state"] == "awaiting_dispatch"
        assert submit(ref=REF.upper())["state"] == "already_requested"
        runner.assert_not_called()
        assert status(state_dir=root)["explicit_submissions"][0]["admission_owner"] == "node"
        with pytest.raises(coordination.CoordinationError), admission(REF, AT, state_dir=root):
            pytest.fail("queued request is not launch authority")
        assert tick()["processed"][0]["state"] == "requested"
        assert tick() == {}
        runner.assert_called_once()
        with pytest.raises(coordination.CoordinationError), admission(REF, AT, state_dir=root, allow_local=False):
            pytest.fail("a centrally scoped invocation must not accept a local launch fence")
        with admission(REF, AT, state_dir=root) as receipt:
            assert "coordination_claim" not in receipt
            assert observe(REF, AT, state_dir=root)["submission_trace_id"] == "a" * 32
            enqueue(REF, AT, state_dir=root, status="finished", exit_code=0)
    assert coordination.configured(root).snapshot() == []
    assert observe(REF, AT, state_dir=root)["state"] == "finished"


def test_local_queue_waits_for_slot_maintenance_and_quota(lab, on_node):
    root, _, runner, submit, tick, _ = lab
    with patch.object(nonblocking, "_local_admission", return_value={"reason": "capacity_full"}):
        assert submit()["reason"] == "capacity_full"
        assert tick()["processed"][0]["reason"] == "capacity_full"
    assert tick(maintenance=lambda: True)["processed"][0]["reason"] == "maintenance"
    assert tick(remaining=0)["processed"][0]["reason"] == "budget_exhausted"
    assert observe(REF, AT, state_dir=root)["state"] == "awaiting_dispatch"
    runner.assert_not_called()
    assert tick()["processed"][0]["state"] == "requested"
    runner.assert_called_once()


def test_local_policy_does_not_convert_a_legacy_identity(lab, on_node):
    root, _, runner, submit, tick, decision = lab
    current = coordination.configured(root)
    current.reserve(REF, AT)
    grant = decision()
    assert submit()["reason"] == "coordination_identity_owned"
    assert tick() == {}
    assert current.submission(REF, AT, create=False) == (
        "reserved", {"identity": grant["identity"], "token": grant["token"], "node": "gway-001"})
    assert observe(REF, AT, state_dir=root)["state"] == "unknown"
    runner.assert_not_called()


def test_existing_central_queue_keeps_original_route_after_opt_in(lab, monkeypatch):
    root, box, runner, submit, tick, decision = lab
    assert submit()["state"] == "awaiting_grant"
    config = {**CONFIG, "explicit_mcp_local_admission": True}
    monkeypatch.setattr(coordination, "configured",
                        lambda _: coordination.Mailbox(root, config, node="gway-001"))
    decision()
    assert tick()["processed"][0]["state"] == "requested"
    with admission(REF, AT, state_dir=root) as receipt:
        assert receipt["coordination_claim"]
        enqueue(REF, AT, state_dir=root, status="finished", exit_code=0)
    assert box().snapshot()[0]["state"] == "terminal"
    runner.assert_called_once()


def test_local_cancel_and_policy_revocation_are_fail_closed(lab, on_node):
    root, _, runner, submit, tick, _ = lab
    submit()
    on_node["explicit_mcp_local_admission"] = False
    assert tick()["processed"][0]["state"] == "coordination_unavailable"
    cancelled = nonblocking.release(REF, AT, pending_only=True, state_dir=root, runner=runner)
    assert cancelled["state"] == "released"
    assert "coordination_release_recorded" not in cancelled
    on_node["explicit_mcp_local_admission"] = True
    assert tick() == {}
    assert submit()["state"] == "released"
    assert coordination.configured(root).snapshot() == []
    runner.assert_not_called()


def test_local_uncertain_launch_and_restart_never_replay(lab, on_node):
    root, _, runner, submit, tick, _ = lab
    submit()
    interrupted = Mock(side_effect=KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        tick(supervisor=interrupted)
    assert tick() == {}
    assert submit()["state"] == "already_requested"
    assert observe(REF, AT, state_dir=root)["state"] == "launch_unconfirmed"
    interrupted.assert_called_once()
    runner.assert_not_called()


def test_managed_app_server_uses_destination(lab, on_node, monkeypatch):
    from gway_agent_ops import managed_app_server
    root, _, runner, submit, tick, _ = lab
    monkeypatch.setattr(managed_app_server, "enabled", lambda: True)
    assert submit()["state"] == "awaiting_dispatch"
    assert coordination.configured(root).snapshot() == []
    assert tick()["processed"][0]["state"] == "requested"
    runner.assert_called_once()


def test_default_mcp_dispatch_without_reservation(lab, on_node):
    root, _, runner, submit, tick, _ = lab
    del on_node["explicit_mcp_local_admission"]
    assert submit()["state"] == "awaiting_dispatch"
    assert tick()["processed"][0]["state"] == "requested"
    runner.assert_called_once()
    assert coordination.configured(root).snapshot() == []


def test_cli_uses_destination_launch_and_rechecks_epoch(lab, on_node):
    root, _, runner, _, _, _ = lab
    result = nonblocking.submit(REF, AT, state_dir=root, runner=runner)
    assert result["state"] == "requested"
    runner.assert_called_once()
    epoch = on_node["epoch"]
    on_node["epoch"] = "2" * 32
    with pytest.raises(coordination.CoordinationError), admission(REF, AT, state_dir=root):
        pytest.fail("changed node policy")
    on_node["epoch"] = epoch
    with admission(REF, AT, state_dir=root) as receipt:
        assert "coordination_claim" not in receipt
    assert coordination.configured(root).snapshot() == []


def test_two_destinations_admit_distinct_issues_in_same_repo(lab, on_node, monkeypatch):
    root, _, runner, submit, tick, _ = lab
    other = root / "other"
    other.mkdir(mode=0o700)
    monkeypatch.setattr(coordination, "configured", lambda p: coordination.Mailbox(
        p, on_node, node="gway-004" if p == other else "gway-001"))
    other_ref = REF.replace("#140", "#141")
    other_runner = Mock(return_value=Mock(returncode=0))
    assert submit()["state"] == "awaiting_dispatch"
    assert nonblocking.submit(other_ref, AT, state_dir=other, runner=other_runner,
                              source="remote-api", trigger="mcp-submit")["state"] == "awaiting_dispatch"
    assert tick()["processed"][0]["state"] == "requested"
    sample = {"available": True, "plan": "plus", "applicable": True, "source": "codex_app_server_rate_limits", "remaining_percent": 90,
              "observed_at": NOW.isoformat(), "resets_at": (NOW + timedelta(hours=1)).isoformat()}
    result = nonblocking.tick_explicit(state_dir=other, runner=other_runner, now=NOW,
                                      budget_reader=lambda: {x: sample for x in ("five_hour", "weekly")},
                                      maintenance=lambda: False)
    assert result["processed"] == [{"issue": other_ref, "at": AT, "state": "requested",
                                    "admission_owner": "node"}]
    with admission(REF, AT, state_dir=root), admission(other_ref, AT, state_dir=other):
        assert coordination.configured(root).snapshot() == coordination.configured(other).snapshot() == []
    runner.assert_called_once()
    other_runner.assert_called_once()


def test_surviving_effect_blocks_restored_queue_after_process_exit(lab, on_node):
    import os

    root, _, runner, submit, tick, _ = lab
    submit()
    marker = root / "requests" / (_key(REF, AT) + ".json")
    before = marker.read_bytes()
    effect = root / "effect"

    def interrupted(*args, **kwargs):
        with effect.open("ab") as stream:
            stream.write(b"x")
            stream.flush()
            os.fsync(stream.fileno())
        os._exit(42)

    pid = os.fork()
    if pid == 0:
        try:
            tick(supervisor=interrupted)
        finally:
            os._exit(1)
    assert os.waitpid(pid, 0)[1] == 42 << 8
    pending, = (marker.parent / "unit-effects").glob("*.pending")
    for evidence in (pending.read_bytes(), b"{"):
        marker.write_bytes(before)
        pending.write_bytes(evidence)
        assert tick()["processed"][0]["state"] == "launch_unconfirmed"
        assert submit()["state"] == "already_requested"
        runner.assert_not_called()
        assert effect.read_bytes() == b"x"


def test_offline_restore_without_journal_never_replays_external_effect(lab, on_node):
    import os
    import shutil
    import sys
    from gway_agent_ops import quota_resume
    from gway_agent_ops.dispatch import Duplicate

    root, _, runner, submit, tick, _ = lab
    submit()
    requests = root / "requests"
    marker = requests / (_key(REF, AT) + ".json")
    original = marker.read_bytes()
    effect = root / "destination"

    def crash(*args, **kwargs):
        with effect.open("ab") as stream:
            stream.write(b"x")
            stream.flush()
            os.fsync(stream.fileno())
        os._exit(42)

    pid = os.fork()
    if not pid:
        try:
            tick(supervisor=crash)
        finally:
            os._exit(1)
    assert os.waitpid(pid, 0)[1] == 42 << 8
    shutil.move(requests, root / "surviving-original")
    requests.mkdir(mode=0o700)
    marker.write_bytes(original)
    for _ in range(2):
        result = subprocess.run([sys.executable, "-m", "gway_agent_ops.restore_issue",
                                 str(root), REF, AT], check=True, capture_output=True, text=True)
        assert json.loads(result.stdout) == dict(issue=REF, at=AT, producer_status="unknown",
                                                 automatic_resume=False)
        assert tick() == {}
        assert submit()["state"] == "launch_unconfirmed"
        runner.assert_not_called()
    with pytest.raises(Duplicate):
        with admission(REF, AT, state_dir=root):
            pytest.fail("unexpected direct admission")
    with pytest.raises(ValueError, match="restored_invocation_unknown"):
        quota_resume.schedule(REF, AT, root=root, automatic=True)
    with pytest.raises(ValueError, match="restored_invocation_unknown"):
        quota_resume.execute(REF, AT, root=root, generation="1" * 32)
    assert submit("arthexis/other#141")["state"] == "awaiting_dispatch"
    assert tick()["processed"][0]["issue"] == "arthexis/other#141"
    runner.assert_called_once()
    assert effect.read_bytes() == b"x"


def test_empty_destination_uses_only_bound_producer_evidence(lab, on_node, monkeypatch):
    from gway_agent_ops.restore_issue import reconcile

    root, _, runner, submit, tick, _ = lab
    producer = root / "original-node"
    producer.mkdir(mode=0o700)
    monkeypatch.setattr(coordination, "configured",
                        lambda _: coordination.Mailbox(root, on_node, node="gway-004"))
    assert reconcile(root, REF, AT, producer=producer)["producer_status"] == "unknown"
    enqueue(REF, AT, state_dir=producer, status="finished", exit_code=0, local_only=True)
    assert reconcile(root, REF, AT, producer=producer)["producer_status"] == "finished"
    report = producer / "local-reports" / (_key(REF, AT) + ".json")
    report.write_text(json.dumps({**json.loads(report.read_text()), "issue": "arthexis/other#1"}))
    assert reconcile(root, REF, AT, producer=producer)["producer_status"] == "unknown"
    assert submit()["state"] == "launch_unconfirmed"
    assert submit(REF.upper())["state"] == "launch_unconfirmed"
    assert tick() == {}
    runner.assert_not_called()


def test_dispatch_recovery_cli_uses_later_inventory_without_replaying(lab, on_node):
    import shutil
    import sys
    from tempfile import TemporaryDirectory

    root, _, runner, submit, tick, _ = lab

    def cli(*args, ok=True):
        result = subprocess.run([sys.executable, "-m", "gway_agent_ops", "recover-dispatch",
                                 *args], capture_output=True, text=True)
        assert result.returncode == (0 if ok else 1), result.stderr
        return json.loads(result.stdout)

    with TemporaryDirectory() as folder:
        archive = Path(folder) / "inventory"
        earlier = Path(folder) / "earlier"
        producer = Path(folder) / "producer"
        assert submit()["state"] == "awaiting_dispatch"
        shutil.copytree(root, producer)
        first = cli("capture", producer, earlier)
        later = "arthexis/later#2"
        enqueue(later, AT, state_dir=producer, status="finished", exit_code=0, local_only=True)
        captured = cli("capture", producer, archive)
        assert captured["status"] == "inventory_captured"
        assert captured["identities"] == 2
        from gway_agent_ops import dispatch_recovery
        empty = Path(folder) / "empty"
        empty.mkdir(mode=0o700)
        with patch.object(dispatch_recovery, "reconcile", return_value={}):
            with pytest.raises(ValueError, match="inventory changed"):
                dispatch_recovery.restore(empty, archive, captured["sha256"])
        assert cli("capture", producer, archive, ok=False)["status"] == "unverified"
        for path, digest in ((archive, first["sha256"]), (earlier, captured["sha256"])):
            failed = cli("restore", root, path, "--expected-sha256", digest, ok=False)
            assert failed["status"] == "unverified"
            assert tick() == {}
        for _ in range(2):
            restored = cli("restore", root, archive, "--expected-sha256", captured["sha256"])
            assert restored["status"] == "replay_suppressed"
            assert restored["unknown_reports"] == 1
            assert restored["automatic_resume"] is False
            assert submit()["state"] == submit(later)["state"] == "launch_unconfirmed"
            assert tick() == {}
            runner.assert_not_called()
        assert cli("restore", root, earlier, "--expected-sha256", first["sha256"],
                   ok=False)["status"] == "unverified"
        assert submit("arthexis/new#3")["state"] == "awaiting_dispatch"
        assert tick()["processed"][0]["issue"] == "arthexis/new#3"
        runner.assert_called_once()


def test_empty_stage_accepts_resubmission_without_replaying_queue(lab, on_node, monkeypatch):
    import sys
    from gway_agent_ops.dispatch import Duplicate
    from gway_agent_ops.restore_issue import CUTOFF

    root, _, runner, submit, tick, _ = lab
    command = [sys.executable, "-m", "gway_agent_ops", "recover-dispatch", "initialize", str(root)]
    result = subprocess.run(command, check=True, capture_output=True, text=True)
    cutoff = json.loads(result.stdout)["cutoff"]
    assert [p.name for p in root.iterdir()] == [CUTOFF]
    assert json.loads((root / CUTOFF).read_text()) == {"cutoff": cutoff}
    assert tick() == {}
    monkeypatch.setattr("gway_agent_ops.dispatch.DEFAULT_STATE", root)
    received = submit()
    assert received["state"] == "awaiting_dispatch"
    assert received["at"] > cutoff
    assert nonblocking.submit(REF, AT, state_dir=root)["state"] == "discarded"
    with pytest.raises(Duplicate):
        with admission(REF, cutoff, state_dir=root):
            pytest.fail("old identity admitted")
    runner.assert_not_called()
    new_at = received["at"]
    assert new_at > cutoff
    monkeypatch.setitem(globals(), "AT", new_at)
    assert submit()["state"] == "awaiting_dispatch"
    assert tick()["processed"][0]["state"] == "requested"
    with admission(REF, new_at, state_dir=root):
        enqueue(REF, new_at, state_dir=root, status="finished", exit_code=0)
    assert observe(REF, new_at, state_dir=root)["state"] == "finished"
    assert submit()["state"] == "already_requested"
    assert tick() == {}
    runner.assert_called_once()
    assert subprocess.run(command, capture_output=True).returncode != 0
    assert observe(REF, new_at, state_dir=root)["state"] == "finished"
    assert not (root / "restored-issues").exists()


def test_upgrade_rejects_late_grant_without_launch(lab):
    from gway_agent_ops.upgrade_dispatch import cut_pending
    root, box, runner, submit, tick, decision = lab
    assert submit()["state"] == "awaiting_grant"
    original, = box().snapshot()
    assert cut_pending(root, home=root) == 1
    assert box().snapshot() == []
    with pytest.raises(ValueError):
        box().apply([{**original,"state":"reserved"}])
    assert box().submission(REF, AT, create=False) == ("absent", None)
    assert tick() == {}
    runner.assert_not_called()


def test_mobile_cli_authorized_resend_uses_provider_identity(tmp_path, monkeypatch, capsys):
    from gway_agent_ops import cli, dispatch
    from gway_agent_ops.restore_issue import initialize
    cutoff = initialize(tmp_path)["cutoff"]
    monkeypatch.setattr(dispatch, "DEFAULT_STATE", tmp_path)
    monkeypatch.setattr(nonblocking, "DEFAULT_STATE", tmp_path)
    monkeypatch.setattr(nonblocking, "resolve", lambda ref: {"labels": []})
    monkeypatch.setattr(nonblocking, "_launch_prerequisites", lambda: "/fixture")
    with patch.object(nonblocking, "_launch", side_effect=lambda ref, at, *args:
                      dict(issue=ref, at=at, state="requested")) as launch:
        assert cli.main(["submit", REF, "--at", AT, "--origin", "remote-api",
                         "--execution-mode", "automatic", "--json"]) == 0
        result = json.loads(capsys.readouterr().out)["data"]
        assert result["at"] > cutoff
        assert launch.call_args.args[:2] == (REF, result["at"])
        assert nonblocking.submit(REF, AT, state_dir=tmp_path)["state"] == "discarded"
        launch.assert_called_once()
