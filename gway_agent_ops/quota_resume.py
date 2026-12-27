"""Opt-in first same-thread recovery segment, without a second acceptance.

Continuation is bound to the current local execution and workspace.
A queued/running intent consumes capacity; ambiguity is never replayed.
"""
from contextlib import contextmanager, ExitStack
from datetime import datetime,timedelta,timezone
import json
import os
from pathlib import Path
import subprocess
import sqlite3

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
MAX_GENERATIONS=256
QUEUE_GRACE=timedelta(minutes=5)


# Fixed codes only: do not disclose arbitrary exception text, paths, or RPC data.
# Historical process-scan codes remain readable in durable receipts.
_DIAGNOSTIC_CODES = {
    "workspace_process_scan_unavailable": "workspace_fence",
    "workspace_process_scan_limit": "workspace_fence",
    "workspace_process_active": "workspace_fence",
    "workspace_background_active": "workspace_fence",
    "quota_resume_probe_stale": "quota_freshness",
    "quota_resume_probe_unavailable": "quota_freshness",
    "quota_resume_probe_unacknowledged": "quota_freshness",
    "quota_resume_authorization_changed": "authorization",
    "scoped_codex_version_unreviewed": "runtime_version",
    "managed_noninteractive_policy_required": "runtime",
    "managed_noninteractive_policy_unavailable": "runtime",
    "managed_effective_policy_unavailable": "runtime",
    "quota_resume_latest_turn_unverified": "protocol",
    "quota_resume_terminal_changed": "protocol",
    "quota_resume_authority_unavailable": "protocol",
}


def failure_diagnostic(exc):
    code = str(exc)
    stage = _DIAGNOSTIC_CODES.get(code)
    if stage is None:
        stage, code = "unconfirmed", "resume_evidence_unavailable"
    return {"state": "quota_resume_unconfirmed", "stage": stage, "reason": code}


_DIAGNOSTIC_STAGES = frozenset((*_DIAGNOSTIC_CODES.values(), "unconfirmed",
    "capacity", "binding", "quota_freshness", "runtime", "authorization",
    "workspace_fence", "journal", "execution", "settlement"))


def _validate_diagnostic(data):
    if (type(data) is not dict or set(data)!={"stage","reason","at"}
            or data["stage"] not in _DIAGNOSTIC_STAGES
            or data["reason"] not in (*_DIAGNOSTIC_CODES, "resume_evidence_unavailable")):
        raise ValueError("quota_resume_diagnostic_invalid")
    timestamp(data["at"])


def _persist_failure(root, row, stage, exc):
    # Called under the same repository lock; preserve any newer durable phase.
    current=record_for(row["issue"],row["at"],root)
    if (current is None or current.get("generation")!=row["generation"]
            or current.get("supervisor")!=row.get("supervisor")
            or current["phase"] not in ("preflight","running")):
        return
    diagnostic=failure_diagnostic(exc)
    _save(root,{**current,"diagnostic":{"stage":stage,
        "reason":diagnostic["reason"],"at":timestamp()}})


def execution_projection(row):
    """Local evidence only: retained is not a new remote claim attestation."""
    phase=row["phase"]
    execution={"queued":"queued","preflight":"preflight","running":"turn_unconfirmed",
               "retryable":"preflight_failed","suspended":"suspended",
               "terminal":"terminal","settled":"terminal","retiring":"interruption_pending",
               "retired":"interrupted","released":"released"}[phase]
    capacity_released=(phase in ("retryable","suspended","terminal","settled","retired","released")
                      or (phase=="retiring" and "preflight_reconciled_at" in row))
    reservation=("released" if phase=="released" else "release_pending" if phase in ("settled","retired") else "retained")
    return {"resume_phase":phase,"execution_state":execution,
            "capacity_state":"released" if capacity_released else "held",
            **({} if row.get("local_dispatch") else {"reservation_state":reservation}),
            **({"resume_diagnostic":row["diagnostic"]} if "diagnostic" in row else {})}


def retained_reservations(root):
    """Bounded local reservation evidence independent of worker capacity."""
    root=Path(root)
    folder=root/"quota-resumes"
    if not folder.exists() and not folder.is_symlink():
        return []
    _private_directory(folder)
    paths=sorted(folder.glob("*.json"))
    if len(paths)>4096:
        raise ValueError("quota_resume_inventory_limit")
    result=[]
    for path in paths:
        raw=background._read(path)
        if path!=_path(root,raw["issue"],raw["at"]):
            raise ValueError("quota_resume_record_invalid")
        row=record_for(raw["issue"],raw["at"],root)
        view=execution_projection(row)
        if view["capacity_state"]=="released" and view.get("reservation_state", "released")!="released":
            result.append({"issue":row["issue"],"at":row["at"],
                           "generation":row.get("generation"),**view})
    return result


def enabled():
    try:
        background._private_file(FLAG)
        return (FLAG.stat().st_size<=16 and FLAG.read_text().strip()=="enabled"
                and managed_app_server.enabled())
    except (OSError,ValueError,UnicodeError):
        return False


def _path(root,ref,at):
    return Path(root)/"quota-resumes"/(_key(ref,at)+".json")


