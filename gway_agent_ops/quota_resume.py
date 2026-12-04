"""Opt-in first same-thread recovery segment, without a second acceptance.

The original dispatch, workspace and repository claim remain authoritative.
A queued/running intent consumes capacity; ambiguity is never replayed.
"""
from contextlib import contextmanager, ExitStack
from datetime import datetime,timedelta,timezone
import json
import os
from pathlib import Path
import subprocess

from . import background, capacity, continuation, coordination, managed_app_server, quota_probe
from . import workspace_parking as parking
from .adaptive_budget import context_id
from .app_server_journal import Journal
from .app_server_transport import Unconfirmed, _rpc
from .dispatch import DEFAULT_STATE, ISSUE, _private_directory, timestamp
from .github_issues import resolve
from .reporting import _key, enqueue
from .runtime import runtime_context, resolve_codex_binary, systemd_user_environment

FLAG=Path.home()/".config/gway-agent-ops/quota-resume.enabled"
MAX_AGE=timedelta(seconds=120)


def enabled():
    try:
        background._private_file(FLAG)
        return (FLAG.stat().st_size<=16 and FLAG.read_text().strip()=="enabled"
                and managed_app_server.enabled())
    except (OSError,ValueError,UnicodeError):
        return False


def _path(root,ref,at):
    return Path(root)/"quota-resumes"/(_key(ref,at)+".json")


def record_for(ref,at,root):
    path=_path(root,ref,at)
    if not path.exists() and not path.is_symlink():
        return None
    _private_directory(path.parent)
    row=background._read(path)
    if (type(row) is not dict or row.get("schema")!=1 or row.get("issue")!=ref
            or row.get("at")!=at or row.get("phase") not in ("queued","running","settled")
            or not coordination.matches(coordination.TOKEN,row.get("epoch"))
            or not coordination.matches(coordination.HEX,row.get("account"))
            or not continuation.THREAD.fullmatch(row.get("prior_turn") or "")):
        raise ValueError("quota_resume_record_invalid")
    timestamp(row["queued_at"])
    return row


def _save(root,row):
    path=_path(root,row["issue"],row["at"])
    _private_directory(path.parent)
    background._atomic(path,row)


def _accepted(root,ref,at):
    path=root/"accepted.jsonl"
    background._private_file(path)
    matches=[row for row in map(json.loads,path.read_text().splitlines())
             if row.get("issue")==ref and row.get("at")==at]
    if len(matches)!=1 or type(matches[0].get("coordination_claim")) is not dict:
        raise ValueError("quota_resume_acceptance_unverified")
    return matches[0]


def _binding(root,ref,at,*,now=None):
    from .quota_suspension import record_for as suspension
    from .repository_leases import present
    if not enabled() or present(root,ref):
        raise ValueError("quota_resume_disabled_or_reserved")
    suspended=suspension(ref,at,root)
    if suspended is None:
        raise ValueError("quota_resume_suspension_missing")
    prior=Journal(ref,at,root=root).confirm(1)
    accepted=_accepted(root,ref,at)
    box=coordination.configured(root)
    if box is None or box.config.get("quota_probe_coordination") is not True:
        raise ValueError("quota_resume_coordination_unavailable")
    box.verify(ref,at,accepted["coordination_claim"])
    bound=parking.binding(ref,at,root)
    if bound is None or bound["path"]!=prior["workspace"]:
        raise ValueError("quota_resume_workspace_unbound")
    _workspace(ref,prior,bound)
    return prior, suspended, accepted, box, bound


def _workspace(ref,prior,bound):
    path=Path(prior["workspace"])
    repo=ref.split("#",1)[0]
    from .workspace import _validate
    if not path.is_relative_to(parking._configured_root()):
        raise ValueError("quota_resume_workspace_changed")
    _validate(path,repo)
    if parking.snapshot(path,repo)!={k:bound[k] for k in ("path","identity","provenance")}:
        raise ValueError("quota_resume_workspace_changed")


