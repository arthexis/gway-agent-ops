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

@pytest.mark.parametrize("phase",["completed","released"])
def test_old_scoped_observation_cannot_be_repeated(setup,monkeypatch,phase):
    from gway_agent_ops import scoped_continuation as scoped
    root,box=setup
    root.mkdir(mode=0o700)
    nonce="7"*64
    scope={"account":ACCOUNT,"epoch":EPOCH,"node":box.node,"probe_nonce":nonce,
           "codex_home":str(p.Path("fixture").resolve())}
    box.config["quota_probe_coordination"]=False
    monkeypatch.setattr(scoped,"demand",lambda root:scope)
    p._save(root,{"schema":1,"phase":phase,"nonce":nonce,"account":ACCOUNT,"epoch":EPOCH,
                  "scope_digest":scoped.digest(scope),"outcome":"eligible",
                  "observed_at":(p._now()-timedelta(days=1)).isoformat(),
                  "claim":{"node":box.node,"token":"e"*32,"kind":"quota_probe",
                           "identity":c.quota_keys(ACCOUNT,nonce)[1]}})
    reader=Mock()
    assert p.tick(root,reader=reader)["state"]=="scoped_probe_consumed"
    reader.assert_not_called()
    # Even after switching to an unrelated account and back, no retry.
    box.config["quota_probe_coordination"]=True
    with monkeypatch.context() as mp:
        mp.setattr(p,"_current",lambda:({"codex_home":"fixture"},"8"*64))
        mp.setattr(p,"context_id",lambda **kw:"8"*64)
        mp.setattr(p,"_demand",lambda root:{"8"*64})
        assert p.tick(root,reader=lambda **kw:diagnostic())["outcome"]=="eligible"
    box.config["quota_probe_coordination"]=False
    assert p.tick(root,reader=reader)["state"]=="scoped_probe_consumed"
    reader.assert_not_called()

@pytest.mark.parametrize("phase",["requested","started","completed"])
def test_install_retires_only_inactive_probe_exchange(setup,phase):
    from gway_agent_ops.upgrade_dispatch import cut_pending
    root,box=setup
    nonce="3"*64
    account,identity=c.quota_keys(ACCOUNT,nonce)
    token="5"*32
    state={"requested":"pending","started":"reserved","completed":"terminal"}[phase]
    with box.tx() as db:
        db.execute("INSERT INTO quota_intents VALUES (?,?,?,?,?,?)",
                   (identity,account,token,box.node,state,"eligible" if phase=="completed" else None))
    row={"schema":1,"account":ACCOUNT,"epoch":EPOCH,"nonce":nonce,"phase":phase}
    if phase!="requested":
        row["claim"]={"kind":"quota_probe","node":box.node,"token":token,"identity":identity}
    if phase=="completed":
        row.update(outcome="eligible",observed_at=p.timestamp(),scope_digest="6"*64)
    p._save(root,row)
    with box.tx() as db:
        db.execute("INSERT INTO quota_intents VALUES (?,?,?,?,?,?)",
                   ("9"*64,account,"8"*32,box.node,"terminal","unknown"))
    cut_pending(root,home=root)
    with box.tx() as db:
        assert db.execute("SELECT count(*) FROM quota_intents").fetchone()[0]==int(phase=="started")
    reader=Mock(return_value=diagnostic())
    result=p.tick(root,reader=reader)
    assert result["state"]=={"requested":"released","started":"probe_unconfirmed","completed":"cooldown"}[phase]
    assert reader.call_count==int(phase=="requested")
    if phase=="completed":
        assert (root/"quota-observations"/("scope-"+nonce)).is_file()

@pytest.mark.parametrize("state",["terminal","released"])
def test_install_after_confirmed_probe_cancelled_before_read(setup,state):
    from gway_agent_ops.upgrade_dispatch import cut_pending
    root,box=setup
    nonce="6"*64
    account,identity=c.quota_keys(ACCOUNT,nonce)
    with box.tx() as db:
        db.execute("INSERT INTO quota_intents VALUES (?,?,?,?,?,?)",
                   (identity,account,"8"*32,box.node,state,"unknown"))
    p._save(root,{"schema":1,"account":ACCOUNT,"epoch":EPOCH,"nonce":nonce,"phase":"requested"})
    cut_pending(root,home=root)
    assert p._load(root) is None
    with box.tx() as db:
        assert not db.execute("SELECT 1 FROM quota_intents").fetchone()
    reader=Mock(return_value=diagnostic())
    assert p.tick(root,reader=reader)["outcome"]=="eligible"
    reader.assert_called_once()