def record_for(ref,at,root,*,reader=None):
    path=_path(root,ref,at)
    if not path.exists() and not path.is_symlink():
        return None
    _private_directory(path.parent)
    row=(reader or background._read)(path)
    if (type(row) is not dict or row.get("schema")!=1 or row.get("issue")!=ref
            or row.get("at")!=at or row.get("phase") not in ("queued","preflight","running","suspended","retryable","terminal","settled","retiring","retired","released")
            or not coordination.matches(coordination.TOKEN,row.get("epoch"))
            or not coordination.matches(coordination.HEX,row.get("account"))
            or not continuation.THREAD.fullmatch(row.get("prior_turn") or "")):
        raise ValueError("quota_resume_record_invalid")
    timestamp(row["queued_at"])
    if "diagnostic" in row:
        _validate_diagnostic(row["diagnostic"])
    if "preflight_reconciled_at" in row:
        timestamp(row["preflight_reconciled_at"])
    if "generation" in row:
        gen,source=row["generation"],row.get("source_generation")
        if type(gen) is not int or type(source) is not int or not (0<=source<gen<=MAX_GENERATIONS or (gen==source==0 and row.get("wait_retirement") is True and row["phase"] in ("retiring","retired","released"))):
            raise ValueError("quota_resume_generation_invalid")
        timestamp(row["source_suspended_at"])
        if row["phase"] in ("suspended","retryable"):
            timestamp(row["suspended_at"])
    return row


def _save(root,row):
    path=_path(root,row["issue"],row["at"])
    _private_directory(path.parent)
    background._atomic(path,row)


def _segment(root,ref,at,generation):
    return Journal(ref,at,root=root/"quota-resume-segments"/_key(ref,at)/str(generation))


def _unit(ref,at,generation):
    import hashlib
    return "gway-agent-quota-resume-"+hashlib.sha256((_key(ref,at)+":"+str(generation)).encode()).hexdigest()[:32]+".service"


def _archive(root,row):
    folder=root/"quota-resume-attempts"/_key(row["issue"],row["at"])
    _private_directory(folder.parent)
    _private_directory(folder)
    path=folder/(str(row["generation"])+".json")
    if path.exists() or path.is_symlink():
        if background._read(path)!=row:
            raise ValueError("quota_resume_history_conflict")
    else:
        background._atomic(path,row)


def latest_suspension(root,original):
    """Project the last verified quota terminal without mutating its receipt."""
    ref,at=original["issue"],original["at"]
    row=record_for(ref,at,root)
    if row is None or "generation" not in row:
        return original
    gen=row["generation"] if row["phase"]=="suspended" else row["source_generation"]
    stamp=row.get("suspended_at",row["source_suspended_at"])
    if gen==0:
        return {**original,"suspended_at":stamp,"generation":0}
    journal=_segment(root,ref,at,gen)
    source=row if row["generation"]==gen else background._read(root/"quota-resume-attempts"/_key(ref,at)/(str(gen)+".json"))
    if source["generation"]!=gen or source["phase"]!="suspended":
        raise ValueError("quota_resume_chain_invalid")
    external=source.get("wait")
    result=journal.confirm(0 if external else 1)
    initial=Journal(ref,at,root=root).confirm(0 if original["reason"]=="external_receipt" else 1)
    if ((not external and not journal.classify()["quota_recovery_candidate"])
            or (external and (result.get("interrupt") is not None or external["turn_id"]!=result["turn_id"]
                or external["journal_at"]!=result["updated_at"]))
            or any(result[k]!=initial[k] for k in ("thread_id","account","workspace","codex_home","policy"))
            or result["turn_id"]==initial["turn_id"]):
        raise ValueError("quota_resume_chain_invalid")
    return {**original,"turn_id":result["turn_id"],"journal_at":result["updated_at"],
            "suspended_at":stamp,"generation":gen,"epoch":source["epoch"],"reason":"external_receipt" if external else "included_usage_exhausted",
            **({"watch_id":external["watch_id"],"spec_digest":external["spec_digest"]} if external else {})}


def pending_release_repo(root,ref,*,issue_scoped=False):
    """Keep local writers fenced until the original exact central claim is acknowledged."""
    folder=Path(root)/"quota-resumes"
    if not folder.exists() and not folder.is_symlink():
        return False
    _private_directory(folder)
    from .capacity import same_scope
    for path in folder.glob("*.json"):
        row=background._read(path)
        checked=record_for(row["issue"],row["at"],root)
        if path!=_path(root,row["issue"],row["at"]):
            raise ValueError("quota_resume_record_invalid")
        if same_scope(checked["issue"],ref,issue_scoped=issue_scoped) and checked["phase"] in ("retryable","terminal","settled","retiring","retired"):
            return True
    return False


def _accepted(root,ref,at):
    path=root/"accepted.jsonl"
    background._private_file(path)
    matches=[row for row in map(json.loads,path.read_text().splitlines())
             if row.get("issue")==ref and row.get("at")==at]
    if len(matches)!=1 or not (
            (type(matches[0].get("coordination_claim")) is dict and "local_destination" not in matches[0])
            or (type(matches[0].get("local_destination")) is dict and "coordination_claim" not in matches[0])):
        raise ValueError("quota_resume_acceptance_unverified")
    return matches[0]


