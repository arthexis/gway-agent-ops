"""One administrator-authorized synthetic managed invocation."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import socket

from . import background as b, coordination as c, continuation
from .background_compute import approved_file, digest
from .dispatch import DEFAULT_STATE, ISSUE, timestamp, _private_directory
from .reporting import _key

CONFIG = Path("/etc/gway-agent-ops/managed-continuation-scope.json")
FIELDS = {"schema", "node", "issue", "at", "epoch", "workspace", "codex_home",
          "account", "policy", "task_id", "watch_id", "approval_sha256",
          "probe_nonce", "expires_at"}


def pin_path(root, ref, at):
    return Path(root or DEFAULT_STATE)/"scoped-continuations"/(_key(ref,at)+".json")


def config():
    try:
        row=approved_file(CONFIG)
    except FileNotFoundError:
        return None
    return validate_config(row)


def validate_config(row, *, historical=False):
    if (type(row) is not dict or set(row)!=FIELDS or type(row["schema"]) is not int
            or row["schema"]!=1 or (not historical and row["node"]!=socket.gethostname())
            or row["node"]!="gway-001" or not c.matches(ISSUE,row["issue"])
            or row["at"]!=timestamp(row["at"])
            or not c.matches(c.TOKEN,row["epoch"])
            or not all(c.matches(c.HEX,row[k]) for k in
                       ("account","policy","approval_sha256","probe_nonce"))
            or not all(c.matches(c.TOKEN,row[k]) for k in ("task_id","watch_id"))
            or row["task_id"]==row["watch_id"]):
        raise ValueError("scoped_continuation_invalid")
    for key in ("workspace","codex_home"):
        if type(row[key]) is not str or not Path(row[key]).is_absolute() or (not historical and str(Path(row[key]).resolve())!=row[key]):
            raise ValueError("scoped_continuation_path_invalid")
    expiry=datetime.fromisoformat(row["expires_at"].replace("Z","+00:00"))
    start=datetime.fromisoformat(row["at"].replace("Z","+00:00"))
    if expiry.tzinfo is None or expiry.utcoffset()!=timedelta(0) or not start<expiry<=start+timedelta(hours=24):
        raise ValueError("scoped_continuation_expiry_invalid")
    return row


def candidate(root, ref, at):
    path=pin_path(root,ref,at)
    pinned=path.exists() or path.is_symlink()
    marker=Path(root or DEFAULT_STATE)/"requests"/(_key(ref,at)+".json")
    submitted=None
    if marker.exists() or marker.is_symlink():
        submitted=b._read(marker).get("scoped_continuation_digest")
        if submitted is not None and not c.matches(c.HEX,submitted):
            raise ValueError("scoped_submission_invalid")
    try:
        raw=approved_file(CONFIG)
    except FileNotFoundError:
        raw=None
    if not pinned and submitted is None and (type(raw) is not dict or (raw.get("issue"),raw.get("at"))!=(ref,at)):
        return None
    row=validate_config(raw) if raw is not None else None
    if row is None or (row["issue"],row["at"])!=(ref,at):
        if pinned or submitted is not None:
            raise ValueError("scoped_continuation_revoked")
        return None
    if submitted is not None and digest(row)!=submitted:
        raise ValueError("scoped_submission_changed")
    if not continuation.enabled():
        raise ValueError("scoped_continuation_disabled")
    if datetime.now(timezone.utc)>=datetime.fromisoformat(row["expires_at"].replace("Z","+00:00")):
        raise ValueError("scoped_continuation_expired")
    if pinned:
        _private_directory(path.parent)
        if historical_scope(root,ref,at)!=row:
            raise ValueError("scoped_continuation_changed")
    return row


def check(row, *, workspace, codex_home, account, policy, epoch):
    if (str(Path(workspace).resolve()),str(Path(codex_home).resolve()),account,policy,epoch)!=(
            row["workspace"],row["codex_home"],row["account"],row["policy"],row["epoch"]):
        raise ValueError("scoped_continuation_identity_changed")


def bind(root, ref, at, row):
    path=pin_path(root,ref,at)
    _private_directory(path.parent)
    with b._lock(path.parent/"scope.lock"):
        if path.exists() or path.is_symlink() or candidate(root,ref,at)!=row:
            raise ValueError("scoped_continuation_already_bound")
        b._atomic(path,{"schema":1,"digest":digest(row),"scope":row})


def bound(root,ref,at):
    path=pin_path(root,ref,at)
    if not path.exists() and not path.is_symlink():
        return None
    return candidate(root,ref,at)


def historical_scope(root,ref,at):
    """Evidence only: never grants execution after expiry/revocation."""
    path=pin_path(root,ref,at)
    if not path.exists() and not path.is_symlink():
        return None
    _private_directory(path.parent)
    pin=b._read(path)
    if (type(pin) is not dict or set(pin)!={"schema","digest","scope"} or pin["schema"]!=1
            or pin["digest"]!=digest(pin["scope"])):
        raise ValueError("scoped_continuation_pin_invalid")
    row=validate_config(pin["scope"],historical=True)
    if (row["issue"],row["at"])!=(ref,at):
        raise ValueError("scoped_continuation_pin_invalid")
    return row


def journal_scope(journal,box,*,settlement=False):
    load=historical_scope if settlement else bound
    row=load(journal.folder.parent,journal.ref,journal.at)
    if row is not None:
        if not settlement and box.config.get("quota_probe_coordination") is True:
            raise ValueError("scoped_continuation_global_gate_conflict")
        data=journal.read()
        check(row,workspace=data["workspace"],codex_home=data["codex_home"],
              account=data["account"],policy=data["policy"],epoch=box.config["epoch"])
    return row


def watch_scope(root, watch_id, spec, token):
    """No bearer supplied by an agent grants scope; match durable armed intent."""
    from . import initial_await, external_receipts
    row=config()
    if row is None or row["watch_id"]!=watch_id:
        return None
    ref,at=row["issue"],row["at"]
    if bound(root,ref,at)!=row:
        raise ValueError("scoped_watch_not_bound")
    intent=initial_await.read(Path(root or DEFAULT_STATE),ref,at)
    if (intent is None or intent["phase"]!="armed" or intent["epoch"]!=row["epoch"]
            or intent["context_digest"]!=external_receipts.digest(token)):
        raise ValueError("scoped_watch_context_invalid")
    validate_watch(row,watch_id,spec)
    return row


def validate_watch(row, watch_id, spec):
    if (watch_id!=row["watch_id"] or spec.get("kind")!="background"
            or spec.get("repository")!=row["issue"].split("#",1)[0].casefold()
            or spec.get("task_id")!=row["task_id"]):
        raise ValueError("scoped_watch_identity_changed")
    from .background_compute import verify_receipt
    task=b._read(b._task_dir(row["task_id"])/"record.json")
    if (task.get("operation")!="compute" or task.get("sha256")!=row["approval_sha256"]
            or task.get("compute_repository")!=spec["repository"]):
        raise ValueError("scoped_compute_identity_changed")
    verify_receipt(task,row["task_id"])
    if "task_digest" in spec and task["digest"]!=spec["task_digest"]:
        raise ValueError("scoped_compute_identity_changed")


def suspension_scope(root, suspended):
    from . import external_receipts
    from .app_server_journal import Journal
    row=bound(root,suspended["issue"],suspended["at"])
    if row is None:
        return None
    if (suspended["reason"]!="external_receipt" or suspended.get("generation",0)!=0
            or suspended["watch_id"]!=row["watch_id"] or suspended["account"]!=row["account"]):
        raise ValueError("scoped_continuation_single_resume")
    box=c.configured(root)
    if box is None or box.config.get("quota_probe_coordination") is True:
        raise ValueError("scoped_coordination_unavailable")
    journal_scope(Journal(row["issue"],row["at"],root=root),box)
    watch=external_receipts._load(root,row["watch_id"])
    validate_watch(row,row["watch_id"],watch["spec"])
    if watch["spec_digest"]!=suspended["spec_digest"]:
        raise ValueError("scoped_watch_identity_changed")
    from .quota_resume import _accepted
    box.verify(row["issue"],row["at"],_accepted(Path(root or DEFAULT_STATE),row["issue"],row["at"])["coordination_claim"])
    return row


def demand(root):
    from .quota_suspension import active
    from .external_receipts import receipt
    for suspended in active(root):
        try:
            row=suspension_scope(root,suspended)
            if row is not None and receipt(row["watch_id"],suspended["spec_digest"],root=root) is not None:
                return row
        except (OSError,ValueError,TypeError,KeyError,RuntimeError):
            continue
    return None


def permits_suspension(root, suspended):
    try:
        return suspension_scope(root,suspended) is not None
    except (OSError,ValueError,TypeError,KeyError,RuntimeError):
        return False


def instruction(row):
    return ("\nThis invocation authorizes only the reviewed synthetic compute recipe. "
            "Use exactly task ID "+row["task_id"]+" and approval digest "+row["approval_sha256"]+
            ". Register only agent task await-background "+row["watch_id"]+" "+
            row["issue"].split("#",1)[0].casefold()+" "+row["task_id"]+
            " --json; return exactly its AGENT_OPS_AWAIT marker. Do not poll, retry, "
            "start another agent, ask an operator question, or yield another task.\n")


def live_guard(root,row,runtime):
    """Local runtime, workspace and accepted claim fence; no inference/network."""
    try:
        from .adaptive_budget import context_id
        from .quota_resume import _accepted, _workspace
        from .workspace_parking import binding
        from .app_server_journal import Journal
        root=Path(root or DEFAULT_STATE)
        ref,at=row["issue"],row["at"]
        if bound(root,ref,at)!=row:
            return False
        box=c.configured(root)
        if box is None or box.config.get("quota_probe_coordination") is True:
            return False
        ctx=runtime()
        if not ctx["authentication_available"]:
            return False
        check(row,workspace=row["workspace"],codex_home=ctx["codex_home"],
              account=context_id(runtime=lambda:ctx),policy=row["policy"],epoch=box.config["epoch"])
        evidence=Journal(ref,at,root=root).read()
        parked=binding(ref,at,root)
        if parked is None:
            return False
        _workspace(ref,evidence,parked)
        box.verify(ref,at,_accepted(root,ref,at)["coordination_claim"])
        return True
    except (OSError,ValueError,TypeError,KeyError,RuntimeError):
        return False


def quota_retirement_evidence(root,ref,at,generation):
    """Explicit evidence-only retirement of a non-resumable quota terminal."""
    from .app_server_journal import Journal
    from . import background_compute as compute, quota_resume
    row=historical_scope(root,ref,at)
    if row is None or generation not in (0,1):
        raise ValueError("scoped_retirement_missing_or_generation")
    journal=Journal(ref,at,root=root) if generation==0 else quota_resume._segment(root,ref,at,generation)
    result=journal.confirm(1)
    if (not journal.classify()["quota_recovery_candidate"]
            or any(result[k]!=row[k] for k in ("account","workspace","codex_home","policy"))):
        raise ValueError("scoped_retirement_terminal_unverified")
    # This path is for the isolated one-recipe acceptance only. No fresh
    # compute admission while its approval is still installed.
    if any(p.exists() or p.is_symlink() for p in (compute.COMPUTE_POLICY,compute.APPROVALS)):
        raise ValueError("scoped_retirement_compute_authority_present")
    directory=b._root()
    with b._lock(directory/"registry.lock"):
        path=directory/row["task_id"]
        if path.exists() or path.is_symlink():
            task=b._read(b._task_dir(row["task_id"])/"record.json")
            validate_watch(row,row["watch_id"],{"kind":"background","repository":ref.split("#",1)[0].casefold(),"task_id":row["task_id"]})
            if task["state"] not in b.TERMINAL:
                raise ValueError("scoped_retirement_compute_pending")
            proof=task["compute_receipt_sha256"]
        else:
            if generation:
                raise ValueError("scoped_retirement_compute_missing")
            proof=None
    return {"scope_digest":digest(row),"journal_digest":digest(result),"compute_receipt":proof}
