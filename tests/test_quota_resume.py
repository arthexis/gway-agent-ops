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
def ready(managed,monkeypatch,request):
    _,path,root,_=managed
    parking.mark_created(path,"arthexis/example")
    box=coordination.Mailbox(root,{"epoch":EPOCH,"members":["gway-001","gway-004"],
        "general_pickup_accepted":False,"quota_probe_coordination":True},node="gway-001")
    monkeypatch.setattr(coordination,"configured",lambda *a:box)
    if getattr(request, "param", None) != "local":
        box.submission(REF,AT)
        box.apply([{**box.snapshot()[0],"state":"reserved"}])
    root.mkdir(mode=0o700, exist_ok=True)
    home=root/"codex"
    home.mkdir(mode=0o700)
    (home / "config.toml").write_text('approval_policy = "never"\n')
    issue={"repository":"arthexis/example","number":19,"title":"Implement", "body":"Work",
           "comments":0,"labels":["agentops:implementation"]}
    ctx={"environment":{},"codex_home":str(home),"authentication_available":True}
    monkeypatch.setattr(q,"enabled",lambda:True)
    monkeypatch.setattr(q,"context_id",lambda **kw:ACCOUNT)
    monkeypatch.setattr(q,"resolve_codex_binary",lambda **kw:"/verified/codex")
    monkeypatch.setattr("gway_agent_ops.noninteractive.validate_effective",lambda *a:None)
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
    fresh_probe(root,box,"c"*64)
    return root,path,box,issue,ctx


def queue(root):
    def launch(argv,**kw):
        assert not capacity.locked(capacity.repo_lock(root,REF))
        assert not capacity.locked(root/"requests/submission.lock")
        assert argv[-6:-2]==["quota-resume-worker",REF,"--at",AT]
        assert argv[-2:]==["--generation",str(q.record_for(REF,AT,root)["generation"])]
        return subprocess.CompletedProcess(argv,0,"","")
    return q.schedule(REF,AT,root=root,runner=launch)


def supervisor(ref,at,*,expected_unit):
    return {"unit":expected_unit,"invocation_id":"d"*32,"cgroup":"/user.slice/"+expected_unit}


def worker(ready,*,status="completed",turn=OTHER,generation=None):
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
    generation=generation or q.record_for(REF,AT,root)["generation"]
    return q.execute(REF,AT,generation=generation,root=root,resolver=lambda ref:issue,runtime=lambda:ctx,runner=run,supervise=supervisor)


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
    segment=Journal(REF,AT,root=root/"quota-resume-segments"/_key(REF,AT)/"1").confirm(0)
    assert segment["thread_id"]==THREAD and segment["turn_id"]==OTHER
    assert observation.observe(REF,AT,state_dir=root)["state"]=="finished"
    assert box.submission(REF,AT,create=False)[0]=="terminal"
    with pytest.raises(ValueError,match="not_queued"):
        worker(ready)


def test_second_quota_exhaustion_releases_slot_and_retains_claim(ready):
    root,_,box,_,_=ready
    queue(root)
    assert worker(ready,status="failed")["state"]=="quota_suspended"
    assert capacity.unresolved(root)==[]
    assert quota_suspension.record_for(REF,AT,root)["turn_id"]==OTHER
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


@pytest.mark.parametrize("plan", ["plus", "pro"])
def test_exact_latest_turn_and_authoritative_windows(monkeypatch, plan):
    from gway_agent_ops import quota_authority
    now=datetime.now(timezone.utc)
    prior={"thread_id":THREAD,"turn_id":TURN}
    page={"data":[{"id":TURN,"status":"failed","items":[],"itemsView":"notLoaded",
                   "error":{"message":"quota","codexErrorInfo":"usageLimitExceeded"}}]}
    bucket={"planType":"plus","limitId":"codex","primary":{"usedPercent":50,"windowDurationMins":300,
             "resetsAt":int(now.timestamp())+600},"secondary":{"usedPercent":10,
             "windowDurationMins":10080,"resetsAt":int(now.timestamp())+600}}
    if plan == "pro":
        bucket.update(planType="pro", primary=bucket["secondary"], secondary=None)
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
        q.execute(REF,AT,generation=1,root=root,resolver=lambda ref:issue,runtime=lambda:next(contexts),supervise=supervisor,
                  runner=lambda *a,**kw:pytest.fail("wrong runtime"))
    assert box.submission(REF,AT,create=False)[0]=="reserved"