def _binding(root,ref,at,*,now=None):
    from .quota_suspension import record_for as suspension
    from .repository_leases import present
    from . import scoped_continuation as scoped
    scope=scoped.bound(root,ref,at)
    if (not enabled() and scope is None) or present(root,ref):
        raise ValueError("quota_resume_disabled_or_reserved")
    suspended=suspension(ref,at,root)
    if suspended is None:
        raise ValueError("quota_resume_suspension_missing")
    if scope is not None:
        scoped.suspension_scope(root,suspended)
    generation=suspended.get("generation",0)
    external=suspended["reason"]=="external_receipt"
    if external:
        from . import external_receipts
        if not external_receipts.enabled() and scope is None:
            raise ValueError("external_await_disabled")
    prior=(Journal(ref,at,root=root) if generation==0 else _segment(root,ref,at,generation)).confirm(0 if external else 1)
    accepted=_accepted(root,ref,at)
    box=coordination.configured(root)
    if box is None or (box.config.get("quota_probe_coordination") is not True and scope is None):
        raise ValueError("quota_resume_coordination_unavailable")
    if ("epoch" in suspended and suspended["epoch"]!=box.config["epoch"]) or (external and "epoch" not in suspended):
        raise ValueError("quota_resume_epoch_changed")
    coordination.verify_acceptance(box,ref,at,accepted)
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
    if (not row or row["schema"]!=2 or row["node"]!=box.node
            or row["phase"]!="released" or row["outcome"]!="eligible"
            or row["account"]!=prior["account"] or row["epoch"]!=box.config["epoch"]):
        raise ValueError("quota_resume_probe_unavailable")
    from . import scoped_continuation as scoped
    scope=scoped.bound(root,suspended["issue"],suspended["at"])
    if (scope is not None and (row["nonce"]!=scope["probe_nonce"]
                               or row.get("scope_digest")!=scoped.digest(scope))
            or scope is None and row.get("scope_digest") is not None):
        raise ValueError("scoped_probe_identity_changed")
    stamp=datetime.fromisoformat(row["observed_at"].replace("Z","+00:00"))
    since=datetime.fromisoformat(suspended["suspended_at"].replace("Z","+00:00"))
    if suspended["reason"]=="external_receipt":
        from .external_receipts import receipt
        event=receipt(suspended["watch_id"],suspended["spec_digest"],root=root)
        if event is None:
            raise ValueError("external_receipt_pending")
        since=max(since,datetime.fromisoformat(event["observed_at"].replace("Z","+00:00")))
    if not since<=stamp<=now or now-stamp>MAX_AGE:
        raise ValueError("quota_resume_probe_stale")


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


def schedule(ref,at,*,root=None,runner=subprocess.run,automatic=False):
    from .observation import observe
    from .nonblocking import _launch_prerequisites
    root=Path(root or DEFAULT_STATE)
    at=timestamp(at)
    if not ISSUE.fullmatch(ref):
        raise ValueError("invalid_issue_ref")
    with _locks(root,ref):
        from .restore_issue import recovered
        if recovered(root,ref,at):
            raise ValueError("restored_invocation_unknown")
        old=record_for(ref,at,root)
        # Recheck under admission locks: a scheduler snapshot may predate
        # reconciliation. Explicit scheduling is not an automatic retry.
        if automatic and old is not None and old["phase"]=="retryable":
            raise ValueError("quota_resume_retry_not_automatic")
        if old is not None and ("generation" not in old or old["phase"] not in ("suspended","retryable")):
            return {"state":"already_requested"}
        if observe(ref,at,state_dir=root)["state"] not in ("quota_suspended","external_waiting","quota_resume_preflight_failed"):
            raise ValueError("quota_resume_not_suspended")
        _capacity(root,ref,at)
        prior,suspended,accepted,box,bound=_binding(root,ref,at)
        _fresh_probe(root,prior,suspended,box)
        executable=_launch_prerequisites()
        generation=1 if old is None else old["generation"]+1
        from . import scoped_continuation as scoped
        if scoped.bound(root,ref,at) is not None and generation!=1:
            raise ValueError("scoped_continuation_single_resume")
        if generation>MAX_GENERATIONS:
            raise ValueError("quota_resume_history_full")
        if old is not None:
            _archive(root,old)
        row={"schema":1,"issue":ref,"at":at,"phase":"queued","generation":generation,
             "source_generation":suspended.get("generation",0),"source_suspended_at":suspended["suspended_at"],
             "epoch":box.config["epoch"],"account":prior["account"],
             "prior_turn":prior["turn_id"],"queued_at":timestamp()}
        if "local_destination" in accepted:
            row["local_dispatch"] = True
        _save(root,row)
        # Never retry systemd-run after writing this intent, even if the
        # return code or receipt is missing. The exact worker may arrive late.
    cmd=["systemd-run","--user","--quiet","--no-block",
             "--unit="+_unit(ref,at,generation),
             "--property=RuntimeMaxSec=3600","--property=KillMode=control-group",
             "--property=Restart=no",
             "--setenv=GWAY_AGENT_WORKSPACE_ROOT="+os.environ.get("GWAY_AGENT_WORKSPACE_ROOT",""),
             "--setenv=GWAY_AGENT_SEED_CODEX_HOME="+os.environ.get("GWAY_AGENT_SEED_CODEX_HOME",""),
             "--setenv=PATH="+os.environ.get("PATH","/usr/local/bin:/usr/bin:/bin"),
             "--",executable,"quota-resume-worker",ref,"--at",at,"--generation",str(generation)]
    # The worker must not race the parent's still-held admission locks.
    result=runner(cmd,capture_output=True,text=True,check=False,timeout=10,
                  env=systemd_user_environment())
    return {"state":"queued" if result.returncode==0 else "launch_unconfirmed"}


