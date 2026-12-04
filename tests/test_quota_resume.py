from datetime import datetime,timedelta,timezone
from pathlib import Path
import subprocess
from unittest.mock import Mock,patch

import pytest

from gway_agent_ops import quota_resume as q, quota_probe as probe, quota_suspension
from gway_agent_ops import background, coordination, continuation, observation, capacity
from gway_agent_ops import workspace_parking as parking, managed_app_server as m
from gway_agent_ops.app_server_journal import Journal
from gway_agent_ops.dispatch import admission, Busy, timestamp
from gway_agent_ops.reporting import _key
from test_workspace_parking import managed, REF, AT
from test_managed_app_server import THREAD, TURN, OTHER, FakeWire
from test_background_continuation import events

ACCOUNT="a"*64
EPOCH="b"*32


@pytest.fixture
def ready(managed,monkeypatch):
    _,path,root,_=managed
    parking.mark_created(path,"arthexis/example")
    box=coordination.Mailbox(root,{"epoch":EPOCH,"members":["gway-001","gway-004"],
        "general_pickup_accepted":False,"quota_probe_coordination":True},node="gway-001")
    monkeypatch.setattr(coordination,"configured",lambda *a:box)
    box.submission(REF,AT)
    box.apply([{**box.snapshot()[0],"state":"reserved"}])
    home=root/"codex"
    home.mkdir(mode=0o700)
    issue={"repository":"arthexis/example","number":19,"title":"Implement", "body":"Work",
           "comments":0,"labels":["agentops:implementation"]}
    ctx={"environment":{},"codex_home":str(home),"authentication_available":True}
    monkeypatch.setattr(q,"enabled",lambda:True)
    monkeypatch.setattr(q,"context_id",lambda **kw:ACCOUNT)
    monkeypatch.setattr(q,"resolve_codex_binary",lambda **kw:"/verified/codex")
    monkeypatch.setattr(m,"verify_version",lambda *a:None)
    monkeypatch.setattr("gway_agent_ops.nonblocking._launch_prerequisites",lambda:"/verified/agent")
    monkeypatch.setattr(q,"systemd_user_environment",lambda:{})
    with admission(REF,AT,state_dir=root):
        parking.bind(REF,AT,checkout=path,initial=parking.snapshot(path,"arthexis/example"),root=root)
        j=Journal(REF,AT,root=root).create(workspace=path,codex_home=home,
                         policy=continuation.policy_digest(issue),account=ACCOUNT)
        j.transition("launch_pending",thread_id=THREAD)
        j.transition("acknowledged",thread_id=THREAD,turn_id=TURN)
        j.transition("terminal_observed",thread_id=THREAD,turn_id=TURN,status="failed",
                     error_code="usageLimitExceeded")
        j.transition("process_reaped")
        quota_suspension.persist(j)
    nonce="c"*64
    box.quota_submission(ACCOUNT,nonce)
    box.apply([{**box.snapshot()[0],"state":"reserved"}])
    _,claim=box.quota_submission(ACCOUNT,nonce)
    box.quota_terminal(ACCOUNT,nonce,claim,"eligible")
    box.apply([{**box.snapshot()[0],"state":"released"}])
    probe._save(root,{"schema":1,"account":ACCOUNT,"nonce":nonce,"epoch":EPOCH,
                      "phase":"released","outcome":"eligible","observed_at":timestamp(),"claim":claim})
    return root,path,box,issue,ctx


def queue(root):
    def launch(argv,**kw):
        assert not capacity.locked(capacity.repo_lock(root,REF))
        assert not capacity.locked(root/"requests/submission.lock")
        assert argv[-4:]==["quota-resume-worker",REF,"--at",AT]
        return subprocess.CompletedProcess(argv,0,"","")
    return q.schedule(REF,AT,root=root,runner=launch)


def worker(ready,*,status="completed",turn=OTHER):
    root,path,box,issue,ctx=ready
    def run(executable,**kw):
        assert kw["prior"]==THREAD and kw["guard"]()
        assert capacity.locked(capacity.repo_lock(root,REF))
        assert observation.observe(REF,AT,state_dir=root)["state"]=="quota_resume_uncertain"
        on=kw["on_identity"]
        on("launch_pending",thread_id=THREAD)
        on("acknowledged",thread_id=THREAD,turn_id=turn)
        on("terminal_observed",thread_id=THREAD,turn_id=turn,status=status,
           error_code="usageLimitExceeded" if status=="failed" else None)
        on("process_reaped")
        return subprocess.CompletedProcess([],0 if status=="completed" else 1,events(""),"")
    return q.execute(REF,AT,root=root,resolver=lambda ref:issue,runtime=lambda:ctx,runner=run)


def test_queue_same_acceptance_and_settle(ready):
    root,path,box,issue,ctx=ready
    original=Journal(REF,AT,root=root).read()
    accepted=(root/"accepted.jsonl").read_bytes()
    assert queue(root)["state"]=="queued"
    assert capacity.unresolved(root)==[(REF,AT,"quota_resume_queued")]
    assert q.schedule(REF,AT,root=root,runner=lambda *a,**kw:pytest.fail("duplicate launch"))["state"]=="already_requested"
    with pytest.raises(Busy):
        with admission("arthexis/example#20",timestamp(),state_dir=root):
            pytest.fail("repo reused")
    result=worker(ready)
    assert result["state"]=="finished" and result["coordination_release_recorded"]
    assert (root/"accepted.jsonl").read_bytes()==accepted
    assert Journal(REF,AT,root=root).read()==original
    segment=Journal(REF,AT,root=root/"quota-resume-segments"/_key(REF,AT)).confirm(0)
    assert segment["thread_id"]==THREAD and segment["turn_id"]==OTHER
    assert observation.observe(REF,AT,state_dir=root)["state"]=="finished"
    assert box.submission(REF,AT,create=False)[0]=="terminal"
    with pytest.raises(ValueError,match="not_queued"):
        worker(ready)


