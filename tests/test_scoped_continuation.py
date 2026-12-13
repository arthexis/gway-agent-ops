from datetime import datetime,timedelta,timezone
import subprocess
import pytest
from gway_agent_ops import scoped_continuation as s, background as b
from gway_agent_ops import coordination as c, continuation, external_receipts as e
from gway_agent_ops import quota_resume as q, quota_probe as probe, quota_suspension as suspension
from gway_agent_ops import workspace_parking as parking, capacity, observation, initial_await
from gway_agent_ops import managed_app_server as m
from gway_agent_ops.app_server_journal import Journal
from gway_agent_ops.dispatch import admission, timestamp
from test_workspace_parking import managed,REF,AT
from test_quota_resume import ACCOUNT,EPOCH,queue,worker
from test_managed_app_server import THREAD,TURN
from test_external_receipts import WATCH,TOKEN,REPO
from test_background_continuation import events
from test_background_compute import TASK

@pytest.fixture
def scope_fixture(managed,monkeypatch):
    _,path,root,_=managed
    parking.mark_created(path,REPO)
    root.mkdir(mode=0o700)
    home=root/"codex"
    home.mkdir(parents=True,mode=0o700)
    (home / "config.toml").write_text('approval_policy = "never"\n')
    issue={"repository":REPO,"number":19,"title":"Implement","body":"Synthetic","comments":0,"labels":["agentops:implementation"]}
    box=c.Mailbox(root,{"epoch":EPOCH,"members":["gway-001","gway-004"],
                       "general_pickup_accepted":False,"quota_probe_coordination":False},node="gway-001")
    monkeypatch.setattr(c,"configured",lambda *a:box)
    monkeypatch.setattr(s.socket,"gethostname",lambda:"gway-001")
    monkeypatch.setattr(s,"datetime",type("Clock",(datetime,),{"now":classmethod(lambda cls,tz=None:datetime.fromisoformat(AT.replace("Z","+00:00"))+timedelta(minutes=1))}))
    monkeypatch.setattr(s,"timestamp",lambda value:value)
    monkeypatch.setattr(q,"enabled",lambda:False)
    monkeypatch.setattr(e,"enabled",lambda:False)
    monkeypatch.setattr(m,"enabled",lambda:False)
    monkeypatch.setattr(q,"context_id",lambda **kw:ACCOUNT)
    monkeypatch.setattr("gway_agent_ops.adaptive_budget.context_id",lambda **kw:ACCOUNT)
    monkeypatch.setattr(q,"resolve_codex_binary",lambda **kw:"/verified/codex")
    monkeypatch.setattr("gway_agent_ops.noninteractive.validate_effective",lambda *a:None)
    monkeypatch.setattr(m,"check_scoped_version",lambda *a:None)
    monkeypatch.setattr("gway_agent_ops.nonblocking._launch_prerequisites",lambda:"/verified/agent")
    monkeypatch.setattr(q,"systemd_user_environment",lambda:{})
    row={"schema":1,"node":"gway-001","issue":REF,"at":AT,"epoch":EPOCH,
         "workspace":str(path),"codex_home":str(home),"account":ACCOUNT,
         "policy":continuation.policy_digest(issue),"task_id":TASK,"watch_id":WATCH,
         "approval_sha256":"d"*64,"probe_nonce":"c"*64,
         "expires_at":"2026-10-13T02:00:00Z"}
    monkeypatch.setattr(s,"approved_file",lambda p:row)
    ctx={"environment":{},"codex_home":str(home),"authentication_available":True}
    return root,path,box,issue,ctx,row