def _fresh_probe(root,prior,suspended,box,*,now=None):
    now=now or datetime.now(timezone.utc)
    row=quota_probe._load(root)
    if (not row or row["phase"]!="released" or row["outcome"]!="eligible"
            or row["account"]!=prior["account"] or row["epoch"]!=box.config["epoch"]):
        raise ValueError("quota_resume_probe_unavailable")
    stamp=datetime.fromisoformat(row["observed_at"].replace("Z","+00:00"))
    since=datetime.fromisoformat(suspended["suspended_at"].replace("Z","+00:00"))
    if not since<=stamp<=now or now-stamp>MAX_AGE:
        raise ValueError("quota_resume_probe_stale")
    if box.quota_submission(row["account"],row["nonce"],create=False)[0]!="released":
        raise ValueError("quota_resume_probe_unacknowledged")


@contextmanager
def _locks(root,ref):
    """Admission order: submission gate, then canonical repo flock."""
    from .repository_leases import store
    _private_directory(root)
    requests=root/"requests"
    _private_directory(requests)
    with ExitStack() as gate, ExitStack() as repo:
        gate.enter_context(background._lock(requests/"submission.lock",nonblocking=True))
        if capacity.locked(root/"execution.lock"):
            raise ValueError("quota_resume_legacy_active")
        repo.enter_context(store(root).locked("repo:"+ref.split("#",1)[0]))
        yield gate.close


def _capacity(root,ref,at):
    others=[r for r in capacity.unresolved(root) if (r[0],r[1])!=(ref,at)]
    if len(others)>=capacity.capacity() or any(r[0].split("#",1)[0].casefold()==ref.split("#",1)[0].casefold() for r in others):
        raise ValueError("quota_resume_capacity_unavailable")


def schedule(ref,at,*,root=None,runner=subprocess.run):
    from .observation import observe
    from .nonblocking import _launch_prerequisites
    root=Path(root or DEFAULT_STATE)
    at=timestamp(at)
    if not ISSUE.fullmatch(ref):
        raise ValueError("invalid_issue_ref")
    with _locks(root,ref):
        if record_for(ref,at,root) is not None:
            return {"state":"already_requested"}
        if observe(ref,at,state_dir=root)["state"]!="quota_suspended":
            raise ValueError("quota_resume_not_suspended")
        _capacity(root,ref,at)
        prior,suspended,accepted,box,bound=_binding(root,ref,at)
        _fresh_probe(root,prior,suspended,box)
        executable=_launch_prerequisites()
        row={"schema":1,"issue":ref,"at":at,"phase":"queued",
             "epoch":box.config["epoch"],"account":prior["account"],
             "prior_turn":prior["turn_id"],"queued_at":timestamp()}
        _save(root,row)
        # Never retry systemd-run after writing this intent, even if the
        # return code or receipt is missing. The exact worker may arrive late.
    cmd=["systemd-run","--user","--quiet","--collect","--no-block",
             "--unit=gway-agent-quota-resume-"+_key(ref,at)[:32],
             "--property=RuntimeMaxSec=3600","--property=KillMode=control-group",
             "--property=Restart=no",
             "--setenv=GWAY_AGENT_WORKSPACE_ROOT="+os.environ.get("GWAY_AGENT_WORKSPACE_ROOT",""),
             "--setenv=GWAY_AGENT_SEED_CODEX_HOME="+os.environ.get("GWAY_AGENT_SEED_CODEX_HOME",""),
             "--setenv=PATH="+os.environ.get("PATH","/usr/local/bin:/usr/bin:/bin"),
             "--",executable,"quota-resume-worker",ref,"--at",at]
    # The worker must not race the parent's still-held admission locks.
    result=runner(cmd,capture_output=True,text=True,check=False,timeout=10,
                  env=systemd_user_environment())
    return {"state":"queued" if result.returncode==0 else "launch_unconfirmed"}


