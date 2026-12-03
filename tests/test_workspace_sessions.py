import json
import sys
from unittest.mock import patch
import pytest

from gway_agent_ops import workspace_sessions as s, distributed_leases as d
from gway_agent_ops import background, repository_leases as r, mcp_stdio
from test_distributed_leases import fixture, managed, decision, REPO, REF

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