def test_exact_scope_and_revocation(scope_fixture,monkeypatch):
    root,path,box,issue,ctx,row=scope_fixture
    assert s.candidate(root,REF,AT)==row
    assert s.candidate(root,REF,AT.replace("00.000000","01.000000")) is None
    assert s.candidate(root,"arthexis/example#20",AT) is None
    s.bind(root,REF,AT,row)
    with pytest.raises(ValueError,match="already_bound"):
        s.bind(root,REF,AT,row)
    row["probe_nonce"]="e"*64
    with pytest.raises(ValueError,match="changed"):
        s.bound(root,REF,AT)
    assert s.candidate(root,"arthexis/example#20",AT) is None
    monkeypatch.setattr(s,"approved_file",lambda p: (_ for _ in ()).throw(FileNotFoundError()))
    with pytest.raises(ValueError,match="revoked"):
        s.bound(root,REF,AT)


@pytest.mark.parametrize("revoked,resume_quota,preflight_error",[(False,False,False),(True,False,False),(False,True,False),(False,False,True)])
def test_scoped_wait_and_resume_with_global_gates_off(scope_fixture,monkeypatch,revoked,resume_quota,preflight_error):
    from gway_agent_ops import background_compute as compute
    from test_quota_probe import diagnostic,decide
    from unittest.mock import Mock
    root,path,box,issue,ctx,row=scope_fixture
    task=b._root()/TASK
    task.mkdir(mode=0o700)
    record={"operation":"compute","source":"fixture","target":str(root/"output"),
            "policy":dict(b.DEFAULTS),"sha256":row["approval_sha256"],"extract":True,
            "task_id":TASK,"state":"running","compute_repository":REPO,
            "compute_workspace":"a"*64,"created_at":1}
    record["digest"]=compute.request_digest(record)
    b._atomic(task/"record.json",record)
    box.submission(REF,AT)
    box.apply([{**box.snapshot()[0],"state":"reserved"}])
    monkeypatch.setenv("GWAY_AGENT_EXTERNAL_AWAIT_CONTEXT",TOKEN)
    spec={"kind":"background","repository":REPO,"task_id":TASK}
    with admission(REF,AT,state_dir=root):
        parking.bind(REF,AT,checkout=path,initial=parking.snapshot(path,REPO),root=root)
        s.bind(root,REF,AT,row)
        journal=Journal(REF,AT,root=root).create(workspace=path,codex_home=ctx["codex_home"],
                policy=row["policy"],account=ACCOUNT)
        initial_await.arm(journal,TOKEN)
        for bad_watch,bad_spec in (("f"*32,spec),(WATCH,{**spec,"task_id":"f"*32})):
            with pytest.raises(ValueError):
                e.register(bad_watch,bad_spec,root=root,token=TOKEN)
        e.register(WATCH,spec,root=root,token=TOKEN)
        journal.transition("launch_pending",thread_id=THREAD)
        journal.transition("acknowledged",thread_id=THREAD,turn_id=TURN)
        journal.transition("terminal_observed",thread_id=THREAD,turn_id=TURN,status="completed")
        initial_await.capture(journal,subprocess.CompletedProcess([],0,events("AGENT_OPS_AWAIT: "+WATCH),""),TOKEN)
        journal.transition("process_reaped")
        if revoked:
            monkeypatch.setattr(s,"approved_file",lambda p: (_ for _ in ()).throw(FileNotFoundError()))
        initial_await.recover(REF,AT,root)
    original=(root/"accepted.jsonl").read_bytes()
    assert capacity.unresolved(root)==[]
    if revoked:
        assert observation.observe(REF,AT,state_dir=root)["state"]=="external_waiting"
        assert s.historical_scope(root,REF,AT)==row
        assert s.demand(root) is None
        assert e.sweep(root)=={"observed":0,"terminal":0}
        with pytest.raises(ValueError,match="revoked"):
            queue(root)
        with pytest.raises(ValueError,match="still_pending"):
            q.reconcile(REF,AT,generation=0,root=root,retire=True)
        compute.receipt(task,record,"cancelled","cancelled")
        assert q.reconcile(REF,AT,generation=0,root=root,retire=True)["state"]=="interrupted"
        assert box.submission(REF,AT,create=False)[0]=="terminal"
        assert (root/"accepted.jsonl").read_bytes()==original
        return
    assert s.demand(root) is None
    assert e.sweep(root)=={"observed":1,"terminal":0}
    reader=Mock(side_effect=lambda **kw:diagnostic())
    monkeypatch.setattr(probe,"_current",lambda:(ctx,ACCOUNT))
    monkeypatch.setattr(probe,"context_id",lambda **kw:ACCOUNT)
    assert probe.tick(root,reader=reader)["state"]=="disabled"
    compute.receipt(task,record,"succeeded",exit_code=0,output_sha256="f"*64,files=1,bytes=1)
    assert e.sweep(root)=={"observed":1,"terminal":1}
    assert e.sweep(root)=={"observed":0,"terminal":0}
    assert s.demand(root)==row
    monkeypatch.setattr(probe,"_current",lambda:({**ctx,"codex_home":str(root/"wrong-home")},ACCOUNT))
    assert probe.tick(root,reader=reader)["state"]=="idle"
    monkeypatch.setattr(probe,"_current",lambda:(ctx,ACCOUNT))
    assert probe.tick(root,reader=reader)["state"]=="pending"
    reader.assert_not_called()
    account,identity=c.quota_keys(ACCOUNT,row["probe_nonce"])
    pending=next(r for r in box.snapshot() if r.get("kind")=="quota_probe")
    assert (pending["repo"],pending["identity"])==(account,identity)
    decide(box,"reserved")
    assert probe.tick(root,reader=reader)["outcome"]=="eligible"
    decide(box,"released")
    assert probe.tick(root,reader=reader)["state"]=="released"
    reader.assert_called_once()
    assert queue(root)["state"]=="queued"
    from pathlib import Path
    original_iterdir=Path.iterdir
    def no_proc(directory):
        if directory==Path("/proc"):
            pytest.fail("global process enumeration")
        return original_iterdir(directory)
    monkeypatch.setattr(Path,"iterdir",no_proc)
    if preflight_error:
        from test_quota_resume import supervisor
        blocker=b._root()/("e"*32)
        blocker.mkdir(mode=0o700)
        b._atomic(blocker/"record.json",{"state":"queued","target":str(path/"out")})
        runner=Mock()
        with pytest.raises(ValueError,match="workspace_background_active"):
            q.execute(REF,AT,generation=1,root=root,resolver=lambda ref:issue,
                      runtime=lambda:ctx,runner=runner,supervise=supervisor)
        runner.assert_not_called()
        assert not q._segment(root,REF,AT,1).path.exists()
        assert q.record_for(REF,AT,root)["phase"]=="preflight"
        assert box.submission(REF,AT,create=False)[0]=="reserved"
        assert observation.observe(REF,AT,state_dir=root)["state"]=="quota_resume_preflight"
        assert q.record_for(REF,AT,root)["diagnostic"]["stage"]=="workspace_fence"
        monkeypatch.setattr(s,"approved_file",lambda p: (_ for _ in ()).throw(FileNotFoundError()))
        monkeypatch.setattr("gway_agent_ops.direct_recovery._systemd_inactive",Mock())
        assert REF in q.sweep(root)["reconciled"]
        assert q.record_for(REF,AT,root)["phase"]=="retryable"
        assert box.submission(REF,AT,create=False)[0]=="reserved"
        assert capacity.unresolved(root)==[]
        view=observation.observe(REF,AT,state_dir=root)
        assert (view["state"],view["capacity_state"],view["reservation_state"])==("quota_resume_preflight_failed","released","retained")
        assert q.tick(root)["state"]=="disabled"
        with pytest.raises(ValueError,match="revoked"):
            queue(root)
        with pytest.raises(ValueError,match="workspace_background_active"):
            q.reconcile(REF,AT,generation=1,root=root,retire=True)
        assert box.submission(REF,AT,create=False)[0]=="reserved"
        b._atomic(blocker/"record.json",{"state":"cancelled","target":str(path/"out")})
        assert q.reconcile(REF,AT,generation=1,root=root,retire=True)["state"]=="interrupted"
        assert e._load(root,WATCH)["state"]=="succeeded"
        compute.verify_receipt(b._read(task/"record.json"),TASK)
    elif resume_quota:
        assert worker((root,path,box,issue,ctx),status="failed")["state"]=="quota_suspended"
        with pytest.raises(ValueError,match="single_resume"):
            queue(root)
        monkeypatch.setattr(compute,"COMPUTE_POLICY",root/"fixture-policy")
        monkeypatch.setattr(compute,"APPROVALS",root/"fixture-approvals")
        monkeypatch.setattr(s,"approved_file",lambda p: (_ for _ in ()).throw(FileNotFoundError()))
        assert q.reconcile(REF,AT,generation=1,root=root,retire=True)["state"]=="interrupted"
    else:
        assert worker((root,path,box,issue,ctx))["state"]=="finished"
    assert (root/"accepted.jsonl").read_bytes()==original
    assert box.submission(REF,AT,create=False)[0]=="terminal"
    assert not q.enabled() and not e.enabled() and not m.enabled()


