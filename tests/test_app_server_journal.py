from pathlib import Path
import pytest

from gway_agent_ops.app_server_journal import Journal
from gway_agent_ops.app_server_transport import Unconfirmed
from test_background_continuation import REF, AT, THREAD
from test_managed_app_server import TURN, OTHER


def create(tmp_path, prior=None):
    return Journal(REF, AT, root=tmp_path).create(workspace=tmp_path,
        codex_home=tmp_path, policy="a"*64, account="b"*64, prior=prior)


def test_crash_boundaries_and_exact_identity(tmp_path):
    j = create(tmp_path)
    for phase, fields in [
        ("launch_pending", {"thread_id": THREAD}),
        ("acknowledged", {"thread_id": THREAD, "turn_id": TURN}),
        ("terminal_observed", {"thread_id": THREAD, "turn_id": TURN,
                               "status": "failed", "error_code": "usageLimitExceeded"}),
    ]:
        j.transition(phase, **fields)
        reopened = Journal(REF, AT, root=tmp_path)
        assert reopened.read()["phase"] == phase
        with pytest.raises(Unconfirmed):
            reopened.confirm(1)
    j.transition("process_reaped")
    assert j.confirm(1)["error_code"] == "usageLimitExceeded"
    with pytest.raises(Unconfirmed):
        j.confirm(0)
    assert j.path.stat().st_mode & 0o077 == 0


def test_duplicate_or_mismatched_transition_fails_closed(tmp_path):
    j = create(tmp_path, prior=THREAD)
    with pytest.raises(Unconfirmed):
        create(tmp_path, prior=THREAD)
    with pytest.raises(Unconfirmed):
        j.transition("acknowledged", thread_id=THREAD, turn_id=TURN)
    with pytest.raises(Unconfirmed):
        j.transition("launch_pending", thread_id=OTHER)
    j.transition("launch_pending", thread_id=THREAD)
    with pytest.raises(Unconfirmed):
        j.transition("launch_pending", thread_id=THREAD)
    j.transition("acknowledged", thread_id=THREAD, turn_id=TURN)
    with pytest.raises(Unconfirmed):
        j.transition("terminal_observed", thread_id=THREAD, turn_id=OTHER, status="completed")
    assert j.read()["phase"] == "acknowledged"
