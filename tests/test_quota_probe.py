from datetime import datetime,timedelta,timezone
from unittest.mock import Mock
import pytest
from gway_agent_ops import quota_probe as p, coordination as c
from gway_agent_ops.contracts import budget_window

ACCOUNT="a"*64
EPOCH="b"*32

@pytest.fixture
def setup(tmp_path,monkeypatch):
    root=tmp_path/"state"
    box=c.Mailbox(root,{"epoch":EPOCH,"members":["gway-001","gway-004"],
        "general_pickup_accepted":False,"quota_probe_coordination":True},node="gway-001")
    monkeypatch.setattr(c,"configured",lambda *a:box)
    monkeypatch.setattr(p,"_current",lambda:({"codex_home":"fixture"},ACCOUNT))
    monkeypatch.setattr(p,"context_id",lambda **kw:ACCOUNT)
    monkeypatch.setattr(p,"_demand",lambda root:{ACCOUNT})
    return root,box

def diagnostic():
    now=datetime.now(timezone.utc)
    return {"stage":"ok","reason":None,"authority":{"plan":"plus","applicable_windows":["five_hour","weekly"],"account_match":True,"bucket":"codex",
        "ordinary_usage_allowed":True,"spend_control_reached":False,"rate_limit_reached":False},
        "budgets":{k:dict(plan="plus", applicable=True, **budget_window(remaining_percent=50,resets_at=(now+timedelta(hours=1)).isoformat(),
        observed_at=now.isoformat(),source="codex_app_server_rate_limits")) for k in ("five_hour","weekly")}}

def test_local_read_without_mailbox_and_cooldown(setup,monkeypatch):
    root,box=setup
    monkeypatch.setattr(box,"tx",lambda:pytest.fail("unexpected mailbox transaction"))
    reader=Mock(side_effect=lambda **kw:diagnostic())
    view=p.tick(root,reader=reader)
    assert view["state"]=="released" and view["outcome"]=="eligible"
    assert ACCOUNT not in str(view)
    assert p.tick(root,reader=reader)["state"]=="cooldown"
    assert not box.path.exists()
    reader.assert_called_once()


def test_revocation_before_read(setup,monkeypatch):
    root,box=setup
    reader=Mock()
    def change():
        box.config["quota_probe_coordination"]=False
        return ({"codex_home":"fixture"},ACCOUNT)
    monkeypatch.setattr(p,"_current",change)
    assert p.tick(root,reader=reader)["state"]=="disabled"
    reader.assert_not_called()


def test_revocation_during_read(setup):
    root,box=setup
    def read(**kw):
        box.config["quota_probe_coordination"]=False
        return diagnostic()
    assert p.tick(root,reader=read)["outcome"]=="unknown"


def test_single_local_reader(setup):
    root,box=setup
    def read(**kw):
        with pytest.raises(BlockingIOError):
            p.tick(root)
        return diagnostic()
    assert p.tick(root,reader=read)["outcome"]=="eligible"


def test_unreaped_and_interrupted_probe_never_replay(setup):
    root,box=setup
    reader=Mock(return_value={"stage":"cleanup","reason":"unreaped_child"})
    assert p.tick(root,reader=reader)["state"]=="probe_unconfirmed"
    assert p.tick(root,reader=reader)["state"]=="probe_unconfirmed"
    reader.assert_called_once()
    assert box.snapshot()==[]

def test_account_change_after_read_never_eligible(setup,monkeypatch):
    root,box=setup
    def reader(**kw):
        monkeypatch.setattr(p,"_current",lambda:({}, "c"*64))
        return diagnostic()
    assert p.tick(root,reader=reader)["outcome"]=="unknown"

def test_authority_and_fresh_windows():
    d=diagnostic()
    assert p.classify(d,now=datetime.now(timezone.utc))=="eligible"
    d["authority"]["ordinary_usage_allowed"]=None
    assert p.classify(d,now=datetime.now(timezone.utc))=="unknown"
    d["authority"]["ordinary_usage_allowed"]=False
    assert p.classify(d,now=datetime.now(timezone.utc))=="denied"
    d=diagnostic()
    d["budgets"].pop("weekly")
    assert p.classify(d,now=datetime.now(timezone.utc))=="unknown"
    assert p.classify(diagnostic(),now=datetime.now(timezone.utc)+timedelta(minutes=1))=="unknown"

def test_disabled_and_epoch_fence(setup):
    root,box=setup
    box.config["quota_probe_coordination"]=False
    assert p.tick(root)["state"]=="disabled"
    box.config["quota_probe_coordination"]=True
    def change(**kw):
        box.config["epoch"]="c"*32
        return diagnostic()
    assert p.tick(root,reader=change)["outcome"]=="unknown"