def test_scoped_protocol_version_is_exact(monkeypatch):
    from unittest.mock import Mock
    run=Mock(return_value=subprocess.CompletedProcess([],0,"codex-cli 0.177.3\n",""))
    monkeypatch.setattr(m.subprocess,"run",run)
    m.check_scoped_version("/verified/codex",{})
    run.return_value=subprocess.CompletedProcess([],0,"codex-cli 0.177.4\n","")
    m.check_scoped_version("/verified/codex",{})
    for version in ("0.174.0","0.177.2","0.177.5","0.178.0","0.177.4-dev"):
        run.return_value=subprocess.CompletedProcess([],0,"codex-cli "+version+"\n","")
        with pytest.raises(m.Unconfirmed,match="version_unreviewed"):
            m.check_scoped_version("/verified/codex",{})
    run.return_value=subprocess.CompletedProcess([],1,"codex-cli 0.177.4\n","")
    with pytest.raises(m.Unconfirmed,match="version_unreviewed"):
        m.check_scoped_version("/verified/codex",{})


def test_scoped_runner_denies_native_questions_and_revocation(tmp_path):
    from test_managed_app_server import FakeWire
    wire=FakeWire(tmp_path)
    with pytest.raises(m.Unconfirmed,match="local_approval_or_unsupported_rpc"):
        m.run_turn(wire,cwd=tmp_path,prompt="synthetic",allow_questions=False)
    assert not any(msg.get("id")==7 for msg in wire.sent)
    wire=FakeWire(tmp_path,question=False,auto_finish=False)
    with pytest.raises(m.Unconfirmed,match="scoped_continuation_authorization_changed"):
        m.run_turn(wire,cwd=tmp_path,prompt="synthetic",allow_questions=False,scope_guard=lambda:False)


