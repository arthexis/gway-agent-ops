import json
import sys
from unittest.mock import patch
import pytest

from gway_agent_ops import workspace_sessions as s, distributed_leases as d
from gway_agent_ops import background, repository_leases as r, mcp_stdio
from test_distributed_leases import native, fixture, managed, decision, REPO, REF

SID="1"*32


@pytest.fixture
def enabled(fixture):
    path,root,box=fixture
    background._atomic(root/"workspace-sessions-enabled.json",
                       {"schema":1,"repositories":[REPO]})
    return path,root,box


def open_(root):
    return s.open_session(SID,REPO,ttl=60,root=root)


def test_session_round_trip_across_calls(enabled):
    path,root,box=enabled
    assert open_(root)["state"]=="pending"
    record=s._read(root/"workspace-sessions"/(SID+".json"))
    assert record["token"] not in str(s.status(SID,root=root))
    with pytest.raises(ValueError):
        s.run(SID,["true"],root=root)
    assert open_(root)["state"]=="pending"
    assert s._read(root/"workspace-sessions"/(SID+".json"))["token"]==record["token"]
    decision(box,"reserved")
    assert open_(root)["state"]=="reserved"
    command=[sys.executable,"-c","import os; from pathlib import Path; assert 'GWAY_RESERVATION' not in os.environ; Path('session.txt').write_text('ok')"]
    assert s.run(SID,command,root=root)==0
    assert s.run(SID,[sys.executable,"-c","from pathlib import Path; assert Path('session.txt').read_text()=='ok'"],root=root)==0
    assert s.renew(SID,ttl=120,root=root)["state"]=="reserved"
    assert s.close(SID,root=root)["state"]=="release_pending"
    with pytest.raises(ValueError):
        s.run(SID,["true"],root=root)
    decision(box,"released")
    assert d.sweep(root)["recovered"]==[REPO]
    assert s.status(SID,root=root)["state"]=="closed"
    assert s.close(SID,root=root)["state"]=="closed"
    with pytest.raises(ValueError,match="retired"):
        open_(root)
    archive=path.parent/r.manage("archives",root=root)[0]["archive"]
    assert (archive/"session.txt").read_text()=="ok"


def test_disabled_and_changed_arguments(fixture):
    _,root,_=fixture
    with pytest.raises((ValueError,OSError)):
        open_(root)
    background._atomic(root/"workspace-sessions-enabled.json",{"schema":1,"repositories":[REPO]})
    open_(root)
    with pytest.raises(ValueError,match="request_changed"):
        s.open_session(SID,REPO,ttl=61,root=root)
    with pytest.raises(ValueError):
        s.open_session("../bad",REPO,root=root)


def test_crash_before_session_attach_reuses_exact_secret(enabled,monkeypatch):
    _,root,box=enabled
    open_(root)
    decision(box,"reserved")
    atomic=background._atomic
    def fail(path,row):
        if path.parent.name=="workspace-sessions" and row.get("phase")=="attached":
            raise OSError("synthetic")
        atomic(path,row)
    with monkeypatch.context() as mp:
        mp.setattr(background,"_atomic",fail)
        with pytest.raises(OSError):
            open_(root)
    assert r.path_for(root,REF).exists()
    assert open_(root)["state"]=="reserved"


def test_pending_cancellation_and_no_reopen(enabled):
    path,root,box=enabled
    open_(root)
    assert s.close(SID,root=root)["state"]=="cancelling"
    decision(box,"reserved")
    assert s.close(SID,root=root)["state"]=="release_pending"
    decision(box,"released")
    assert d.sweep(root)["recovered"]==[REPO]
    assert s.close(SID,root=root)["state"]=="closed"
    assert path.exists()


def test_mcp_catalog_scope_and_routing():
    tools={t["name"]:t for t in mcp_stdio.TOOLS}
    for op in ("open","renew","close"):
        assert tools["workspace_session_"+op]["annotations"]["readOnlyHint"] is False
    assert tools["workspace_session_status"]["annotations"]["readOnlyHint"] is True
    assert "workspace_session_run" not in tools
    with patch.object(s,"open_session",return_value={"state":"pending"}) as open_mock:
        data=mcp_stdio.call_tool("workspace_session_open",{"session_id":SID,"repository":REPO,"ttl":60})
        assert data=={"state":"pending"}
        open_mock.assert_called_once_with(SID,REPO,ttl=60)
        with pytest.raises(ValueError):
            mcp_stdio.call_tool("workspace_session_open",{"session_id":SID,"repository":REPO,"command":"anything"})