def test_scheduler_rotates_past_blocked_candidates(tmp_path,monkeypatch):
    from gway_agent_ops.reporting import _key
    rows=[{"issue":f"arthexis/example#{i}","at":AT} for i in range(1,7)]
    rows.sort(key=lambda row:_key(row["issue"],row["at"]))
    tried=[]
    def schedule(ref,at,*,root,automatic=False):
        assert automatic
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


def fresh_probe(root,box,nonce):
    probe._save(root,{"schema":2,"node":box.node,"account":ACCOUNT,"nonce":nonce,"epoch":EPOCH,
                      "phase":"released","outcome":"eligible","observed_at":timestamp()})


THIRD="12345678-1234-1234-1234-123456789abf"


def test_successive_turns_and_generation_fencing(ready):
    root,_,box,_,_=ready
    original=(root/"accepted.jsonl").read_bytes()
    queue(root)
    worker(ready,status="failed")
    with pytest.raises(ValueError,match="probe_stale"):
        queue(root)
    fresh_probe(root,box,"e"*64)
    assert queue(root)["state"]=="queued"
    assert q.record_for(REF,AT,root)["generation"]==2
    with pytest.raises(ValueError,match="not_queued"):
        worker(ready,generation=1)
    assert worker(ready,turn=THIRD)["state"]=="finished"
    assert q._segment(root,REF,AT,1).confirm(1)["turn_id"]==OTHER
    assert q._segment(root,REF,AT,2).confirm(0)["turn_id"]==THIRD
    assert (root/"accepted.jsonl").read_bytes()==original
    assert (root/"quota-resume-attempts"/_key(REF,AT)/"1.json").exists()


def test_settlement_recovers_after_report_and_fences_until_ack(ready,monkeypatch):
    root,_,box,_,_=ready
    queue(root)
    with monkeypatch.context() as mp:
        mp.setattr(box,"terminal",Mock(side_effect=OSError("lost receipt")))
        with pytest.raises(OSError):
            worker(ready)
    assert observation.observe(REF,AT,state_dir=root)["state"]=="finished"
    assert q.pending_release_repo(root,REF)
    assert capacity.unresolved(root)==[]
    with pytest.raises(Busy):
        with admission("arthexis/example#20",timestamp(),state_dir=root):
            pytest.fail("unacknowledged release bypass")
    assert q.reconcile(REF,AT,generation=1,root=root)["coordination_release_recorded"]
    assert q.pending_release_repo(root,REF)
    row=next(r for r in box.snapshot() if r["state"]=="terminal")
    box.apply([{**row,"state":"released"}])
    assert q.reconcile(REF,AT,generation=1,root=root)["coordination_release_confirmed"]
    assert not q.pending_release_repo(root,REF)


def test_reaped_quota_crash_recovers_without_new_turn(ready,monkeypatch):
    root,_,box,_,_=ready
    queue(root)
    with monkeypatch.context() as mp:
        mp.setattr(q,"_suspend",Mock(side_effect=OSError("receipt interrupted")))
        with pytest.raises(OSError):
            worker(ready,status="failed")
    assert capacity.unresolved(root)==[(REF,AT,"quota_resume_uncertain")]
    assert q.reconcile(REF,AT,generation=1,root=root)["state"]=="quota_suspended"
    assert capacity.unresolved(root)==[]
    assert box.submission(REF,AT,create=False)[0]=="reserved"


def test_reaped_terminal_crash_recovers_missing_findings(ready,monkeypatch):
    root,_,box,_,_=ready
    queue(root)
    with monkeypatch.context() as mp:
        mp.setattr(q,"_terminal_receipt",Mock(side_effect=OSError("receipt interrupted")))
        with pytest.raises(OSError):
            worker(ready)
    assert q.reconcile(REF,AT,generation=1,root=root)["state"]=="finished"
    assert observation.observe(REF,AT,state_dir=root)["findings_state"]=="missing_or_invalid"


