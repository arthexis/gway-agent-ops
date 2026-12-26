from datetime import datetime, timezone, timedelta
import json

from gway_agent_ops import coordination as c
from gway_agent_ops.stale_recovery import reconcile_orphan_grants
from gway_agent_ops.dispatch import timestamp
from gway_agent_ops.reporting import _key
from gway_agent_ops.background import _atomic

REF = "arthexis/example#17"
AT = "2026-12-01T00:00:00.000000Z"
NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)


def mailbox(tmp_path, monkeypatch, ref=REF, at=AT):
    box = c.Mailbox(tmp_path, {"epoch": "a"*32, "members": ["gway-001"],
                              "general_pickup_accepted": False}, node="gway-001")
    monkeypatch.setattr(c, "configured", lambda *a, **kw: box)
    box.submission(ref, at)
    with box.tx() as db:
        db.execute("UPDATE intents SET state='reserved'")
    return box


def test_old_mailbox_only_grant_reconciles_once(tmp_path, monkeypatch):
    box = mailbox(tmp_path, monkeypatch)
    assert reconcile_orphan_grants(state_dir=tmp_path, now=NOW)["recovered"] == []
    assert box.submission(REF, AT, create=False)[0] == "reserved"
    assert reconcile_orphan_grants(state_dir=tmp_path, now=NOW+timedelta(minutes=16))["recovered"] == [REF]
    assert box.submission(REF, AT, create=False)[0] == "terminal"
    assert reconcile_orphan_grants(state_dir=tmp_path, now=NOW)["recovered"] == []


def test_recent_or_local_request_is_not_orphan(tmp_path, monkeypatch):
    recent = timestamp("2026-12-02T23:00:00Z")
    box = mailbox(tmp_path, monkeypatch, at=recent)
    assert reconcile_orphan_grants(state_dir=tmp_path, now=NOW)["recovered"] == []
    assert box.submission(REF, recent, create=False)[0] == "reserved"
    with box.tx() as db:
        db.execute("DELETE FROM intents")
    box = mailbox(tmp_path, monkeypatch)
    requests = tmp_path / "requests"
    requests.mkdir(mode=0o700)
    _atomic(requests / (_key(REF, AT)+".json"), {"issue": REF, "at": AT, "state": "requested"})
    assert reconcile_orphan_grants(state_dir=tmp_path, now=NOW)["recovered"] == []
    assert box.submission(REF, AT, create=False)[0] == "reserved"


def test_active_retry_resets_observation_grace(tmp_path, monkeypatch):
    box = mailbox(tmp_path, monkeypatch)
    reconcile_orphan_grants(state_dir=tmp_path, now=NOW)
    assert reconcile_orphan_grants(state_dir=tmp_path,
        now=NOW+timedelta(minutes=16), exclude=(REF, AT))["recovered"] == []
    assert box.submission(REF, AT, create=False)[0] == "reserved"
    assert reconcile_orphan_grants(state_dir=tmp_path,
        now=NOW+timedelta(minutes=17))["recovered"] == []


def test_restore_after_first_observation_keeps_unknown_grant(tmp_path, monkeypatch):
    import pytest
    from gway_agent_ops.restore_issue import reconcile

    box = mailbox(tmp_path, monkeypatch)
    reconcile_orphan_grants(state_dir=tmp_path, now=NOW)
    reconcile(tmp_path, REF, AT)
    later = NOW + timedelta(minutes=16)
    assert reconcile_orphan_grants(state_dir=tmp_path, now=later)["recovered"] == []
    with pytest.raises(c.CoordinationError):
        c.reconcile_terminal(REF, AT, root=tmp_path, orphan_only=True)
    assert box.submission(REF, AT, create=False)[0] == "reserved"
