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

def decide(box,state):
    row=next(r for r in box.snapshot() if r.get("kind")=="quota_probe")
    row.pop("issue_identity",None)
    row.pop("withdraw",None)
    box.apply([{**row,"state":state}])

def test_grant_before_read_and_release_ack(setup):
    root,box=setup
    reader=Mock(side_effect=lambda **kw:diagnostic())
    assert p.tick(root,reader=reader)["state"]=="pending"
    reader.assert_not_called()
    decide(box,"busy")
    assert p.tick(root,reader=reader)["state"]=="contended"
    reader.assert_not_called()
    decide(box,"reserved")
    view=p.tick(root,reader=reader)
    assert view["state"]=="release_pending" and view["outcome"]=="eligible"
    assert ACCOUNT not in str(view)
    assert box.snapshot()[0]["outcome"]=="eligible"
    assert p.tick(root,reader=reader)["state"]=="release_pending"
    reader.assert_called_once()
    decide(box,"released")
    assert p.tick(root,reader=reader)["state"]=="released"
    assert p.tick(root,reader=reader)["state"]=="cooldown"
    reader.assert_called_once()

def test_unreaped_and_interrupted_probe_never_replay(setup):
    root,box=setup
    p.tick(root)
    decide(box,"reserved")
    reader=Mock(return_value={"stage":"cleanup","reason":"unreaped_child"})
    assert p.tick(root,reader=reader)["state"]=="probe_unconfirmed"
    assert p.tick(root,reader=reader)["state"]=="probe_unconfirmed"
    reader.assert_called_once()
    assert box.snapshot()==[]

def test_account_change_after_read_never_eligible(setup,monkeypatch):
    root,box=setup
    p.tick(root)
    decide(box,"reserved")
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
    p.tick(root)
    box.config["epoch"]="c"*32
    with pytest.raises(ValueError,match="epoch"):
        p.tick(root)

def test_revoked_before_read_with_late_decision(setup,monkeypatch):
    root,box=setup
    reader=Mock()
    assert p.tick(root,reader=reader)["state"]=="pending"
    pending,=box.snapshot()
    monkeypatch.setattr(p,"_demand",lambda root:set())
    assert p.tick(root,reader=reader)["state"]=="release_pending"
    box.apply([{**pending,"state":"reserved"}])
    assert box.snapshot()==[{**pending,"state":"terminal","outcome":"unknown","withdraw":True}]
    decide(box,"released")
    assert p.tick(root,reader=reader)["state"]=="idle"
    monkeypatch.setattr(p,"_demand",lambda root:{ACCOUNT})
    assert p.tick(root,reader=reader)["state"]=="pending"
    assert box.snapshot()[0]["identity"]!=pending["identity"]
    reader.assert_not_called()

def test_confirmed_revocation_uses_standard_terminal_receipt(setup,monkeypatch):
    root,box=setup
    reader=Mock()
    assert p.tick(root,reader=reader)["state"]=="pending"
    pending,=box.snapshot()
    decide(box,"reserved")
    monkeypatch.setattr(p,"_demand",lambda root:set())
    assert p.tick(root,reader=reader)["state"]=="release_pending"
    terminal={**pending,"state":"terminal","outcome":"unknown"}
    assert box.snapshot()==[terminal]
    assert p.tick(root,reader=reader)["state"]=="release_pending"
    assert box.snapshot()==[terminal]
    with pytest.raises(ValueError):
        box.apply([{**terminal,"state":"released","token":"invalid"}])
    decide(box,"released")
    assert p.tick(root,reader=reader)["state"]=="idle"
    reader.assert_not_called()