def verify_before_turn(wire,thread,*,prior,context,guard):
    """Read the latest exact turn and fresh quota on this same connection."""
    from .app_server_events import UUID, lifecycle_event
    from .quota_authority import assess, account_matches
    from .pickup_budget import parse_limits
    if thread!=prior["thread_id"]:
        raise Unconfirmed("quota_resume_thread_changed")
    expected=prior.get("terminal_status","failed")

    def check_notification(message):
        # Negative evidence only. No notification can substitute for either
        # authoritative response, authorize launch, or change the journal.
        method = message.get("method")
        if method == "account/updated":
            raise Unconfirmed("quota_resume_authority_unavailable")
        if method not in ("thread/closed", "thread/archived", "turn/started", "turn/completed"):
            return
        params = message.get("params")
        target = params.get("threadId") if type(params) is dict else None
        if type(target) is str and UUID.fullmatch(target) and target != thread:
            return
        event = lifecycle_event(message)
        if (event is not None and event.kind == "terminal" and event.thread_id == thread
                and event.turn_id == prior["turn_id"] and event.status == expected
                and (expected == "completed" or event.quota_terminal)):
            return  # duplicate of the exact previous terminal
        raise Unconfirmed("quota_resume_terminal_changed")

    page=_rpc(wire,90,"thread/turns/list",{"threadId":thread,"limit":1,
        "sortDirection":"desc","itemsView":"notLoaded"}, on_notification=check_notification)
    rows=page.get("data")
    if (type(rows) is not list or len(rows)!=1 or type(rows[0]) is not dict
            or rows[0].get("id")!=prior["turn_id"] or rows[0].get("items")!=[]
            or rows[0].get("itemsView")!="notLoaded"):
        raise Unconfirmed("quota_resume_latest_turn_unverified")
    event=lifecycle_event({"method":"turn/completed","params":{"threadId":thread,"turn":rows[0]}})
    if (event is None or rows[0].get("status")!=expected
            or expected not in ("completed","failed")
            or (expected=="failed" and event.error_code!="usageLimitExceeded")):
        raise Unconfirmed("quota_resume_terminal_changed")
    reply=_rpc(wire,91,"account/rateLimits/read",on_notification=check_notification)
    selected,reason,authority=assess(reply,account_match=account_matches(reply,context))
    now=datetime.now(timezone.utc)
    diagnostic={"stage":"ok" if reason is None else "quota_authority","authority":authority,
                "budgets":parse_limits({"rateLimits":selected},observed=now)}
    if not guard() or quota_probe.classify(diagnostic,now=datetime.now(timezone.utc))!="eligible":
        raise Unconfirmed("quota_resume_authority_unavailable")