def verify_before_turn(wire,thread,*,prior,context,guard):
    """Read the latest exact turn and fresh quota on this same connection."""
    from .app_server_events import lifecycle_event
    from .quota_authority import assess, account_matches
    from .pickup_budget import parse_limits
    if thread!=prior["thread_id"]:
        raise Unconfirmed("quota_resume_thread_changed")
    page=_rpc(wire,90,"thread/turns/list",{"threadId":thread,"limit":1,
        "sortDirection":"desc","itemsView":"notLoaded"})
    rows=page.get("data")
    if (type(rows) is not list or len(rows)!=1 or type(rows[0]) is not dict
            or rows[0].get("id")!=prior["turn_id"] or rows[0].get("items")!=[]
            or rows[0].get("itemsView")!="notLoaded"):
        raise Unconfirmed("quota_resume_latest_turn_unverified")
    event=lifecycle_event({"method":"turn/completed","params":{"threadId":thread,"turn":rows[0]}})
    if (event is None or rows[0].get("status")!="failed"
            or event.error_code!="usageLimitExceeded"):
        raise Unconfirmed("quota_resume_terminal_changed")
    reply=_rpc(wire,91,"account/rateLimits/read")
    selected,reason,authority=assess(reply,account_match=account_matches(reply,context))
    now=datetime.now(timezone.utc)
    diagnostic={"stage":"ok" if reason is None else "quota_authority","authority":authority,
                "budgets":parse_limits({"rateLimits":selected},observed=now)}
    if not guard() or quota_probe.classify(diagnostic,now=datetime.now(timezone.utc))!="eligible":
        raise Unconfirmed("quota_resume_authority_unavailable")


