"""A nested pytest run with deliberately inherited fake operator settings."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import socket
import subprocess

import pytest

from gway_agent_ops import activity_feed, coordination, lcd_notification, reporting, scheduler
from gway_agent_ops.runtime import _same_user_runtime_dir
from gway_agent_ops.task_ledger import TaskLedger

REF = "arthexis/example#19"
AT = "2026-11-24T07:00:00.000000Z"


def test_host_configuration_and_partial_fixtures_isolated(tmp_path, monkeypatch):
    fake_host = Path(os.environ["_AGENTOPS_TEST_OLD_HOME"])
    assert Path.home() != fake_host
    assert "GWAY_AGENT_SEED_CODEX_HOME" not in os.environ
    assert "GH_TOKEN" not in os.environ
    assert Path(os.environ["CODEX_HOME"]).is_relative_to(Path(os.environ["_AGENTOPS_TEST_ROOT"]))
    with pytest.raises(PermissionError, match="host path denied"):
        (fake_host / ".config/gway-agent-ops/lcd-notifications.enabled").read_text()
    with pytest.raises(PermissionError, match="host path denied"):
        Path("/etc/gway-agent-ops/coordination.json").read_text()
    with pytest.raises(PermissionError, match="network lookup denied"):
        socket.getaddrinfo("example.invalid", 443)
    with pytest.raises(PermissionError, match="live command denied"):
        subprocess.run(["sound", "warning"], check=True)

    monkeypatch.setattr(socket, "gethostname", lambda: "gway-001")
    state = tmp_path / "state"
    assert coordination.configured(state) is None
    assert _same_user_runtime_dir() is None
    assert not lcd_notification.enabled()
    assert not activity_feed.enabled()
    one = reporting.enqueue(REF, AT, status="interrupted", state_dir=state)
    two = reporting.enqueue(REF, AT, status="interrupted", state_dir=state)
    assert one == two
    assert len(list((state / "outbox").glob("*.json"))) == 1
    assert not (state / coordination.DB).exists()

    ledger = tmp_path / "ledger" / "tasks.sqlite3"
    with TaskLedger(ledger) as entry:
        entry.discover(REF)
        entry.decide(REF, "approve", actor="operator")
    now = datetime(2026, 11, 24, 7, tzinfo=timezone.utc)
    trusted = lambda _ref: {"labels": [], "state": "open", "creator": "arthexis"}
    scheduler.create(REF, "2026-11-24T08:00:00Z", ledger_path=ledger, now=now, resolver=trusted)
    result = scheduler.tick(ledger_path=ledger, now=now + timedelta(hours=2),
                           resolver=lambda _ref: {"labels": [], "state": "closed", "creator": "arthexis"},
                           submitter=lambda *_args, **_kw: pytest.fail("blocked schedule submitted"))
    assert result["results"][0]["state"] == "blocked"
    # A regular Python child must inherit the isolation, not reprobe /etc.
    child = subprocess.run([os.sys.executable, "-c", "from gway_agent_ops.coordination import load_config; assert load_config() is None"],
                           check=True, text=True, capture_output=True, timeout=8)
    assert not child.stderr