def test_queued_revocation_rejects_late_worker(ready):
    from test_stale_recovery import ABSENT
    root,_,box,_,_=ready
    queue(root)
    runner=lambda argv,**kw:subprocess.CompletedProcess(argv,0,ABSENT,"")
    assert q.reconcile(REF,AT,generation=1,root=root,runner=runner,
                       now=datetime.now(timezone.utc)+timedelta(minutes=6))["state"]=="retryable"
    assert capacity.unresolved(root)==[]
    with pytest.raises(ValueError,match="not_queued"):
        worker(ready)
    fresh_probe(root,box,"e"*64)
    queue(root)
    with pytest.raises(ValueError,match="not_queued"):
        worker(ready,generation=1)
    assert worker(ready,generation=2)["state"]=="finished"


def test_exact_inactive_prelaunch_recovery_and_ambiguous_turn(ready,monkeypatch):
    root,_,box,issue,ctx=ready
    queue(root)
    with pytest.raises(OSError):
        q.execute(REF,AT,generation=1,root=root,resolver=lambda ref:issue,runtime=lambda:ctx,
                  supervise=supervisor,runner=Mock(side_effect=OSError("before launch")))
    segment=q._segment(root,REF,AT,1)
    assert segment.read()["phase"]=="prepared"
    inactive=Mock()
    monkeypatch.setattr("gway_agent_ops.direct_recovery._systemd_inactive",inactive)
    assert q.reconcile(REF,AT,generation=1,root=root)["state"]=="retryable"
    inactive.assert_called_once()
    assert observation.observe(REF,AT,state_dir=root)["state"]=="quota_resume_preflight_failed"
    assert capacity.unresolved(root)==[]
    assert q.pending_release_repo(root,REF)
    assert q.tick(root)["state"]=="idle"
    launch=Mock()
    with pytest.raises(ValueError,match="retry_not_automatic"):
        q.schedule(REF,AT,root=root,runner=launch,automatic=True)
    launch.assert_not_called()
    # Existing explicit scheduling API remains separately callable for ordinary quota work.
    fresh_probe(root,box,"e"*64)
    queue(root)
    def ambiguous(exe,**kw):
        kw["on_identity"]("launch_pending",thread_id=THREAD)
        raise m.Unconfirmed("lost ack")
    with pytest.raises(m.Unconfirmed):
        q.execute(REF,AT,generation=2,root=root,resolver=lambda ref:issue,runtime=lambda:ctx,
                  supervise=supervisor,runner=ambiguous)
    assert q.reconcile(REF,AT,generation=2,root=root)["state"]=="turn_unconfirmed"
    assert capacity.unresolved(root)==[(REF,AT,"quota_resume_uncertain")]
    assert box.submission(REF,AT,create=False)[0]=="reserved"


def test_explicit_ambiguous_retirement_requires_exact_supervisor_and_preserves(ready,monkeypatch):
    root,path,box,issue,ctx=ready
    queue(root)
    def ambiguous(exe,**kw):
        kw["on_identity"]("launch_pending",thread_id=THREAD)
        raise m.Unconfirmed("lost launch ack")
    with pytest.raises(m.Unconfirmed):
        q.execute(REF,AT,generation=1,root=root,resolver=lambda ref:issue,runtime=lambda:ctx,
                  supervise=supervisor,runner=ambiguous)
    assert q.reconcile(REF,AT,generation=1,root=root)["state"]=="turn_unconfirmed"
    inactive=Mock(side_effect=ValueError("still active"))
    monkeypatch.setattr("gway_agent_ops.direct_recovery._systemd_inactive",inactive)
    with pytest.raises(ValueError,match="still active"):
        q.reconcile(REF,AT,generation=1,root=root,retire=True)
    assert path.exists() and box.submission(REF,AT,create=False)[0]=="reserved"
    inactive.side_effect=None
    with monkeypatch.context() as mp:
        mp.setattr(q,"enqueue",Mock(side_effect=OSError("crash after archive")))
        with pytest.raises(OSError):
            q.reconcile(REF,AT,generation=1,root=root,retire=True)
    assert not path.exists()
    assert q.record_for(REF,AT,root)["phase"]=="retired"
    assert q.reconcile(REF,AT,generation=1,root=root)["state"]=="interrupted"
    assert q.pending_release_repo(root,REF)
    archive=path.parent/(".parked-"+_key(REF,AT))
    assert (archive/"new").read_text()=="untracked\\n".replace("\\n","\n")
    box.apply([{**next(r for r in box.snapshot() if r["state"]=="terminal"),"state":"released"}])
    assert q.reconcile(REF,AT,generation=1,root=root)["coordination_release_confirmed"]
    assert not q.pending_release_repo(root,REF)