def test_sweep_completes_interrupted_close_and_fences_successor(enabled,monkeypatch):
    path,root,box=enabled
    open_(root)
    decision(box,"reserved")
    open_(root)
    with patch.object(d,"retire",side_effect=OSError("interrupted before retirement")):
        with pytest.raises(OSError):
            s.close(SID,root=root)
    with pytest.raises(ValueError):
        s.run(SID,["true"],root=root)
    assert s.sweep(root)["unresolved"]==[SID]
    decision(box,"released")
    assert d.sweep(root)["recovered"]==[REPO]
    # Old session cannot access or retire a new lease for the same repo.
    from gway_agent_ops import workspace_parking as p
    import subprocess
    path.mkdir()
    subprocess.run(["git","init","-q",str(path)],check=True)
    subprocess.run(["git","-C",str(path),"remote","add","origin","https://github.com/arthexis/example.git"],check=True)
    p.mark_created(path,REPO)
    sid2="2"*32
    assert s.open_session(sid2,REPO,root=root)["state"]=="pending"
    assert s.status(SID,root=root)["state"]=="closed"
    assert s.sweep(root)["closed"]==[SID]
    assert s.close(SID,root=root)["state"]=="closed"
    assert s.status(sid2,root=root)["state"]=="pending"


def test_session_epoch_fences_reconnect(enabled):
    _,root,box=enabled
    open_(root)
    box.config["epoch"]="f"*32
    for action in (lambda:open_(root),lambda:s.status(SID,root=root),
                   lambda:s.close(SID,root=root)):
        with pytest.raises(ValueError,match="epoch"):
            action()
    assert d.present(root,REPO)


def test_missing_status_does_not_create_root_or_locks(tmp_path):
    root = tmp_path / "absent"
    with pytest.raises(FileNotFoundError):
        s.status(SID, root=root)
    assert not root.exists()
    root.mkdir(mode=0o700)
    (root / "workspace-sessions").mkdir(mode=0o700)
    with pytest.raises(FileNotFoundError):
        s.status(SID, root=root)
    assert list((root / "workspace-sessions").iterdir()) == []


@pytest.mark.parametrize("active", [False, True])
def test_status_does_not_create_or_write_and_keeps_readers_compatible(enabled, monkeypatch, active):
    import fcntl
    import os
    from pathlib import Path

    _, root, box = enabled
    open_(root)
    if active:
        decision(box, "reserved")
        open_(root)
    before = {str(p.relative_to(root)): (p.stat().st_mtime_ns, p.read_bytes())
              for p in root.rglob("*") if p.is_file()}
    registry = root / "workspace-sessions" / "registry.lock"
    original_open, original_flock = os.open, fcntl.flock

    def only_read(path, flags, *args, **kwargs):
        assert flags & (os.O_CREAT | os.O_RDWR | os.O_WRONLY) == 0
        return original_open(path, flags, *args, **kwargs)

    def only_shared(fd, operation):
        assert operation == fcntl.LOCK_SH | fcntl.LOCK_NB
        return original_flock(fd, operation)

    with monkeypatch.context() as guarded:
        guarded.setattr(Path, "mkdir", lambda *a, **kw: pytest.fail("unexpected mkdir"))
        guarded.setattr(type(box), "tx", lambda *a, **kw: pytest.fail("write transaction"))
        guarded.setattr(os, "open", only_read)
        guarded.setattr(fcntl, "flock", only_shared)
        with background._read_lock(registry):
            assert s.status(SID, root=root) == {
                "session_id": SID, "repository": REPO,
                "state": "reserved" if active else "pending", "scope": "watchtower",
            }
    assert {str(p.relative_to(root)): (p.stat().st_mtime_ns, p.read_bytes())
            for p in root.rglob("*") if p.is_file()} == before