def test_second_quota_exhaustion_remains_fenced(ready):
    root,_,box,_,_=ready
    queue(root)
    assert worker(ready,status="failed")["state"]=="quota_resume_exhausted"
    assert capacity.unresolved(root)==[(REF,AT,"quota_resume_uncertain")]
    assert box.submission(REF,AT,create=False)[0]=="reserved"
    assert not (root/"outbox"/(_key(REF,AT)+".json")).exists()
    with pytest.raises(ValueError,match="not_queued"):
        worker(ready,status="failed")


def test_old_turn_identity_rejected(ready):
    root,_,box,_,_=ready
    queue(root)
    with pytest.raises(m.Unconfirmed,match="turn_reused"):
        worker(ready,turn=TURN)
    assert box.submission(REF,AT,create=False)[0]=="reserved"


def test_stale_probe_blocks_and_changed_issue_blocks_worker(ready):
    root,_,box,issue,_=ready
    row=probe._load(root)
    probe._save(root,{**row,"observed_at":(datetime.now(timezone.utc)-timedelta(minutes=3)).isoformat()})
    with pytest.raises(ValueError,match="probe_stale"):
        queue(root)
    probe._save(root,row)
    queue(root)
    issue["body"]="changed"
    with pytest.raises(m.Unconfirmed,match="authorization_changed"):
        worker(ready)
    assert box.submission(REF,AT,create=False)[0]=="reserved"


def test_before_turn_failure_sends_no_turn_start(tmp_path):
    wire=FakeWire(tmp_path,question=False)
    def deny(wire,thread):
        raise m.Unconfirmed("quota_resume_authority_unavailable")
    with pytest.raises(m.Unconfirmed):
        m.run_turn(wire,cwd=tmp_path,prompt="continue",prior=THREAD,before_turn=deny)
    assert not any(msg.get("method")=="turn/start" for msg in wire.sent)


def test_exact_latest_turn_and_authoritative_windows(monkeypatch):
    from gway_agent_ops import quota_authority
    now=datetime.now(timezone.utc)
    prior={"thread_id":THREAD,"turn_id":TURN}
    page={"data":[{"id":TURN,"status":"failed","items":[],"itemsView":"notLoaded",
                   "error":{"message":"quota","codexErrorInfo":"usageLimitExceeded"}}]}
    bucket={"limitId":"codex","primary":{"usedPercent":50,"windowDurationMins":300,
             "resetsAt":int(now.timestamp())+600},"secondary":{"usedPercent":10,
             "windowDurationMins":10080,"resetsAt":int(now.timestamp())+600}}
    reply={"rateLimits":bucket,"ordinaryUsageAllowed":True}
    monkeypatch.setattr(quota_authority,"account_matches",lambda *a:True)
    with patch.object(q,"_rpc",side_effect=[page,reply]):
        q.verify_before_turn(None,THREAD,prior=prior,context={},guard=lambda:True)
    with patch.object(q,"_rpc",side_effect=[page,{**reply,"ordinaryUsageAllowed":False}]):
        with pytest.raises(m.Unconfirmed,match="authority"):
            q.verify_before_turn(None,THREAD,prior=prior,context={},guard=lambda:True)
    page["data"][0]["id"]=OTHER
    with patch.object(q,"_rpc",return_value=page):
        with pytest.raises(m.Unconfirmed,match="latest_turn"):
            q.verify_before_turn(None,THREAD,prior=prior,context={},guard=lambda:True)


def test_runtime_home_change_with_same_account_blocks_worker(ready):
    root,_,box,issue,ctx=ready
    queue(root)
    new=root/"other-home"
    new.mkdir(mode=0o700)
    contexts=iter([ctx,{**ctx,"codex_home":str(new)}])
    with pytest.raises(m.Unconfirmed,match="authorization_changed"):
        q.execute(REF,AT,root=root,resolver=lambda ref:issue,runtime=lambda:next(contexts),
                  runner=lambda *a,**kw:pytest.fail("wrong runtime"))
    assert box.submission(REF,AT,create=False)[0]=="reserved"


def test_scheduler_rotates_past_blocked_candidates(tmp_path,monkeypatch):
    from gway_agent_ops.reporting import _key
    rows=[{"issue":f"arthexis/example#{i}","at":AT} for i in range(1,7)]
    rows.sort(key=lambda row:_key(row["issue"],row["at"]))
    tried=[]
    def schedule(ref,at,*,root):
        tried.append(ref)
        if ref!=rows[-1]["issue"]:
            raise ValueError("blocked")
        return {"state":"queued"}
    monkeypatch.setattr(q,"enabled",lambda:True)
    monkeypatch.setattr(quota_suspension,"active",lambda root:rows)
    monkeypatch.setattr(q,"schedule",schedule)
    assert q.tick(tmp_path)["state"]=="idle"
    assert len(tried)==4
    assert q.tick(tmp_path)["state"]=="queued"
    assert tried==[row["issue"] for row in rows]