def test_scoped_wrong_epoch_account_and_expiry(scope_fixture,monkeypatch):
    root,path,box,issue,ctx,row=scope_fixture
    for key,value in (("account","f"*64),("epoch","f"*32),("policy","f"*64)):
        args={"workspace":path,"codex_home":ctx["codex_home"],"account":ACCOUNT,
              "policy":row["policy"],"epoch":EPOCH}
        args[key]=value
        with pytest.raises(ValueError,match="identity_changed"):
            s.check(row,**args)
    row["expires_at"]="2026-10-13T01:00:30Z"
    with pytest.raises(ValueError,match="expired"):
        s.candidate(root,REF,AT)


def test_scope_submission_marker_survives_revocation(scope_fixture,monkeypatch):
    from gway_agent_ops import nonblocking as n
    from unittest.mock import Mock
    root,path,box,issue,ctx,row=scope_fixture
    monkeypatch.setattr(n,"resolve",lambda ref:issue)
    monkeypatch.setattr(n,"_launch_prerequisites",lambda:"/verified/agent")
    runner=Mock(return_value=Mock(returncode=0))
    box.config["explicit_mcp_local_admission"]=True
    result=n.submit(REF,AT,state_dir=root,runner=runner,source="remote-api",trigger="mcp-submit")
    assert result["state"]=="awaiting_grant"
    from gway_agent_ops.reporting import _key
    marker=root/"requests"/(_key(REF,AT)+".json")
    evidence=b._read(marker)
    assert evidence["scoped_continuation_digest"]==s.digest(row)
    assert evidence.get("coordination_mode")!="node-local"
    original=box.snapshot()[0]
    monkeypatch.setattr(s,"approved_file",lambda p: (_ for _ in ()).throw(FileNotFoundError()))
    with pytest.raises(ValueError,match="revoked"):
        s.candidate(root,REF,AT)
    box.apply([{**original,"state":"reserved"}])
    n.tick_explicit(state_dir=root,runner=runner)
    runner.assert_not_called()
    assert box.snapshot()==[{**original,"state":"terminal"}]