def test_exact_segment_interrupt_never_targets_prior_turn(ready):
    root,_,box,issue,ctx=ready
    queue(root)
    def run(exe,**kw):
        on=kw["on_identity"]
        on("launch_pending",thread_id=THREAD)
        on("acknowledged",thread_id=THREAD,turn_id=OTHER)
        assert q.interrupt_segment(REF,AT,generation=1,root=root)["state"]=="interrupt_requested"
        assert kw["claim_interrupt"](THREAD,OTHER)
        kw["acknowledge_interrupt"](THREAD,OTHER)
        on("terminal_observed",thread_id=THREAD,turn_id=OTHER,status="interrupted")
        on("process_reaped")
        return subprocess.CompletedProcess([],1,"","")
    assert q.execute(REF,AT,generation=1,root=root,resolver=lambda ref:issue,runtime=lambda:ctx,
                     supervise=supervisor,runner=run)["state"]=="codex_failed"
    assert Journal(REF,AT,root=root).read().get("interrupt") is None
    with pytest.raises(ValueError,match="generation_changed"):
        q.interrupt_segment(REF,AT,generation=1,root=root)


@pytest.mark.parametrize("historical",[False,True])
def test_preflight_diagnostic_and_automatic_reconciliation(ready,monkeypatch,historical):
    root,path,box,issue,ctx=ready
    original=(root/"accepted.jsonl").read_bytes()
    prior=Journal(REF,AT,root=root).read()
    queue(root)
    def fail_scan(path):
        raise ValueError("private diagnostic detail")
    monkeypatch.setattr(parking,"no_background_writers",fail_scan)
    runner=Mock()
    with pytest.raises(ValueError,match="private diagnostic"):
        q.execute(REF,AT,generation=1,root=root,resolver=lambda ref:issue,runtime=lambda:ctx,
                  supervise=supervisor,runner=runner)
    runner.assert_not_called()
    row=q.record_for(REF,AT,root)
    assert row["phase"]=="preflight"
    assert row["diagnostic"]["stage"]=="workspace_fence"
    assert row["diagnostic"]["reason"]=="resume_evidence_unavailable"
    assert "private diagnostic" not in q._path(root,REF,AT).read_text()
    assert not q._segment(root,REF,AT,1).path.exists()
    if historical:
        # Compatibility with the actual old record, before phase separation.
        row.pop("diagnostic")
        q._save(root,{**row,"phase":"running"})
    assert capacity.unresolved(root)
    assert box.submission(REF,AT,create=False)[0]=="reserved"
    inactive=Mock(side_effect=ValueError("identity uncertain"))
    monkeypatch.setattr("gway_agent_ops.direct_recovery._systemd_inactive",inactive)
    assert q.sweep(root)["unresolved"]
    assert capacity.unresolved(root)
    inactive.side_effect=None
    assert REF in q.sweep(root)["reconciled"]
    assert not capacity.unresolved(root)
    view=observation.observe_summary(REF,AT,state_dir=root)
    assert view["state"]=="quota_resume_preflight_failed"
    assert view["capacity_state"]=="released"
    assert view["reservation_state"]=="retained"
    assert view["execution_state"]=="preflight_failed"
    assert not view["execution_terminal"]
    assert q.pending_release_repo(root,REF)
    assert box.submission(REF,AT,create=False)[0]=="reserved"
    from gway_agent_ops.admission_status import status
    admission=status(state_dir=root)
    assert admission["active_count"]==0 and admission["available"]
    assert admission["reservations"]==[]
    retained=admission["retained_resume_reservations"]
    assert len(retained)==1 and retained[0]["issue"]==REF
    assert retained[0]["reservation_state"]=="retained"
    assert retained[0]["capacity_state"]=="released"
    assert q.tick(root)["state"]=="idle"
    assert (root/"accepted.jsonl").read_bytes()==original
    assert Journal(REF,AT,root=root).read()==prior