def execute(ref,at,*,generation,root=None,resolver=resolve,runtime=runtime_context,
            runner=managed_app_server.run,supervise=None):
    """Exact queued worker, one new turn only. No fallback or automatic replay."""
    from .observation import observe
    from .findings import diagnose_findings, CONSTRAINTS
    root=Path(root or DEFAULT_STATE)
    at=timestamp(at)
    with _locks(root,ref) as release_gate:
        from .restore_issue import recovered
        if recovered(root,ref,at):
            raise ValueError("restored_invocation_unknown")
        row=record_for(ref,at,root)
        if (row is None or row.get("generation")!=generation or row["phase"]!="queued"
                or observe(ref,at,state_dir=root)["state"]!="quota_resume_queued"):
            raise ValueError("quota_resume_not_queued")
        from .direct_recovery import direct_supervision
        supervisor=(supervise or direct_supervision)(ref,at,expected_unit=_unit(ref,at,generation))
        if supervisor is None or supervisor["unit"]!=_unit(ref,at,generation):
            raise ValueError("quota_resume_supervision_missing")
        row={**row,"phase":"preflight","supervisor":supervisor}
        _save(root,row)
        stage="capacity"
        try:
            _capacity(root,ref,at)
            stage="binding"
            prior,suspended,accepted,box,bound=_binding(root,ref,at)
            stage="quota_freshness"
            _fresh_probe(root,prior,suspended,box)
            if (row["epoch"],row["account"],row["prior_turn"])!=(box.config["epoch"],prior["account"],prior["turn_id"]):
                raise ValueError("quota_resume_identity_changed")
            stage="runtime"
            context=runtime()
            from . import noninteractive
            noninteractive.validate(context)
            executable=resolve_codex_binary(environment=context["environment"])

            from . import scoped_continuation as scoped
            scope=scoped.bound(root,ref,at)
            if scope is not None:
                managed_app_server.check_scoped_version(executable,context["environment"])
            def guard():
                if scope is not None:
                    if scoped.suspension_scope(root,suspended)!=scope or not scoped.live_guard(root,scope,runtime):
                        return False
                elif not enabled():
                    return False
                if suspended["reason"]=="external_receipt":
                    from . import external_receipts
                    if (not external_receipts.enabled() and scope is None) or external_receipts.receipt(suspended["watch_id"],suspended["spec_digest"],root=root) is None:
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
                if latest is None or latest.config["epoch"]!=row["epoch"] or (latest.config.get("quota_probe_coordination") is not True and scope is None):
                    return False
                coordination.verify_acceptance(latest,ref,at,accepted)
                return True

            # Preserve the original journal. This new segment has its own
            # canonical phase transitions and cannot overwrite the failed turn.
            segment=_segment(root,ref,at,generation)
            _private_directory(segment.folder.parent.parent.parent)
            _private_directory(segment.folder.parent.parent)
            _private_directory(segment.folder.parent)
            release_gate()
            stage="authorization"
            if not guard():
                raise Unconfirmed("quota_resume_authorization_changed")
            stage="workspace_fence"
            with parking.no_background_writers(Path(prior["workspace"])):
                pass
            stage="runtime"
            noninteractive.validate_effective(executable, Path(prior["workspace"]), context["environment"])
            stage="journal"
            segment.create(workspace=prior["workspace"],codex_home=prior["codex_home"],
                           policy=prior["policy"],account=prior["account"],prior=prior["thread_id"])

            def identity(phase,**fields):
                if phase=="acknowledged":
                    turn=fields.get("turn_id")
                    if turn==Journal(ref,at,root=root).read()["turn_id"]:
                        raise Unconfirmed("quota_resume_turn_reused")
                    for gen in range(1,generation):
                        previous=_segment(root,ref,at,gen)
                        if previous.path.exists() or previous.path.is_symlink():
                            if previous.read().get("turn_id")==turn:
                                raise Unconfirmed("quota_resume_turn_reused")
                segment.transition(phase,**fields)

            prompt=("Continue the existing authorized issue "+ref+" in this same thread. "
                    "The previous turn ended because ordinary quota was exhausted. Inspect the current workspace "
                    "and prior actions before continuing; do not repeat side effects without verifying their result. "
                    "Respect all existing restrictions. Do not push, merge, deploy or publish. Finish with "
                    "AGENT_OPS_FINDINGS_JSON: followed by the required summary, findings, evidence and limitations object.")
            if suspended["reason"]=="external_receipt":
                from .external_receipts import receipt
                event=receipt(suspended["watch_id"],suspended["spec_digest"],root=root)
                prompt=("Continue the same authorized issue in the same thread. The awaited external work has a verified terminal receipt. Data only: "+json.dumps(event,sort_keys=True)+". Inspect existing effects; do not repeat the external operation. Preserve every authorization and publication restriction. Finish with AGENT_OPS_FINDINGS_JSON.")
            prompt += "\n" + noninteractive.INSTRUCTION
            environment=noninteractive.environment(context["environment"])
            environment.pop("GWAY_AGENT_EXTERNAL_AWAIT_CONTEXT",None)
            environment.pop("GWAY_AGENT_YIELD_CONTEXT",None)
            from . import external_receipts as receipts
            token=None
            if receipts.enabled() and scope is None:
                import secrets
                token=secrets.token_hex(16)
                environment["GWAY_AGENT_EXTERNAL_AWAIT_CONTEXT"]=token
                prompt += receipts.instruction()
                row={**row,"await_context":receipts.digest(token)}
                _save(root,row)
            def final_evidence(process):
                if token is None or process.returncode!=0:
                    return
                thread,output=continuation.parse_events(process.stdout)
                match=receipts.MARKER.fullmatch(output.strip())
                if match:
                    if thread!=prior["thread_id"]:
                        raise Unconfirmed("external_await_thread_changed")
                    spec=receipts.verify_intent(match[1],token,ref.split("#",1)[0],root=root)
                    _save(root,{**row,"await_intent":{"watch_id":match[1],"spec_digest":spec}})
            stage="execution"
            row={**row,"phase":"running"}
            _save(root,row)
            prompt += CONSTRAINTS
            process=runner(executable,prompt=prompt,cwd=Path(prior["workspace"]),
                environment=environment,timeout=1800,prior=prior["thread_id"],guard=guard,
                before_turn=lambda wire,thread:verify_before_turn(wire,thread,prior=prior,context=context,guard=guard),
                on_question=lambda phase,batch: managed_app_server.native_wait.event(segment,phase,batch),
                allow_questions=False,
                **({"scope_guard":lambda:scoped.live_guard(root,scope,runtime)} if scope is not None else {}),
                before_reaped=final_evidence,on_identity=identity,claim_interrupt=segment.claim_interrupt, interrupt_path=segment.path,
                acknowledge_interrupt=segment.acknowledge_interrupt)
            stage="settlement"
            result=segment.confirm(process.returncode)
            if result["turn_id"]==prior["turn_id"] or result["thread_id"]!=prior["thread_id"]:
                raise Unconfirmed("quota_resume_identity_changed")
            if segment.classify()["quota_recovery_candidate"]:
                return _suspend(root,row,segment)
            findings=None
            reason=None
            if process.returncode==0:
                thread,output=continuation.parse_events(process.stdout)
                from .external_receipts import MARKER
                if thread!=prior["thread_id"] or continuation.YIELD.fullmatch(output.strip()) or continuation.ASK.fullmatch(output.strip()):
                    raise Unconfirmed("quota_resume_output_unconfirmed")
                if MARKER.fullmatch(output.strip()):
                    if token is None:
                        raise Unconfirmed("external_await_disabled")
                    final_evidence(process)
                    return _suspend_external(root,record_for(ref,at,root),segment)
                findings,reason=diagnose_findings(output)
            row=_terminal_receipt(root,row,segment,process.returncode,findings,reason)
            return _settle(root,row)
        except (OSError,ValueError,RuntimeError,TypeError,KeyError,sqlite3.Error,subprocess.SubprocessError) as exc:
            _persist_failure(root,row,stage,exc)
            raise


