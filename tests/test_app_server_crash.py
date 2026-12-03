"""Real subprocess exit boundaries; no Codex process or inference."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from gway_agent_ops.app_server_journal import Journal
from gway_agent_ops.app_server_transport import Unconfirmed
from gway_agent_ops import app_server_recovery, coordination, observation
from gway_agent_ops.dispatch import admission, Busy, timestamp
from test_background_continuation import REF, AT, THREAD
from test_managed_app_server import TURN


CHILD = """
import os, sys
from pathlib import Path
from gway_agent_ops.app_server_journal import Journal
ref, at, root, thread, turn, phase = sys.argv[1:]
j = Journal(ref, at, root=Path(root)).create(workspace=root, codex_home=root,
    policy="a"*64, account="b"*64)
if phase != "prepared":
    j.transition("launch_pending", thread_id=thread)
if phase in ("acknowledged", "interrupt_sent", "terminal_observed", "process_reaped"):
    j.transition("acknowledged", thread_id=thread, turn_id=turn)
if phase == "interrupt_sent":
    j.request_interrupt()
    assert j.claim_interrupt(thread, turn)
if phase in ("terminal_observed", "process_reaped"):
    j.transition("terminal_observed", thread_id=thread, turn_id=turn, status="failed")
if phase == "process_reaped":
    j.transition("process_reaped")
os._exit(77)
"""


@pytest.mark.parametrize("phase", ["prepared", "launch_pending", "acknowledged",
    "interrupt_sent", "terminal_observed", "process_reaped"])
def test_abrupt_worker_exit_retains_accepted_reservation(tmp_path, monkeypatch, phase):
    monkeypatch.setattr(coordination, "configured", lambda *a, **kw: None)
    with admission(REF, AT, state_dir=tmp_path):
        result = subprocess.run([sys.executable, "-B", "-c", CHILD, REF, AT,
            str(tmp_path), THREAD, TURN, phase], capture_output=True, timeout=10)
        assert result.returncode == 77, result.stderr
    journal = Journal(REF, AT, root=tmp_path)
    row = journal.read()
    assert row["phase"] == ("acknowledged" if phase == "interrupt_sent" else phase)
    if phase == "interrupt_sent":
        assert row["interrupt"] == "sent"
        assert not journal.claim_interrupt(THREAD, TURN)
    if phase == "process_reaped":
        assert journal.confirm(1)["terminal_status"] == "failed"
    else:
        with pytest.raises(Unconfirmed):
            journal.confirm(1)
    # Even a durable terminal/reaped journal isn't a report. No synthetic
    # success, continuation or release after abrupt worker exit.
    assert observation.observe(REF, AT, state_dir=tmp_path)["state"] == "accepted"
    with pytest.raises(Busy):
        with admission("arthexis/example#20", timestamp(), state_dir=tmp_path):
            pytest.fail("uncertain repo must remain reserved")
    if phase in ("prepared", "launch_pending"):
        data = app_server_recovery.inspect(REF, AT, root=tmp_path,
            reader=lambda *a: pytest.fail("unknown identity must not query history"))
        assert not data["release_authorized"]
