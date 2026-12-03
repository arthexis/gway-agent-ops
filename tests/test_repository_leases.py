from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from gway_agent_ops import background, capacity, coordination, repository_leases as r
from gway_agent_ops.dispatch import admission, timestamp, Busy
from gway_agent_ops.nonblocking import _local_admission
from gway_agent_ops.workspace_access import writer
from gway_agent_ops.admission_status import status

REF = "arthexis/example#19"


def test_any_lease_record_blocks_admission_without_library(tmp_path, monkeypatch):
    monkeypatch.setattr(coordination, "configured", lambda *args: None)
    root = tmp_path / "state"
    path = r.path_for(root, REF)
    from gway_agent_ops.dispatch import _private_directory
    _private_directory(root)
    _private_directory(path.parent)
    background._atomic(path, {"resource": "repo:arthexis/example"})
    assert _local_admission(root, REF, timestamp(), "direct-cli")["reason"] == "repository_active"
    with pytest.raises(Busy, match="external durable lease"):
        with admission(REF, timestamp(), state_dir=root):
            pytest.fail("lease bypass")
    assert status(state_dir=root)["active_count"] == 0
    assert status(state_dir=root)["repository_leases"][0]["repository"] == "arthexis/example"
    with pytest.raises(ValueError, match="not_enabled"):
        with writer("arthexis/example", actor="remote", root=root):
            pytest.fail("lease bypass")


def test_activation_gate_rejects_coordinated_node(tmp_path, monkeypatch):
    root = tmp_path
    with pytest.raises(ValueError, match="not_enabled"):
        r.require_local_activation(root)
    background._atomic(root/"repository-leases-enabled.json",
                       {"schema":1,"mode":"local-only","admission_migrated":True})
    monkeypatch.setattr(coordination, "configured", lambda *args: object())
    with pytest.raises(ValueError, match="watchtower"):
        r.require_local_activation(root)


def test_live_cross_project_lease(tmp_path, monkeypatch):
    pytest.importorskip("gway_reserve")
    root = tmp_path / "state"
    from gway_agent_ops.dispatch import _private_directory
    _private_directory(root)
    monkeypatch.setattr(coordination, "configured", lambda *args: None)
    background._atomic(root/"repository-leases-enabled.json",
                       {"schema":1,"mode":"local-only","admission_migrated":True})
    row = r.manage("acquire", "arthexis/example", owner="remote", root=root)
    token = row["reservation"]
    with pytest.raises(Busy):
        with admission(REF, timestamp(), state_dir=root):
            pytest.fail("lease bypass")
    with writer("arthexis/example", actor="remote", root=root, token=token):
        assert capacity.locked(capacity.repo_lock(root, REF))
        with pytest.raises(ValueError):
            r.manage("release", "arthexis/example", token=token, root=root)
    with pytest.raises(ValueError):
        with writer("arthexis/example", actor="remote", root=root, token="a"*64):
            pytest.fail("wrong token")
    r.manage("renew", "arthexis/example", token=token, root=root)
    r.manage("release", "arthexis/example", token=token, root=root)
    assert not r.present(root, REF)
    with admission(REF, timestamp(), state_dir=root):
        pass


def test_expired_repository_lease_requires_preservation(tmp_path, monkeypatch):
    pytest.importorskip("gway_reserve")
    root = tmp_path / "state"
    from gway_agent_ops.dispatch import _private_directory
    _private_directory(root)
    monkeypatch.setattr(coordination, "configured", lambda *args: None)
    background._atomic(root/"repository-leases-enabled.json",
                       {"schema":1,"mode":"local-only","admission_migrated":True})
    with patch("gway_reserve.core.time.monotonic_ns", return_value=0):
        row = r.manage("acquire", "arthexis/example", owner="remote", ttl=1, root=root)
    with patch("gway_reserve.core.time.monotonic_ns", return_value=2*10**9):
        assert r.manage("reconcile", "arthexis/example", root=root)["state"] == "reconcile_required"
        assert r.present(root, REF)
        with pytest.raises(Busy):
            with admission(REF, timestamp(), state_dir=root):
                pytest.fail("expired lease bypass")
        with pytest.raises(ValueError):
            with writer("arthexis/example", actor="remote", root=root, token=row["reservation"]):
                pytest.fail("expired token")
        r.manage("release", "arthexis/example", token=row["reservation"], root=root)
    assert not r.present(root, REF)


def test_projection_distinguishes_local_dispatch_and_lease(tmp_path, monkeypatch):
    root = tmp_path / "state"
    from gway_agent_ops.dispatch import _private_directory
    _private_directory(root)
    monkeypatch.setattr(coordination, "configured", lambda *args: None)
    monkeypatch.setattr(coordination, "coordination_status", lambda: {"mode": "legacy"})
    assert r.manage("status", "arthexis/example", root=root)["state"] == "free"
    with admission(REF, timestamp(), state_dir=root):
        assert r.manage("status", "arthexis/example", root=root)["state"] == "locked"
    assert r.manage("status", "arthexis/example", root=root)["state"] == "dispatch_reserved"
    assert r.manage("list", root=root) == []


def test_inventory_reports_live_and_expired_without_bearer(tmp_path, monkeypatch):
    from gway_agent_ops.dispatch import _private_directory
    root = tmp_path / "state"
    _private_directory(root)
    monkeypatch.setattr(coordination, "configured", lambda *args: None)
    monkeypatch.setattr(coordination, "coordination_status", lambda: {"mode": "legacy"})
    background._atomic(root/"repository-leases-enabled.json",
                       {"schema":1,"mode":"local-only","admission_migrated":True})
    with patch("gway_reserve.core.time.monotonic_ns", return_value=0):
        lease = r.manage("acquire", "arthexis/example", owner="remote", ttl=1, root=root)
        view = r.manage("list", root=root)
        assert len(view) == 1 and view[0]["state"] == "reserved"
        assert lease["reservation"] not in str(view) and "digest" not in view[0]
    with patch("gway_reserve.core.time.monotonic_ns", return_value=2*10**9):
        view = r.manage("status", "arthexis/example", root=root)
        assert view["state"] == "reconcile_required"
        assert r.manage("list", root=root)[0]["state"] == "reconcile_required"