def _suspend_external(root,row,segment):
    from . import external_receipts as receipts
    result=segment.confirm(0)
    intent=row.get("await_intent")
    if not intent or result.get("interrupt") is not None:
        raise Unconfirmed("external_await_boundary_unverified")
    receipts.verify_digest(intent["watch_id"],row["await_context"],row["issue"].split("#",1)[0],intent["spec_digest"],root=root)
    wait={**intent,"turn_id":result["turn_id"],"journal_at":result["updated_at"]}
    _save(root,{**row,"phase":"suspended","suspended_at":timestamp(),"wait":wait})
    return {"state":"external_waiting","generation":row["generation"]}


def _suspend(root,row,segment):
    if not segment.classify()["quota_recovery_candidate"]:
        raise ValueError("quota_resume_suspension_unverified")
    _save(root,{**row,"phase":"suspended","suspended_at":timestamp()})
    return {"state":"quota_suspended","generation":row["generation"]}


def _terminal_receipt(root,row,segment,code,findings,reason=None):
    result=segment.confirm(code)
    if segment.classify()["quota_recovery_candidate"] or result["turn_id"]==row["prior_turn"]:
        raise ValueError("quota_resume_terminal_unverified")
    row={**row,"phase":"terminal","terminal":{"turn_id":result["turn_id"],
         "exit_code":code,"findings":findings,"findings_reason":reason}}
    _save(root,row)
    return row


def _settle(root,row):
    """Repeat exact reporting and central release after any receipt boundary."""
    ref,at=row["issue"],row["at"]
    terminal=row["terminal"]
    code=terminal["exit_code"]
    segment=_segment(root,ref,at,row["generation"])
    result=segment.confirm(code)
    if (result["turn_id"]!=terminal["turn_id"] or segment.classify()["quota_recovery_candidate"]
            or result["thread_id"]!=Journal(ref,at,root=root).read()["thread_id"]):
        raise ValueError("quota_resume_terminal_unverified")
    accepted=_accepted(root,ref,at)
    box=coordination.configured(root)
    if box is None or box.config["epoch"]!=row["epoch"]:
        raise ValueError("quota_resume_epoch_changed")
    if "local_destination" in accepted:
        coordination.verify_acceptance(box,ref,at,accepted)
    status="finished" if code==0 else "codex_failed"
    findings=terminal["findings"]
    delivered=root/"delivered"/(_key(ref,at)+".json")
    if delivered.exists() or delivered.is_symlink():
        from .reporting import _validate_report
        report=_validate_report(background._read(delivered),ref,at,delivered=True)
    else:
        report=enqueue(ref,at,state_dir=root,status=status,exit_code=code,findings=findings,findings_reason=terminal.get("findings_reason"),
                       findings_state=("validated" if findings else "missing_or_invalid") if code==0 else None)
    if report["status"]!=status or report["exit_code"]!=code:
        raise ValueError("quota_resume_report_conflict")
    row={**row,"phase":"settled"}
    _save(root,row)
    if "local_destination" in accepted:
        _save(root,{**row,"phase":"released"})
        return {"state":status,"local_settlement":True}
    box.terminal(ref,at,accepted["coordination_claim"])
    state,_=box.submission(ref,at,create=False)
    if state=="released":
        _save(root,{**row,"phase":"released"})
    return {"state":status,"coordination_release_recorded":True,
            "coordination_release_confirmed":state=="released"}


def _absent(ref,at,generation,runner):
    """A queued generation may be revoked only with exact no-unit evidence."""
    keys=("LoadState","ActiveState","Job","MainPID","ControlPID","TasksCurrent","ControlGroup")
    result=runner(["systemctl","--user","show",_unit(ref,at,generation),
                   *("--property="+k for k in keys)],capture_output=True,text=True,
                  check=False,timeout=10,env=systemd_user_environment())
    if result.returncode!=0:
        return False
    props={}
    for line in result.stdout.splitlines():
        k,sep,v=line.partition("=")
        if not sep or k not in keys or k in props:
            return False
        props[k]=v
    return (props.get("LoadState")=="not-found" and props.get("ActiveState")=="inactive"
            and props.get("Job") in ("0","") and props.get("MainPID")=="0"
            and props.get("ControlPID")=="0" and props.get("TasksCurrent") in ("0","[not set]")
            and props.get("ControlGroup")=="")


def _inactive(row,runner):
    from .direct_recovery import direct_supervision,_systemd_inactive
    supervisor=row.get("supervisor")
    if type(supervisor) is not dict or direct_supervision(row["issue"],row["at"],
            invocation=supervisor.get("invocation_id"),cgroup_text="0::"+str(supervisor.get("cgroup")),
            expected_unit=_unit(row["issue"],row["at"],row["generation"]))!=supervisor:
        raise ValueError("quota_resume_supervision_missing")
    _systemd_inactive(supervisor,runner=runner)