def execute(ref,at,*,root=None,resolver=resolve,runtime=runtime_context,
            runner=managed_app_server.run):
    """Exact queued worker, one new turn only. No fallback or automatic replay."""
    from .observation import observe
    from .findings import parse_findings
    root=Path(root or DEFAULT_STATE)
    at=timestamp(at)
    with _locks(root,ref) as release_gate:
        row=record_for(ref,at,root)
        if row is None or row["phase"]!="queued" or observe(ref,at,state_dir=root)["state"]!="quota_resume_queued":
            raise ValueError("quota_resume_not_queued")
        _capacity(root,ref,at)
        prior,suspended,accepted,box,bound=_binding(root,ref,at)
        _fresh_probe(root,prior,suspended,box)
        if (row["epoch"],row["account"],row["prior_turn"])!=(box.config["epoch"],prior["account"],prior["turn_id"]):
            raise ValueError("quota_resume_identity_changed")
        context=runtime()
        executable=resolve_codex_binary(environment=context["environment"])
        managed_app_server.verify_version(executable,context["environment"])

        def guard():
            if not enabled():
                return False
            fresh=resolver(ref)
            current=runtime()
            if (f'{fresh["repository"]}#{fresh["number"]}'!=ref
                    or not continuation.eligible_issue(fresh)
                    or continuation.policy_digest(fresh)!=prior["policy"]
                    or not context["authentication_available"]
                    or str(Path(context["codex_home"]).resolve(strict=True))!=prior["codex_home"]
                    or context_id(runtime=lambda:context)!=prior["account"]
                    or not current["authentication_available"]
                    or str(Path(current["codex_home"]).resolve(strict=True))!=prior["codex_home"]
                    or context_id(runtime=lambda:current)!=prior["account"]):
                return False
            _workspace(ref,prior,bound)
            latest=coordination.configured(root)
            if latest is None or latest.config["epoch"]!=row["epoch"] or latest.config.get("quota_probe_coordination") is not True:
                return False
            latest.verify(ref,at,accepted["coordination_claim"])
            return True

        # Preserve the original journal. This new segment has its own
        # canonical phase transitions and cannot overwrite the failed turn.
        segment_root=root/"quota-resume-segments"/_key(ref,at)
        _private_directory(segment_root.parent)
        _private_directory(segment_root)
        segment=Journal(ref,at,root=segment_root)
        _save(root,{**row,"phase":"running"})
        release_gate()
        if not guard():
            raise Unconfirmed("quota_resume_authorization_changed")
        with parking.no_background_writers(Path(prior["workspace"])):
            parking.check_processes(Path(prior["workspace"]))
        segment.create(workspace=prior["workspace"],codex_home=prior["codex_home"],
                       policy=prior["policy"],account=prior["account"],prior=prior["thread_id"])

        def identity(phase,**fields):
            if phase=="acknowledged" and fields.get("turn_id")==prior["turn_id"]:
                raise Unconfirmed("quota_resume_turn_reused")
            segment.transition(phase,**fields)

        prompt=("Continue the existing authorized issue "+ref+" in this same thread. "
                "The previous turn ended because ordinary quota was exhausted. Inspect the current workspace "
                "and prior actions before continuing; do not repeat side effects without verifying their result. "
                "Respect all existing restrictions. Do not start background tasks or yield another continuation "
                "in this recovery segment. Do not push, merge, deploy or publish. Finish with "
                "AGENT_OPS_FINDINGS_JSON: followed by the required summary, findings, evidence and limitations object.")
        environment=dict(context["environment"])
        environment.pop("GWAY_AGENT_YIELD_CONTEXT",None)
        process=runner(executable,prompt=prompt,cwd=Path(prior["workspace"]),
            environment=environment,timeout=1800,prior=prior["thread_id"],guard=guard,
            before_turn=lambda wire,thread:verify_before_turn(wire,thread,prior=prior,context=context,guard=guard),
            on_identity=identity,claim_interrupt=segment.claim_interrupt,
            acknowledge_interrupt=segment.acknowledge_interrupt)
        result=segment.confirm(process.returncode)
        if result["turn_id"]==prior["turn_id"] or result["thread_id"]!=prior["thread_id"]:
            raise Unconfirmed("quota_resume_identity_changed")
        if segment.classify()["quota_recovery_candidate"]:
            # Subsequent suspension chaining is a separate increment.
            return {"state":"quota_resume_exhausted"}
        findings=None
        if process.returncode==0:
            thread,output=continuation.parse_events(process.stdout)
            if thread!=prior["thread_id"] or continuation.YIELD.fullmatch(output.strip()) or continuation.ASK.fullmatch(output.strip()):
                raise Unconfirmed("quota_resume_output_unconfirmed")
            findings=parse_findings(output)
        enqueue(ref,at,state_dir=root,status="finished" if process.returncode==0 else "codex_failed",
                exit_code=process.returncode,findings=findings,
                findings_state=("validated" if findings else "missing_or_invalid") if process.returncode==0 else None)
        _save(root,{**row,"phase":"settled"})
        recorded=coordination.release_if_configured(ref,at,accepted["coordination_claim"],root=root)
        return {"state":"finished" if process.returncode==0 else "codex_failed","coordination_release_recorded":recorded}


def tick(root=None):
    """Rotate at most four candidates, queue at most one worker per tick."""
    from .quota_suspension import active
    root=Path(root or DEFAULT_STATE)
    if not enabled():
        return {"state":"disabled"}
    _private_directory(root)
    cursor_path=root/"quota-resume-cursor.json"
    with background._lock(root/"quota-resume-scheduler.lock",nonblocking=True):
        rows=sorted(active(root),key=lambda row:_key(row["issue"],row["at"]))
        if not rows:
            return {"state":"idle"}
        try:
            cursor=background._read(cursor_path)
        except FileNotFoundError:
            cursor={"schema":1,"last":""}
        if (type(cursor) is not dict or cursor.get("schema")!=1
                or type(cursor.get("last")) is not str):
            raise ValueError("quota_resume_cursor_invalid")
        index=next((i for i,row in enumerate(rows) if _key(row["issue"],row["at"])>cursor["last"]),0)
        for row in (rows[index:]+rows[:index])[:4]:
            try:
                return schedule(row["issue"],row["at"],root=root)
            except (OSError,ValueError,RuntimeError,TypeError,KeyError):
                continue
            finally:
                background._atomic(cursor_path,{"schema":1,"last":_key(row["issue"],row["at"])})
    return {"state":"idle"}