def test_resolved_interactive_resume_policy_rejected_before_journal(ready,monkeypatch):
    root,path,box,issue,ctx=ready
    original=(root/"accepted.jsonl").read_bytes()
    queue(root)
    probe=Mock(side_effect=ValueError("managed_noninteractive_policy_required"))
    monkeypatch.setattr("gway_agent_ops.noninteractive.validate_effective",probe)
    runner=Mock()
    with pytest.raises(ValueError,match="managed_noninteractive_policy_required"):
        q.execute(REF,AT,generation=1,root=root,resolver=lambda ref:issue,runtime=lambda:ctx,
                  supervise=supervisor,runner=runner)
    probe.assert_called_once_with("/verified/codex",path,ctx["environment"])
    runner.assert_not_called()
    assert not q._segment(root,REF,AT,1).path.exists()
    row=q.record_for(REF,AT,root)
    assert row["phase"]=="preflight"
    assert row["diagnostic"]["reason"]=="managed_noninteractive_policy_required"
    assert (root/"accepted.jsonl").read_bytes()==original
    assert box.submission(REF,AT,create=False)[0]=="reserved"
    monkeypatch.setattr("gway_agent_ops.direct_recovery._systemd_inactive",Mock())
    assert REF in q.sweep(root)["reconciled"]
    assert capacity.unresolved(root)==[]
    assert box.submission(REF,AT,create=False)[0]=="reserved"

@pytest.mark.parametrize("ready", ["local"], indirect=True)
def test_local_resume_uses_original_acceptance_without_issue_grant(ready):
    root, _, box, _, _ = ready
    assert box.submission(REF, AT, create=False)[0] == "absent"
    assert queue(root)["state"] == "queued"
    with patch.object(box, "terminal", side_effect=AssertionError("central release")):
        result = worker(ready)
    assert result["state"] == "finished" and result["local_settlement"]
    assert q.record_for(REF, AT, root)["phase"] == "released"
    assert box.submission(REF, AT, create=False)[0] == "absent"
    with pytest.raises(ValueError, match="not_queued"):
        worker(ready)


@pytest.mark.parametrize("ready", ["local"], indirect=True)
def test_local_resume_rejects_changed_destination(ready):
    root, _, box, _, _ = ready
    with patch.object(box, "node", "gway-004"), pytest.raises(ValueError):
        queue(root)
    assert q.record_for(REF, AT, root) is None

def test_resume_rejects_other_node_and_legacy_eligibility(ready):
    root,_,box,_,_=ready
    row=probe._load(root)
    probe._save(root,{**row,"node":"gway-004"})
    with pytest.raises(ValueError,match="probe_unavailable"):
        queue(root)
    legacy={**row,"schema":1,"claim":{"node":box.node,"token":"e"*32,"kind":"quota_probe",
                   "identity":coordination.quota_keys(ACCOUNT,row["nonce"])[1]}}
    legacy.pop("node")
    probe._save(root,legacy)
    with pytest.raises(ValueError,match="probe_unavailable"):
        queue(root)