def _retire(root,row,runner):
    """Explicit interruption; never infer successful or absent remote effects."""
    ref,at=row["issue"],row["at"]
    accepted=_accepted(root,ref,at)
    box=coordination.configured(root)
    if box is None or box.config["epoch"]!=row["epoch"]:
        raise ValueError("quota_resume_epoch_changed")
    if "local_destination" in accepted:
        coordination.verify_acceptance(box,ref,at,accepted)
    if row.get("scoped_quota_retirement"):
        from . import scoped_continuation as scoped
        if scoped.quota_retirement_evidence(root,ref,at,row["generation"])!=row["scoped_quota_retirement"]:
            raise ValueError("scoped_retirement_evidence_changed")
    elif row.get("wait_retirement"):
        from . import external_receipts as receipts
        binding=row["wait_receipt"]
        event=receipts.receipt(binding["watch_id"],binding["spec_digest"],root=root)
        if event is None or receipts.digest(event)!=binding["digest"]:
            raise ValueError("external_wait_retirement_receipt_changed")
    if row["phase"]=="retiring":
        coordination.verify_acceptance(box,ref,at,accepted)
        if not row.get("wait_retirement"):
            _inactive(row,runner)
        archive=parking.park(ref,at,root=root)
        row={**row,"phase":"retired","archive":archive["archive"]}
        _save(root,row)
    else:
        # Revalidate the durable archive without touching a successor.
        archive=parking.park(ref,at,root=root)
        if archive["archive"]!=row["archive"]:
            raise ValueError("quota_resume_archive_changed")
    delivered=root/"delivered"/(_key(ref,at)+".json")
    if delivered.exists() or delivered.is_symlink():
        from .reporting import _validate_report
        report=_validate_report(background._read(delivered),ref,at,delivered=True)
    else:
        report=enqueue(ref,at,state_dir=root,status="interrupted")
    if report["status"]!="interrupted" or report.get("exit_code") is not None:
        raise ValueError("quota_resume_report_conflict")
    if "local_destination" in accepted:
        _save(root,{**row,"phase":"released"})
        return {"state":"interrupted","workspace":archive,"local_settlement":True}
    box.terminal(ref,at,accepted["coordination_claim"])
    state,_=box.submission(ref,at,create=False)
    if state=="released":
        _save(root,{**row,"phase":"released"})
    return {"state":"interrupted","workspace":archive,
            "coordination_release_recorded":True,"coordination_release_confirmed":state=="released"}


def inspect_segment(ref,at,*,generation,root=None):
    from .app_server_recovery import inspect
    root=Path(root or DEFAULT_STATE)
    at=timestamp(at)
    row=record_for(ref,at,root)
    if row is None or row.get("generation")!=generation:
        raise ValueError("quota_resume_generation_changed")
    result=inspect(ref,at,root=_segment(root,ref,at,generation).folder.parent)
    return {**result,"generation":generation}


def interrupt_segment(ref,at,*,generation,root=None):
    root=Path(root or DEFAULT_STATE)
    at=timestamp(at)
    row=record_for(ref,at,root)
    if row is None or row.get("generation")!=generation or row["phase"]!="running":
        raise ValueError("quota_resume_generation_changed")
    return _segment(root,ref,at,generation).request_interrupt()


def _retire_wait(root,ref,at,row,runner):
    from .quota_suspension import record_for as suspension
    from . import external_receipts as receipts
    from .observation import observe
    observed=observe(ref,at,state_dir=root)["state"]
    if observed=="quota_resume_preflight_failed":
        current=suspension(ref,at,root)
        if current is None:
            raise ValueError("quota_resume_suspension_missing")
        observed="external_waiting" if current["reason"]=="external_receipt" else "quota_suspended"
    if observed=="quota_suspended":
        from . import scoped_continuation as scoped
        scope=scoped.historical_scope(root,ref,at)
        if scope is not None:
            current=suspension(ref,at,root)
            if current is None or current["reason"]!="included_usage_exhausted":
                raise ValueError("scoped_retirement_terminal_unverified")
            gen=current.get("generation",0)
            proof=scoped.quota_retirement_evidence(root,ref,at,gen)
            box=coordination.configured(root)
            accepted=_accepted(root,ref,at)
            if box is None or box.config["epoch"]!=scope["epoch"]:
                raise ValueError("quota_resume_epoch_changed")
            coordination.verify_acceptance(box,ref,at,accepted)
            if row is None:
                row={"schema":1,"issue":ref,"at":at,"generation":0,"source_generation":0,
                     "source_suspended_at":current["suspended_at"],"queued_at":timestamp(),
                     "prior_turn":current["turn_id"],"account":current["account"],"epoch":scope["epoch"]}
            row={**row,"phase":"retiring","wait_retirement":True,"scoped_quota_retirement":proof}
            _save(root,row)
            return _retire(root,row,runner)
    if observed!="external_waiting":
        raise ValueError("external_wait_missing")
    current=suspension(ref,at,root)
    if current is None or current["reason"]!="external_receipt":
        raise ValueError("external_wait_missing")
    event=receipts.receipt(current["watch_id"],current["spec_digest"],root=root)
    if event is None:
        event=receipts.observe(current["watch_id"],root=root,runner=runner)
    if event is None:
        raise ValueError("external_wait_still_pending")
    box=coordination.configured(root)
    accepted=_accepted(root,ref,at)
    epoch=row["epoch"] if row is not None else current.get("epoch")
    if box is None or epoch!=box.config["epoch"]:
        raise ValueError("quota_resume_epoch_changed")
    coordination.verify_acceptance(box,ref,at,accepted)
    if row is None:
        row={"schema":1,"issue":ref,"at":at,"generation":0,"source_generation":0,
             "source_suspended_at":current["suspended_at"],"queued_at":timestamp(),
             "prior_turn":current["turn_id"],"account":current["account"],"epoch":epoch}
    row={**row,"phase":"retiring","wait_retirement":True,
         "wait_receipt":{"watch_id":current["watch_id"],"spec_digest":current["spec_digest"],"digest":receipts.digest(event)}}
    _save(root,row)
    return _retire(root,row,runner)