def test_status_preserves_busy_behavior_and_can_read_during_mailbox_write_intent(enabled):
    import sqlite3

    _, root, box = enabled
    open_(root)
    with r.store(root).locked("repo:" + REPO):
        assert s.status(SID, root=root)["state"] == "locked"
    with background._lock(root / "workspace-sessions" / "registry.lock"):
        with pytest.raises(BlockingIOError):
            s.status(SID, root=root)
    db = sqlite3.connect(box.path)
    try:
        db.execute("BEGIN IMMEDIATE")
        assert s.status(SID, root=root)["state"] == "pending"
    finally:
        db.close()


def test_status_fails_closed_if_journal_changes_before_projection(enabled, monkeypatch):
    _, root, _ = enabled
    open_(root)
    load = d._load
    calls = 0

    def replaced(root, repo, **options):
        nonlocal calls
        row = load(root, repo, **options)
        calls += 1
        return row if calls == 1 else {**row, "digest": "f" * 64}

    monkeypatch.setattr(d, "_load", replaced)
    with pytest.raises(ValueError, match="workspace_session_identity_conflict"):
        s.status(SID, root=root)


def test_status_refuses_wal_without_creating_sidecars(enabled):
    import sqlite3

    _, root, box = enabled
    open_(root)
    db = sqlite3.connect(box.path)
    try:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    finally:
        db.close()
    sidecars = [box.path.with_name(box.path.name + suffix) for suffix in ("-wal", "-shm")]
    assert not any(p.exists() for p in sidecars)
    with pytest.raises(ValueError, match="coordination_unavailable"):
        s.status(SID, root=root)
    assert not any(p.exists() for p in sidecars)

def test_checkout_session_without_relay(native):
    path,root,box=native
    background._atomic(root/"workspace-sessions-enabled.json",
                       {"schema":1,"repositories":[REPO]})
    assert open_(root)["scope"]=="checkout"
    assert s.status(SID,root=root)["state"]=="reserved"
    assert s.run(SID,[sys.executable,"-c","open('session.txt','w').write('ok')"],root=root)==0
    assert (path/"session.txt").read_text()=="ok"
    assert s.renew(SID,ttl=120,root=root)["state"]=="reserved"
    assert s.close(SID,root=root)["state"]=="closed"
    assert not path.exists() and not r.present(root,REF)
    assert not box.snapshot()

def test_interrupted_legacy_open_binds_route_before_writer(native):
    _,root,box=native
    background._atomic(root/"workspace-sessions-enabled.json",
                       {"schema":1,"repositories":[REPO]})
    with patch.object(d,"_new_binding",return_value={}), patch.object(d,"request",side_effect=OSError):
        with pytest.raises(OSError):
            open_(root)
    path=root/"workspace-sessions"/(SID+".json")
    before=s._read(path)
    assert "local_node" not in before
    assert open_(root)["scope"]=="checkout"
    assert s._read(path)["token"]==before["token"]
    assert s.status(SID,root=root)["scope"]=="checkout"
    background._atomic(path,before)
    with pytest.raises(ValueError,match="route_conflict"):
        open_(root)
    assert not box.snapshot()

@pytest.mark.parametrize("parked",[False,True])
def test_install_cuts_unpublished_or_parked_writer(enabled,parked,monkeypatch):
    from gway_agent_ops.upgrade_dispatch import cut_pending
    path,root,box=enabled
    assert open_(root)["state"]=="pending"
    if parked:
        decision(box,"reserved")
        assert open_(root)["state"]=="reserved"
        with pytest.raises(ValueError,match="admission not idle"):
            cut_pending(root,home=root)
        assert path.exists()
        assert s.close(SID,root=root)["state"]=="release_pending"
        assert not path.exists()
    cut_pending(root,home=root)
    assert not r.present(root,REF)
    assert not box.snapshot()
    assert not (root/"workspace-sessions"/(SID+".json")).exists()
    if not parked:
        monkeypatch.setattr(d,"_new_binding",lambda box:{"local_node":box.node})
        assert open_(root)["scope"]=="checkout"
        assert s.close(SID,root=root)["state"]=="closed"
