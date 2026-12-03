import json
from unittest.mock import patch

import pytest

from gway_agent_ops.app_server_journal import Journal
from gway_agent_ops.app_server_transport import Unconfirmed
from gway_agent_ops import cli
from test_background_continuation import REF, AT, THREAD
from test_managed_app_server import TURN, OTHER


def test_interrupt_journal_is_idempotent_and_exact(tmp_path):
    j = Journal(REF, AT, root=tmp_path).create(workspace=tmp_path,
        codex_home=tmp_path, policy="a"*64, account="b"*64)
    assert j.request_interrupt()["state"] == "turn_not_interruptible"
    j.transition("launch_pending", thread_id=THREAD)
    assert j.request_interrupt()["state"] == "turn_not_interruptible"
    j.transition("acknowledged", thread_id=THREAD, turn_id=TURN)
    assert j.request_interrupt()["state"] == "interrupt_requested"
    assert j.request_interrupt()["state"] == "interrupt_requested"
    with pytest.raises(Unconfirmed):
        j.claim_interrupt(THREAD, OTHER)
    assert j.claim_interrupt(THREAD, TURN)
    assert not j.claim_interrupt(THREAD, TURN)
    assert j.request_interrupt()["state"] == "interrupt_sent"
    j.acknowledge_interrupt(THREAD, TURN)
    assert j.request_interrupt()["state"] == "interrupt_acknowledged"
    with pytest.raises(Unconfirmed):
        j.confirm(1)
    j.transition("terminal_observed", thread_id=THREAD, turn_id=TURN, status="interrupted")
    j.transition("process_reaped")
    assert j.confirm(1)["interrupt"] == "acknowledged"
    assert j.request_interrupt()["state"] == "turn_not_interruptible"


def test_interrupt_cli_reports_request_not_completion(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_runtime_environment", lambda: None)
    with patch.object(Journal, "request_interrupt", return_value={
            "state": "interrupt_requested", "release_authorized": False}):
        assert cli.main(["app-server-interrupt", REF, "--at", AT, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["state"] == "interrupt_requested"
    assert data["release_authorized"] is False