def reconcile(ref,at,*,generation,root=None,runner=subprocess.run,now=None,retire=False):
    """No inference. Recover only exact generation, no ambiguous turn replay."""
    from .observation import observe
    root=Path(root or DEFAULT_STATE)
    at=timestamp(at)
    with _locks(root,ref):
        row=record_for(ref,at,root)
        if row is None and generation==0:
            if retire:
                return _retire_wait(root,ref,at,None,runner)
            from .initial_await import recover
            recover(ref,at,root)
            return {"state":"external_waiting","generation":0}
        if row is None or row.get("generation")!=generation:
            raise ValueError("quota_resume_generation_changed")
        if row["phase"] in ("released","suspended","retryable"):
            if retire and row["phase"] in ("suspended","retryable"):
                return _retire_wait(root,ref,at,row,runner)
            return {"state":row["phase"]}
        if row["phase"] in ("terminal","settled"):
            return _settle(root,row)
        if row["phase"] in ("retiring","retired"):
            return _retire(root,row,runner)
        if observe(ref,at,state_dir=root)["state"] not in ("quota_resume_queued","quota_resume_preflight","quota_resume_uncertain"):
            raise ValueError("quota_resume_state_changed")
        box=coordination.configured(root)
        if box is None or box.config["epoch"]!=row["epoch"]:
            raise ValueError("quota_resume_epoch_changed")
        coordination.verify_acceptance(box,ref,at,_accepted(root,ref,at))
        segment=_segment(root,ref,at,generation)
        if row["phase"]=="queued":
            queued=datetime.fromisoformat(row["queued_at"].replace("Z","+00:00"))
            if (now or datetime.now(timezone.utc))-queued<QUEUE_GRACE or not _absent(ref,at,generation,runner):
                return {"state":"queued"}
            # Revocation wins under the same locks even if a late start arrives.
            if segment.path.exists() or segment.path.is_symlink():
                raise ValueError("quota_resume_unexpected_segment")
        else:
            evidence=segment.read() if segment.path.exists() or segment.path.is_symlink() else None
            if evidence and evidence["phase"]=="process_reaped":
                if segment.classify()["quota_recovery_candidate"]:
                    return _suspend(root,row,segment)
                if row.get("await_intent"):
                    return _suspend_external(root,row,segment)
                # Final output lost, not fabricated. Durable terminal evidence
                # proves only the Codex result, not independent admin effects.
                code=0 if evidence["terminal_status"]=="completed" else 1
                return _settle(root,_terminal_receipt(root,row,segment,code,None))
            if evidence and evidence["phase"]!="prepared":
                if not retire:
                    return {"state":"turn_unconfirmed"}
                _inactive(row,runner)
                row={**row,"phase":"retiring"}
                _save(root,row)
                return _retire(root,row,runner)
            _inactive(row,runner)
        # Exact stopped/no-turn evidence frees capacity only. The repository
        # claim remains reserved and the scheduler cannot replay this attempt.
        stamp=timestamp()
        _save(root,{**row,"phase":"retryable","suspended_at":stamp,"preflight_reconciled_at":stamp})
        return {"state":"retryable"}


def sweep(root=None,*,limit=4):
    """Bounded reconciliation independent of activation; never starts inference."""
    root=Path(root or DEFAULT_STATE)
    from .initial_await import sweep as sweep_initial
    out=sweep_initial(root,limit=limit)
    folder=root/"quota-resumes"
    if not folder.exists() and not folder.is_symlink():
        return out
    _private_directory(folder)
    with background._lock(root/"quota-resume-recovery.lock",nonblocking=True):
        paths=sorted(folder.glob("*.json"))
        if len(paths)>4096:
            raise ValueError("quota_resume_inventory_limit")
        cursor_path=root/"quota-resume-recovery-cursor.json"
        try:
            cursor=background._read(cursor_path)
        except FileNotFoundError:
            cursor={"schema":1,"last":""}
        if type(cursor) is not dict or cursor.get("schema")!=1 or type(cursor.get("last")) is not str:
            raise ValueError("quota_resume_cursor_invalid")
        start=next((i for i,p in enumerate(paths) if p.name>cursor["last"]),0)
        for path in (paths[start:]+paths[:start])[:max(0,min(limit,4))]:
            try:
                row=background._read(path)
                if path!=_path(root,row["issue"],row["at"]):
                    raise ValueError("quota_resume_record_invalid")
                if row.get("generation") is None or row["phase"] in ("released","suspended","retryable"):
                    continue
                result=reconcile(row["issue"],row["at"],generation=row["generation"],root=root)
                out["reconciled" if result["state"] in ("retryable","quota_suspended","external_waiting","finished","codex_failed","interrupted") else "unresolved"].append(row["issue"])
            except (OSError,ValueError,RuntimeError,TypeError,KeyError,subprocess.SubprocessError):
                out["unresolved"].append(path.stem)
            finally:
                background._atomic(cursor_path,{"schema":1,"last":path.name})
    return out


def tick(root=None):
    """Rotate at most four candidates, queue at most one worker per tick."""
    from .quota_suspension import active
    root=Path(root or DEFAULT_STATE)
    from . import scoped_continuation as scoped
    if not enabled() and not any(scoped.permits_suspension(root,r) for r in active(root)):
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
                return schedule(row["issue"],row["at"],root=root,automatic=True)
            except (OSError,ValueError,RuntimeError,TypeError,KeyError):
                continue
            finally:
                background._atomic(cursor_path,{"schema":1,"last":_key(row["issue"],row["at"])})
    return {"state":"idle"}
