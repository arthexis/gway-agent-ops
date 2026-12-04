import json
import subprocess
from unittest.mock import Mock
import pytest
from gway_agent_ops import external_receipts as e, quota_resume as q, quota_probe as probe
from gway_agent_ops import quota_suspension as suspension, background, coordination, capacity, observation, continuation
from gway_agent_ops.dispatch import admission, Busy, timestamp
from gway_agent_ops.app_server_journal import Journal
from gway_agent_ops import workspace_parking as parking, managed_app_server as m
from test_workspace_parking import managed, REF, AT
from test_quota_resume import ACCOUNT,EPOCH,queue,worker,fresh_probe,supervisor
from test_managed_app_server import THREAD,TURN,OTHER

WATCH="1"*32
TOKEN="2"*32
REPO="arthexis/example"
SPEC={"kind":"github_actions","repository":REPO,"run_id":123,"attempt":1,"head_sha":"a"*40}


@pytest.fixture
def activation(monkeypatch):
    monkeypatch.setattr(e,"enabled",lambda:True)
    monkeypatch.setenv("GWAY_AGENT_EXTERNAL_AWAIT_CONTEXT",TOKEN)


def github(status="completed",conclusion="success",**updates):
    row={"id":123,"run_attempt":1,"head_sha":"a"*40,"repository":{"full_name":REPO},
         "status":status,"conclusion":conclusion,**updates}
    return subprocess.CompletedProcess([],0,json.dumps(row),"")


def test_exact_attempt_terminal_and_immutable_replay(tmp_path,activation):
    root=tmp_path/"state"
    assert e.register(WATCH,SPEC,root=root,token=TOKEN)["state"]=="pending"
    runner=Mock(return_value=github(status="in_progress",conclusion=None))
    assert e.observe(WATCH,root=root,runner=runner) is None
    assert runner.call_args.args[0][4]=="repos/arthexis/example/actions/runs/123/attempts/1"
    for mismatch in ({"run_attempt":2},{"head_sha":"b"*40},{"id":124},{"repository":{"full_name":"other/repo"}}):
        runner.return_value=github(**mismatch)
        with pytest.raises(ValueError,match="identity_changed"):
            e.observe(WATCH,root=root,runner=runner)
    runner.return_value=github(conclusion="failure")
    receipt=e.observe(WATCH,root=root,runner=runner)
    assert receipt["state"]=="failed"
    assert TOKEN not in str(receipt)
    assert e.observe(WATCH,root=root,runner=Mock(side_effect=AssertionError("no repeat read")))==receipt
    with pytest.raises(ValueError,match="conflict"):
        e.register(WATCH,{**SPEC,"attempt":2},root=root,token=TOKEN)
    with pytest.raises(ValueError,match="binding_changed"):
        e.verify_intent(WATCH,TOKEN,"other/repo",root=root)


def test_background_digest_and_sanitized_terminal(tmp_path,activation,monkeypatch):
    monkeypatch.setattr(background,"STATE",tmp_path/"background")
    task=background._root()/("3"*32)
    task.mkdir(mode=0o700)
    row={"task_id":task.name,"digest":"b"*64,"operation":"download","state":"running",
         "source":"private-source","target":"/secret/target"}
    background._atomic(task/"record.json",row)
    root=tmp_path/"state"
    e.register(WATCH,{"kind":"background","repository":REPO,"task_id":task.name},root=root,token=TOKEN)
    assert e.observe(WATCH,root=root) is None
    background._atomic(task/"record.json",{**row,"digest":"c"*64,"state":"succeeded"})
    with pytest.raises(ValueError,match="identity_changed"):
        e.observe(WATCH,root=root)
    background._atomic(task/"record.json",{**row,"state":"succeeded"})
    assert e.observe(WATCH,root=root)["state"]=="succeeded"
    assert "private-source" not in str(e.receipt(WATCH,e._load(root,WATCH)["spec_digest"],root=root))


@pytest.fixture
def waiting(managed,activation,monkeypatch):
    _,path,root,_=managed
    parking.mark_created(path,REPO)
    box=coordination.Mailbox(root,{"epoch":EPOCH,"members":["gway-001","gway-004"],
        "general_pickup_accepted":False,"quota_probe_coordination":True},node="gway-001")
    monkeypatch.setattr(coordination,"configured",lambda *a:box)
    box.submission(REF,AT)
    box.apply([{**box.snapshot()[0],"state":"reserved"}])
    home=root/"codex"
    home.mkdir(mode=0o700)
    issue={"repository":REPO,"number":19,"title":"Implement","body":"Work","comments":0,"labels":["agentops:implementation"]}
    ctx={"environment":{},"codex_home":str(home),"authentication_available":True}
    monkeypatch.setattr(q,"enabled",lambda:True)
    monkeypatch.setattr(q,"context_id",lambda **kw:ACCOUNT)
    monkeypatch.setattr(q,"resolve_codex_binary",lambda **kw:"/verified/codex")
    monkeypatch.setattr(m,"verify_version",lambda *a:None)
    monkeypatch.setattr("gway_agent_ops.nonblocking._launch_prerequisites",lambda:"/verified/agent")
    monkeypatch.setattr(q,"systemd_user_environment",lambda:{})
    with admission(REF,AT,state_dir=root):
        parking.bind(REF,AT,checkout=path,initial=parking.snapshot(path,REPO),root=root)
        e.register(WATCH,SPEC,root=root,token=TOKEN)
        journal=Journal(REF,AT,root=root).create(workspace=path,codex_home=home,
                         policy=continuation.policy_digest(issue),account=ACCOUNT)
        journal.transition("launch_pending",thread_id=THREAD)
        journal.transition("acknowledged",thread_id=THREAD,turn_id=TURN)
        journal.transition("terminal_observed",thread_id=THREAD,turn_id=TURN,status="completed")
        journal.transition("process_reaped")
        suspension.persist_external(journal,WATCH,TOKEN)
    return root,path,box,issue,ctx