@pytest.mark.parametrize("ready", ["local"], indirect=True)
@pytest.mark.parametrize("race,quota_reads,starts,phases", [
    ("closed", 0, 0, ["prepared"]),
    ("started", 1, 0, ["prepared"]),
    ("changed", 1, 0, ["prepared"]),
    ("account", 1, 0, ["prepared"]),
    ("denied", 1, 0, ["prepared"]),
    ("disconnect", 1, 1, ["prepared", "launch_pending"]),
    ("interrupt", 1, 1, ["prepared", "launch_pending", "acknowledged",
                         "acknowledged", "acknowledged", "acknowledged",
                         "terminal_observed", "process_reaped"]),
    ("duplicate", 1, 1, ["prepared", "launch_pending", "acknowledged",
                         "terminal_observed", "process_reaped"]),
])
def test_local_resume_cli_event_boundary(ready, monkeypatch, capsys, race, quota_reads, starts, phases):
    import json
    from functools import partial
    from gway_agent_ops import cli, quota_authority

    root, path, _, issue, ctx = ready
    assert queue(root)["state"] == "queued"
    monkeypatch.setattr(cli, "load_runtime_environment", lambda: None)
    monkeypatch.setattr(quota_authority, "account_matches", lambda *args: True)
    prior = {"id": TURN, "status": "failed", "items": [], "itemsView": "notLoaded",
             "error": {"message": "PRIVATE", "codexErrorInfo": "usageLimitExceeded"}}
    segment = q._segment(root, REF, AT, 1)
    writes = []
    atomic = background._atomic

    def tracked(file, row):
        if file == segment.path:
            writes.append(row["phase"])
        return atomic(file, row)

    monkeypatch.setattr(background, "_atomic", tracked)

    class Server(FakeWire):
        def send(self, msg):
            method = msg.get("method")
            if method == "turn/interrupt":
                self.sent.append(msg)
                assert msg["params"] == {"threadId": THREAD, "turnId": OTHER}
                self.inbox.extend([{"id": msg["id"], "result": {}},
                    {"method": "turn/completed", "params": {"threadId": THREAD,
                        "turn": {"id": OTHER, "status": "interrupted"}}}])
                return
            if method not in ("thread/turns/list", "account/rateLimits/read", "turn/start"):
                return super().send(msg)
            self.sent.append(msg)
            if method == "thread/turns/list":
                if race == "closed":
                    self.inbox.append({"method": "thread/closed", "params": {"threadId": THREAD}})
                result = {"data": [prior]}
            elif method == "account/rateLimits/read":
                if race == "started":
                    self.inbox.append({"method": "turn/started",
                        "params": {"threadId": THREAD, "turn": {"id": OTHER}}})
                if race == "account":
                    self.inbox.append({"method": "account/updated", "params": {"planType": "plus"}})
                if race == "changed":
                    self.inbox.append({"method": "turn/completed", "params": {
                        "threadId": THREAD, "turn": dict(prior, status="interrupted")}})
                if race == "duplicate":
                    self.inbox.extend([{"method": "turn/completed",
                        "params": {"threadId": THREAD, "turn": prior}}] * 8)
                    self.inbox.append({"method": "thread/closed", "params": {"threadId": OTHER}})
                result = {"ordinaryUsageAllowed": race != "denied", "rateLimits": {
                    "limitId": "codex", "planType": "prolite", "secondary": None,
                    "primary": {"windowDurationMins": 10080, "usedPercent": 9,
                                "resetsAt": int(datetime.now(timezone.utc).timestamp()) + 600}}}
            else:
                assert msg["params"]["threadId"] == THREAD
                if race == "interrupt":
                    self.inbox.append({"id": msg["id"], "result": {
                        "turn": {"id": OTHER, "status": "inProgress"}}})
                    return
                if race == "disconnect":
                    raise m.Unconfirmed("app_server_disconnected")
                self.inbox.extend([{"id": msg["id"], "result": {
                    "turn": {"id": OTHER, "status": "inProgress"}}},
                    {"method": "item/completed", "params": {"threadId": THREAD, "turnId": OTHER,
                        "item": {"type": "agentMessage", "phase": "final_answer", "text": "Ready"}}},
                    {"method": "turn/completed", "params": {"threadId": THREAD,
                        "turn": {"id": OTHER, "status": "completed"}}}])
                return
            self.inbox.append({"id": msg["id"], "result": result})

    server = Server(path, question=False, auto_finish=False)

    def run(executable, **kw):
        assert kw["prior"] == THREAD
        def identity(phase, **fields):
            kw["on_identity"](phase, **fields)
            if phase == "acknowledged" and race == "interrupt":
                for _ in range(2):
                    assert cli.main(["quota-resume-interrupt", *args]) == 0
                    assert json.loads(capsys.readouterr().out)["state"] == "interrupt_requested"

        result = m.run_turn(server, on_identity=identity, **{name: kw[name] for name in (
            "cwd", "prompt", "prior", "guard", "before_turn", "allow_questions",
            "claim_interrupt", "acknowledge_interrupt")})
        kw["before_reaped"](result)
        kw["on_identity"]("process_reaped")
        return result

    monkeypatch.setattr(q, "interrupt_segment", partial(q.interrupt_segment, root=root))
    monkeypatch.setattr(q, "execute", partial(q.execute, root=root, resolver=lambda ref: issue,
        runtime=lambda: ctx, runner=run, supervise=supervisor))
    args = [REF, "--at", AT, "--generation", "1"]
    assert cli.main(["quota-resume-worker", *args]) == (0 if race == "duplicate" else 1)
    captured = capsys.readouterr()
    assert "PRIVATE" not in captured.out + captured.err
    methods = [msg.get("method") for msg in server.sent]
    assert methods.count("thread/resume") == methods.count("thread/turns/list") == 1
    assert "thread/start" not in methods
    assert methods.count("account/rateLimits/read") == quota_reads
    assert methods.count("turn/start") == starts
    assert writes == phases
    assert methods.count("turn/interrupt") == int(race == "interrupt")
    if race == "interrupt":
        assert segment.confirm(1)["interrupt"] == "acknowledged"
        assert Journal(REF, AT, root=root).read().get("interrupt") is None
    if race == "disconnect":
        monkeypatch.setattr(q, "reconcile", partial(q.reconcile, root=root))
        with patch.object(q, "_save") as save:
            for _ in range(2):
                assert cli.main(["quota-resume-reconcile", *args]) == 0
                assert json.loads(capsys.readouterr().out)["state"] == "turn_unconfirmed"
            save.assert_not_called()
        assert writes == phases and len(server.sent) == len(methods)
        assert cli.main(["quota-resume-worker", *args]) == 1
        assert len(server.sent) == len(methods)