def test_initial_quota_exhaustion_retirement(scope_fixture,monkeypatch):
    from gway_agent_ops import background_compute as compute
    root,path,box,issue,ctx,row=scope_fixture
    monkeypatch.setattr(compute,"COMPUTE_POLICY",root/"fixture-policy")
    monkeypatch.setattr(compute,"APPROVALS",root/"fixture-approvals")
    box.submission(REF,AT)
    box.apply([{**box.snapshot()[0],"state":"reserved"}])
    with admission(REF,AT,state_dir=root):
        parking.bind(REF,AT,checkout=path,initial=parking.snapshot(path,REPO),root=root)
        s.bind(root,REF,AT,row)
        journal=Journal(REF,AT,root=root).create(workspace=path,codex_home=ctx["codex_home"],
                policy=row["policy"],account=ACCOUNT)
        journal.transition("launch_pending",thread_id=THREAD)
        journal.transition("acknowledged",thread_id=THREAD,turn_id=TURN)
        journal.transition("terminal_observed",thread_id=THREAD,turn_id=TURN,status="failed",error_code="usageLimitExceeded")
        journal.transition("process_reaped")
        suspension.persist(journal)
    assert observation.observe(REF,AT,state_dir=root)["state"]=="quota_suspended"
    with pytest.raises(ValueError,match="single_resume"):
        queue(root)
    compute.COMPUTE_POLICY.touch()
    with pytest.raises(ValueError,match="authority_present"):
        q.reconcile(REF,AT,generation=0,root=root,retire=True)
    compute.COMPUTE_POLICY.unlink()
    monkeypatch.setattr(s,"approved_file",lambda p: (_ for _ in ()).throw(FileNotFoundError()))
    assert q.reconcile(REF,AT,generation=0,root=root,retire=True)["state"]=="interrupted"
    assert box.submission(REF,AT,create=False)[0]=="terminal"
    assert not path.exists()
    terminal=next(r for r in box.snapshot() if r["state"]=="terminal")
    box.apply([{**terminal,"state":"released"}])
    assert q.reconcile(REF,AT,generation=0,root=root)["coordination_release_confirmed"]


@pytest.mark.parametrize("field",["source","target"])
def test_scoped_submission_rejects_overlapping_background_before_claim(scope_fixture,monkeypatch,field):
    from gway_agent_ops import nonblocking as n
    from gway_agent_ops.reporting import _key
    from unittest.mock import Mock
    root,path,box,issue,ctx,row=scope_fixture
    monkeypatch.setattr(n,"resolve",lambda ref:issue)
    task=b._root()/("e"*32)
    task.mkdir(mode=0o700)
    b._atomic(task/"record.json",{"state":"queued",field:str(path/"out")})
    runner=Mock()
    with pytest.raises(ValueError,match="^workspace_background_active$"):
        n.submit(REF,AT,state_dir=root,runner=runner,source="remote-api",trigger="mcp-submit")
    runner.assert_not_called()
    assert not (root/"requests"/(_key(REF,AT)+".json")).exists()
    assert not s.pin_path(root,REF,AT).exists()
    assert box.snapshot()==[]
    assert capacity.unresolved(root)==[]
    assert observation.observe(REF,AT,state_dir=root)["state"]=="unknown"
