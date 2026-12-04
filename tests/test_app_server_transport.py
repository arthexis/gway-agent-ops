"""Protocol fixtures use the 0.173.0 generated schema (epic #157)."""
import json
import subprocess
import sys
import time
from unittest.mock import Mock, patch

import pytest

from gway_agent_ops import app_server_transport as rpc, pickup_budget


@pytest.mark.parametrize("raw", [
    b'{"id":1,"id":2}\n', b'{"value":NaN}\n', b'[]\n', b'{}',
])
def test_reject_invalid_frames(raw):
    with pytest.raises(ValueError):
        rpc._decode(raw)


def test_handshake_and_quota_request_against_real_stdio():
    script = """
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if message["method"] == "initialized":
        continue
    if message["method"] == "initialize":
        result = {}
    else:
        assert message == {"id": 2, "method": "account/rateLimits/read"}
        result = {"rateLimits": {}}
    sys.stdout.write(json.dumps({"method":"notice","params":{}}) + "\\n")
    sys.stdout.write(json.dumps({"id":message["id"], "result":result}) + "\\n")
    sys.stdout.flush()
"""
    with subprocess.Popen([sys.executable, "-u", "-c", script],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            wire = rpc.Wire(child, time.monotonic() + 3)
            assert rpc.initialize(wire) == {}
            assert rpc._rpc(wire, 2, "account/rateLimits/read") == {"rateLimits": {}}
        finally:
            child.terminate()


def test_rpc_never_treats_server_request_as_response():
    wire = Mock()
    wire.receive.return_value = {"id": 2, "method": "item/commandExecution/requestApproval"}
    with pytest.raises(rpc.Unconfirmed, match="unexpected_request"):
        rpc._rpc(wire, 2, "account/rateLimits/read")


def test_wrong_response_id_fails_closed():
    wire = Mock()
    wire.receive.return_value = {"id": True, "result": {}}
    with pytest.raises(rpc.Unconfirmed, match="rpc_unconfirmed"):
        rpc._rpc(wire, 1, "initialize", {})


def test_quota_diagnostic_redacts_exception():
    with patch.object(pickup_budget, "runtime_context", side_effect=ValueError("SECRET")):
        result = pickup_budget.read_live_budgets_diagnostic()
    assert result["stage"] == "runtime_context"
    assert "SECRET" not in json.dumps(result)
    assert not any(w["available"] for w in result["budgets"].values())


def test_quota_diagnostic_rpc_stage_and_cleanup():
    child = Mock()
    with patch.object(pickup_budget, "runtime_context", return_value={"environment": {}}), \
         patch.object(pickup_budget, "resolve_codex_binary", return_value="codex"), \
         patch.object(pickup_budget, "verify_version"), \
         patch.object(pickup_budget.subprocess, "Popen", return_value=child), \
         patch.object(pickup_budget, "Wire"), \
         patch.object(pickup_budget, "initialize"), \
         patch.object(pickup_budget, "_rpc", side_effect=rpc.Unconfirmed("SECRET")):
        result = pickup_budget.read_live_budgets_diagnostic()
    assert result["stage"] == "rate_limits_rpc"
    assert "SECRET" not in json.dumps(result)
    child.terminate.assert_called_once()
    assert not any(w["available"] for w in result["budgets"].values())


def test_disconnect_and_partial_frame_are_not_success():
    with subprocess.Popen([sys.executable, "-u", "-c", "import sys; sys.stdout.write('{}')"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        wire = rpc.Wire(child, time.monotonic() + 3)
        with pytest.raises(rpc.Unconfirmed, match="disconnected"):
            while True:
                wire.receive()


def test_diagnostic_reason_only_returns_allowlisted_codes():
    assert rpc.diagnostic_reason(rpc.Unconfirmed("app_server_disconnected")) == "app_server_disconnected"
    assert rpc.diagnostic_reason(ValueError("sensitive provider detail")) == "unavailable"
    assert rpc.diagnostic_reason(rpc.Unconfirmed({"raw": "secret"})) == "unavailable"


def test_quota_diagnostic_cli_preserves_degraded_exit(monkeypatch, capsys):
    from gway_agent_ops import cli
    monkeypatch.setattr(cli, "load_runtime_environment", lambda: None)
    monkeypatch.setattr(pickup_budget, "read_live_budgets_diagnostic", lambda: {
        "stage": "initialize", "reason": "app_server_disconnected",
        "budgets": pickup_budget._unavailable(),
    })
    assert cli.main(["quota-diagnostic", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "degraded"
    assert result["data"]["reason"] == "app_server_disconnected"



def test_overflow_float_is_not_finite():
    with pytest.raises(ValueError, match="invalid_rpc_constant"):
        rpc._decode(b'{"value":1e999}\n')


def test_read_deadline_with_silent_child():
    with subprocess.Popen([sys.executable, "-u", "-c", "import time; time.sleep(10)"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            wire = rpc.Wire(child, time.monotonic() + 0.1)
            with pytest.raises(rpc.Unconfirmed, match="deadline"):
                while True:
                    wire.receive()
        finally:
            child.terminate()


def test_aggregate_limit_rejects_large_response():
    with subprocess.Popen([sys.executable, "-u", "-c", "print('{}' * 100)"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        wire = rpc.Wire(child, time.monotonic() + 3, max_total=16)
        with pytest.raises(rpc.Unconfirmed, match="output_limit"):
            while True:
                wire.receive()


def test_initial_buffer_bound_and_provider_error_redaction():
    wire = Mock()
    wire.receive.return_value = {"method": "notice", "params": {}}
    with pytest.raises(rpc.Unconfirmed, match="start_event_limit"):
        rpc._rpc(wire, 1, "initialize", {}, buffer=[])
    wire.receive.return_value = {"id": 1, "error": {"message": "private payload"}}
    with pytest.raises(rpc.Unconfirmed, match="^app_server_rpc_error$"):
        rpc._rpc(wire, 1, "initialize", {})


def test_version_guard_rejects_drift_without_raw_output():
    with patch.object(rpc.subprocess, "run", return_value=Mock(stdout="future version private")):
        with pytest.raises(ValueError, match="^unsupported_codex_native_protocol$"):
            rpc.verify_version("codex", {})


@pytest.mark.parametrize("version", ["codex-cli 0.173.0", "codex-cli 0.174.0"])
def test_version_guard_accepts_exact_verified_versions(version):
    with patch.object(rpc.subprocess, "run", return_value=Mock(stdout=version+"\n")):
        rpc.verify_version("codex", {})


@pytest.mark.parametrize("version", ["codex-cli 0.174.1","codex-cli 0.175.0","codex-cli 0.174.0-dev"])
def test_version_guard_rejects_unverified_patch_and_future_versions(version):
    with patch.object(rpc.subprocess, "run", return_value=Mock(stdout=version)):
        with pytest.raises(ValueError, match="unsupported_codex_native_protocol"):
            rpc.verify_version("codex", {})