def test_legacy_rpc_consumes_notifications_but_resume_vetoes_close(tmp_path):
    # The non-resume RPC path retains the historical notification behavior.
    class Closed(FakeWire):
        def send(self, msg):
            self.sent.append(msg)
            self.inbox.extend([{"method": "thread/closed", "params": {"threadId": THREAD}},
                               {"id": msg["id"], "result": {"data": []}}])

    legacy = Closed(tmp_path)
    assert q._rpc(legacy, 90, "thread/turns/list") == {"data": []}
    checked = Closed(tmp_path)
    with pytest.raises(m.Unconfirmed, match="terminal_changed"):
        q.verify_before_turn(checked, THREAD, prior={"thread_id": THREAD, "turn_id": TURN},
                             context={}, guard=lambda: True)
    assert len(legacy.sent) == len(checked.sent) == 1
    assert len(checked.inbox) == 1  # aborted before consuming the stale response


def test_resume_quota_expires_during_final_guard(monkeypatch):
    from gway_agent_ops import quota_authority
    start = datetime.now(timezone.utc)
    clock = [start]

    class Controlled(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    def delayed_guard():
        clock[0] += timedelta(seconds=31)
        return True

    monkeypatch.setattr(q, "datetime", Controlled)
    monkeypatch.setattr(quota_authority, "account_matches", lambda *args: True)
    history = {"data": [{"id": TURN, "status": "completed", "items": [], "itemsView": "notLoaded"}]}
    reply = {"ordinaryUsageAllowed": True, "rateLimits": {"limitId": "codex", "planType": "pro",
             "primary": {"usedPercent": 10, "windowDurationMins": 10080,
                         "resetsAt": int(start.timestamp()) + 600}, "secondary": None}}
    prior = {"thread_id": THREAD, "turn_id": TURN, "terminal_status": "completed"}
    with patch.object(q, "_rpc", side_effect=[history, reply]) as rpc:
        with pytest.raises(m.Unconfirmed, match="authority_unavailable"):
            q.verify_before_turn(None, THREAD, prior=prior, context={}, guard=delayed_guard)
        assert rpc.call_count == 2
