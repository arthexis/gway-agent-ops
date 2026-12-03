"""Test durable staged distributed adapter, no actual node or config."""
from unittest.mock import patch
import pytest

from gway_agent_ops import background, coordination, distributed_leases as d
from gway_agent_ops import workspace_parking as p, repository_leases as r
from gway_agent_ops.dispatch import _private_directory, admission, Busy, timestamp
from gway_agent_ops.workspace_access import writer
from test_workspace_parking import managed

REPO="arthexis/example"
REF=REPO+"#19"
TOKEN="a"*64
EPOCH="b"*32


@pytest.fixture
def fixture(managed,monkeypatch):
    _,path,root,_=managed
    _private_directory(root)
    p.mark_created(path,REPO)
    background._atomic(root/"repository-leases-enabled.json",
                       {"schema":1,"mode":"watchtower","admission_migrated":True})
    box=coordination.Mailbox(root,{"epoch":EPOCH,"members":["gway-001","gway-004"],
        "general_pickup_accepted":False,"external_repository_leases":True},node="gway-001")
    monkeypatch.setattr(coordination,"configured",lambda *args:box)
    return path,root,box


def request(root,token=TOKEN):
    return d.request(root,REPO,owner="remote",ttl=10,token=token)


def decision(box,state):
    row=next(r for r in box.snapshot() if r.get("kind")=="external_repository")
    box.apply([{**row,"state":state}])


def test_pending_grant_binding_and_retirement_ack(fixture):
    path,root,box=fixture
    assert request(root)["state"]=="pending"
    assert r.present(root,REF)
    assert not r.path_for(root,REF).exists()
    assert TOKEN not in d.path_for(root,REPO).read_text()
    with pytest.raises(Busy):
        with admission(REF,timestamp(),state_dir=root):
            pytest.fail("pending lease bypass")
    with pytest.raises(ValueError):
        with writer(REPO,actor="remote",root=root,token=TOKEN,checkout=path):
            pytest.fail("pending writer")
    with pytest.raises(ValueError,match="identity_mismatch"):
        request(root,"c"*64)
    decision(box,"reserved")
    assert request(root)["state"]=="reserved"
    assert request(root)["state"]=="reserved"
    assert r.path_for(root,REF).exists()
    with writer(REPO,actor="remote",root=root,token=TOKEN,checkout=path):
        with pytest.raises(ValueError):
            d.retire(root,REPO,token=TOKEN)
    assert d.renew(root,REPO,token=TOKEN,ttl=20)["state"]=="reserved"
    assert d.retire(root,REPO,token=TOKEN)["state"]=="release_pending"
    assert not path.exists() and r.present(root,REF)
    assert not r.path_for(root,REF).exists()
    assert d.retire(root,REPO)["state"]=="release_pending"
    decision(box,"released")
    assert d.retire(root,REPO)["state"]=="released"
    assert not r.present(root,REF)
    assert len(r.manage("archives",root=root))==1


def test_cancel_pending_waits_for_lost_grant(fixture):
    path,root,box=fixture
    request(root)
    assert d.retire(root,REPO,token=TOKEN)["state"]=="cancelling"
    assert r.present(root,REF)
    decision(box,"reserved")
    assert d.retire(root,REPO)["state"]=="release_pending"
    assert not r.path_for(root,REF).exists() and path.exists()
    decision(box,"released")
    assert d.retire(root,REPO)["state"]=="released"
    assert not r.present(root,REF)


def test_crash_during_lease_publication_recovers_same_identity(fixture,monkeypatch):
    path,root,box=fixture
    request(root)
    decision(box,"reserved")
    save=d._save
    def fail(root,repo,row):
        if row["phase"]=="active":
            raise OSError("synthetic failure")
        save(root,repo,row)
    with monkeypatch.context() as mp:
        mp.setattr(d,"_save",fail)
        with pytest.raises(OSError):
            request(root)
    assert r.path_for(root,REF).exists()
    assert d._load(root,REPO)["phase"]=="issuing"
    with pytest.raises(ValueError):
        with writer(REPO,actor="remote",root=root,token=TOKEN,checkout=path):
            pytest.fail("uncommitted publication")
    assert request(root)["state"]=="reserved"


def test_expiry_preserves_checkout_before_release(fixture):
    path,root,box=fixture
    with patch("gway_reserve.core.time.monotonic_ns",return_value=0):
        request(root)
        decision(box,"reserved")
        request(root)
    with patch("gway_reserve.core.time.monotonic_ns",return_value=11*10**9):
        assert d.retire(root,REPO)["state"]=="release_pending"
    assert not path.exists() and r.present(root,REF)
    decision(box,"released")
    assert d.retire(root,REPO)["state"]=="released"


def test_expired_pending_and_epoch_mismatch(fixture,monkeypatch):
    path,root,box=fixture
    with patch("gway_reserve.core.time.monotonic_ns",return_value=0):
        request(root)
    with patch("gway_reserve.core.time.monotonic_ns",return_value=11*10**9):
        with pytest.raises(ValueError,match="expired"):
            request(root)
        assert d.retire(root,REPO)["state"]=="cancelling"
    box.config["epoch"]="c"*32
    with pytest.raises(ValueError,match="epoch"):
        d.retire(root,REPO)
    assert path.exists() and r.present(root,REF)