def test_wait_no_inference_claim_retained_and_same_thread_wake(waiting):
    root,path,box,_,_=waiting
    accepted=(root/"accepted.jsonl").read_bytes()
    assert observation.observe(REF,AT,state_dir=root)["state"]=="external_waiting"
    assert capacity.unresolved(root)==[]
    assert box.submission(REF,AT,create=False)[0]=="reserved"
    assert probe._demand(root)==set()
    with pytest.raises(Busy):
        with admission("arthexis/example#20",timestamp(),state_dir=root):
            pytest.fail("wait lost reservation")
    fresh_probe(root,box,"c"*64)
    with pytest.raises(ValueError,match="receipt_pending"):
        queue(root)
    assert e.sweep(root,runner=Mock(return_value=github()))=={"observed":1,"terminal":1}
    assert probe._demand(root)=={ACCOUNT}
    with pytest.raises(ValueError,match="probe_stale"):
        queue(root)
    fresh_probe(root,box,"e"*64)
    queue(root)
    assert worker(waiting,status="failed")["state"]=="quota_suspended"
    assert suspension.record_for(REF,AT,root)["turn_id"]==OTHER
    assert suspension.record_for(REF,AT,root)["reason"]=="included_usage_exhausted"
    assert capacity.unresolved(root)==[]
    fresh_probe(root,box,"f"*64)
    queue(root)
    assert worker(waiting,turn="12345678-1234-1234-1234-123456789abf")["state"]=="finished"
    assert (root/"accepted.jsonl").read_bytes()==accepted


WATCH2="4"*32

def _second_wait(ready,*,crash=False,monkeypatch=None):
    root,path,box,issue,ctx=ready
    def run(exe,**kw):
        token=kw["environment"]["GWAY_AGENT_EXTERNAL_AWAIT_CONTEXT"]
        with monkeypatch.context() as mp:
            mp.setenv("GWAY_AGENT_EXTERNAL_AWAIT_CONTEXT",token)
            e.register(WATCH2,{**SPEC,"run_id":124},root=root,token=token)
        on=kw["on_identity"]
        on("launch_pending",thread_id=THREAD)
        on("acknowledged",thread_id=THREAD,turn_id=OTHER)
        on("terminal_observed",thread_id=THREAD,turn_id=OTHER,status="completed")
        from test_background_continuation import events
        process=subprocess.CompletedProcess([],0,events("AGENT_OPS_AWAIT: "+WATCH2),"")
        kw["before_reaped"](process)
        on("process_reaped")
        if crash:
            raise OSError("lost worker result")
        return process
    return q.execute(REF,AT,generation=1,root=root,resolver=lambda ref:issue,runtime=lambda:ctx,
                     supervise=supervisor,runner=run)


@pytest.mark.parametrize("crash",[False,True])
def test_successive_external_waits(waiting,monkeypatch,crash):
    root,path,box,_,_=waiting
    e.sweep(root,runner=Mock(return_value=github()))
    fresh_probe(root,box,"c"*64)
    queue(root)
    if crash:
        with pytest.raises(OSError):
            _second_wait(waiting,crash=True,monkeypatch=monkeypatch)
        assert q.reconcile(REF,AT,generation=1,root=root)["state"]=="external_waiting"
    else:
        assert _second_wait(waiting,monkeypatch=monkeypatch)["state"]=="external_waiting"
    assert capacity.unresolved(root)==[]
    assert box.submission(REF,AT,create=False)[0]=="reserved"
    assert suspension.record_for(REF,AT,root)["watch_id"]==WATCH2
    assert probe._demand(root)==set()
    with pytest.raises(ValueError,match="receipt_pending"):
        queue(root)
    e.sweep(root,runner=Mock(return_value=github(id=124)))
    fresh_probe(root,box,"d"*64)
    queue(root)
    assert worker(waiting,turn="12345678-1234-1234-1234-123456789abf")["state"]=="finished"


def test_retire_original_wait_only_after_external_terminal(waiting):
    root,path,box,_,_=waiting
    with pytest.raises(ValueError,match="still_pending"):
        q.reconcile(REF,AT,generation=0,root=root,retire=True,runner=Mock(return_value=github(status="in_progress",conclusion=None)))
    assert path.exists()
    assert q.reconcile(REF,AT,generation=0,root=root,retire=True,runner=Mock(return_value=github()))["state"]=="interrupted"
    assert not path.exists() and q.pending_release_repo(root,REF)
    box.apply([{**next(r for r in box.snapshot() if r["state"]=="terminal"),"state":"released"}])
    assert q.reconcile(REF,AT,generation=0,root=root)["coordination_release_confirmed"]
    assert not q.pending_release_repo(root,REF)
