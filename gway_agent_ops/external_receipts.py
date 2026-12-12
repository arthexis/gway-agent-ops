"""Read-only watches of already accepted deterministic work.

No commands, retries of external operations, arbitrary paths or caller-supplied
terminal results. Private owner-local registry; only sanitized observations
are exposed. Scheduler polling is bounded and never uses inference.
"""
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from . import background, coordination, continuation
from .dispatch import DEFAULT_STATE,_private_directory,timestamp,ISSUE

MARKER=re.compile(r"AGENT_OPS_AWAIT: ([0-9a-f]{32})\Z")
FLAG=Path.home()/".config/gway-agent-ops/external-await.enabled"
MAX_WATCHES=4096
CONCLUSIONS={"success":"succeeded","failure":"failed","cancelled":"cancelled",
             "timed_out":"failed","action_required":"failed","neutral":"failed",
             "skipped":"failed","stale":"failed","startup_failure":"failed"}
TERMINAL=frozenset(("succeeded","failed","cancelled"))


def enabled():
    try:
        background._private_file(FLAG)
        return FLAG.stat().st_size<=16 and FLAG.read_text().strip()=="enabled"
    except (OSError,ValueError,UnicodeError):
        return False


def _root(root):
    return Path(root or DEFAULT_STATE)/"external-watches"


def _id(value):
    if type(value) is not str or not background.ID.fullmatch(value):
        raise ValueError("external_watch_identity_invalid")
    return value


def _spec(spec):
    from .workspace_access import _repo
    if type(spec) is not dict:
        raise ValueError("external_watch_spec_invalid")
    kind=spec.get("kind")
    if kind=="github_actions":
        if (set(spec)!={"kind","repository","run_id","attempt","head_sha"}
                or _repo(spec["repository"])!=spec["repository"]
                or type(spec["run_id"]) is not int or not 1<=spec["run_id"]<2**63
                or type(spec["attempt"]) is not int or not 1<=spec["attempt"]<=10000
                or type(spec["head_sha"]) is not str or not re.fullmatch("[0-9a-f]{40}",spec["head_sha"])):
            raise ValueError("external_watch_spec_invalid")
    elif kind=="background":
        if set(spec)!={"kind","task_id","repository","task_digest"} or _repo(spec["repository"])!=spec["repository"] or not background.SHA.fullmatch(spec["task_digest"]):
            raise ValueError("external_watch_spec_invalid")
        _id(spec["task_id"])
    elif kind in ("ansible","render"):
        from .producer_receipts import validate_spec
        validate_spec(spec)
    else:
        raise ValueError("external_watch_spec_invalid")
    return spec


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def _load(root,watch_id):
    folder=_root(root)
    _private_directory(folder)
    row=background._read(folder/(_id(watch_id)+".json"))
    if (type(row) is not dict or row.get("schema")!=1 or row.get("watch_id")!=watch_id
            or row.get("spec_digest")!=digest(_spec(row["spec"]))
            or not background.SHA.fullmatch(row.get("context_digest",""))
            or row.get("state") not in ("pending",*TERMINAL)):
        raise ValueError("external_watch_record_invalid")
    if row["state"] in TERMINAL:
        receipt=row["receipt"]
        if (type(receipt) is not dict or receipt.get("watch_id")!=watch_id
                or receipt.get("spec_digest")!=row["spec_digest"]
                or receipt.get("state")!=row["state"] or row.get("receipt_digest")!=digest(receipt)):
            raise ValueError("external_watch_receipt_invalid")
        timestamp(receipt["observed_at"])
    return row


def register(watch_id,spec,*,root=None,token=None):
    """Register an already-started job and emit a single safe-boundary marker."""
    token=os.environ.get("GWAY_AGENT_EXTERNAL_AWAIT_CONTEXT","") if token is None else token
    if not background.ID.fullmatch(token):
        raise ValueError("external_watch_context_invalid")
    binding=os.environ.get("GWAY_AGENT_EXTERNAL_AWAIT_CONTEXT")
    if binding!=token:
        raise ValueError("external_await_managed_context_required")
    from . import scoped_continuation as scoped
    if not enabled() and scoped.watch_scope(root,watch_id,spec,token) is None:
        raise ValueError("external_await_disabled")
    if type(spec) is dict and spec.get("kind")=="background" and set(spec)=={"kind","task_id","repository"}:
        task=background._read(background._task_dir(spec["task_id"])/"record.json")
        if task.get("operation") == "compute":
            from .background_compute import verify_receipt
            verify_receipt(task, spec["task_id"])
            if task.get("compute_repository") != spec["repository"]:
                raise ValueError("compute_repository_mismatch")
        spec={**spec,"task_digest":task["digest"]}
    spec=_spec(spec)
    folder=_root(root)
    _private_directory(folder.parent)
    _private_directory(folder)
    path=folder/(_id(watch_id)+".json")
    with background._lock(folder/"registry.lock",nonblocking=True):
        if path.exists() or path.is_symlink():
            row=_load(root,watch_id)
            if row["spec_digest"]!=digest(spec) or row["context_digest"]!=digest(token):
                raise ValueError("external_watch_conflict")
        else:
            if sum(1 for _ in folder.glob("*.json"))>=MAX_WATCHES:
                raise ValueError("external_watch_history_full")
            row={"schema":1,"watch_id":watch_id,"spec":spec,"spec_digest":digest(spec),
                 "context_digest":digest(token),"state":"pending"}
            background._atomic(path,row)
    return {"watch_id":watch_id,"state":row["state"],"yield_marker":"AGENT_OPS_AWAIT: "+watch_id}


def verify_intent(watch_id,token,repository,*,root=None):
    row=_load(root,watch_id)
    if row["context_digest"]!=digest(token) or row["spec"]["repository"]!=repository.casefold():
        raise ValueError("external_watch_binding_changed")
    return row["spec_digest"]


def verify_digest(watch_id,context_digest,repository,spec_digest,*,root=None):
    row=_load(root,watch_id)
    if (row["context_digest"]!=context_digest or row["spec"]["repository"]!=repository.casefold()
            or row["spec_digest"]!=spec_digest):
        raise ValueError("external_watch_binding_changed")


def instruction():
    return ("\nFor already-started external operations only, use agent task await-ci WATCH_ID REPO RUN_ID ATTEMPT HEAD_SHA, "
             "agent task await-background WATCH_ID REPO TASK_ID, agent task await-ansible WATCH_ID REPO APPLICATION REQUEST_ID SHA, "
            "or agent task await-render WATCH_ID REPO JOB_ID MIDI_SHA. For an explicitly approved compute recipe, submit task compute with its pinned approval digest, then use await-background. Return exactly AGENT_OPS_AWAIT marker, stop; do not poll or replay. "
            "Use a new stable 32-hex watch ID for every wait.\n")


def receipt(watch_id,spec_digest,*,root=None):
    row=_load(root,watch_id)
    if row["spec_digest"]!=spec_digest:
        raise ValueError("external_watch_binding_changed")
    return row.get("receipt") if row["state"] in TERMINAL else None


def _github(spec,runner):
    # Exact historical attempt endpoint: a later rerun is not this receipt.
    path=f'repos/{spec["repository"]}/actions/runs/{spec["run_id"]}/attempts/{spec["attempt"]}'
    result=runner(["gh","api","--hostname","github.com",path,"--jq",
        "{id,run_attempt,head_sha,status,conclusion,repository:{full_name:.repository.full_name}}"],
        capture_output=True,text=True,timeout=8,check=False,
        env={k:v for k,v in os.environ.items() if k not in ("GITHUB_TOKEN","GH_TOKEN","GWAY_AGENT_YIELD_CONTEXT","GWAY_AGENT_EXTERNAL_AWAIT_CONTEXT")})
    if result.returncode!=0 or len(result.stdout)>16384:
        return None
    row=json.loads(result.stdout)
    if (type(row) is not dict or row.get("id")!=spec["run_id"]
            or row.get("run_attempt")!=spec["attempt"] or row.get("head_sha")!=spec["head_sha"]
            or row.get("repository",{}).get("full_name","").casefold()!=spec["repository"]):
        raise ValueError("external_github_identity_changed")
    if row.get("status")!="completed" or row.get("conclusion") not in CONCLUSIONS:
        return None
    return {"state":CONCLUSIONS[row["conclusion"]],"conclusion":row["conclusion"],
            "run_id":spec["run_id"],"attempt":spec["attempt"],"head_sha":spec["head_sha"]}


def _background(spec):
    row=background._read(background._task_dir(spec["task_id"])/"record.json")
    if row.get("task_id")!=spec["task_id"] or row.get("digest")!=spec["task_digest"] or row.get("operation") not in ("download","extract","compute"):
        raise ValueError("external_background_identity_changed")
    if row.get("operation") == "compute":
        from .background_compute import verify_receipt
        verify_receipt(row, spec["task_id"])
        if row.get("compute_repository") != spec["repository"]:
            raise ValueError("compute_repository_mismatch")
    if row.get("state") not in TERMINAL:
        return None
    # Do not expose source, target, logs or arbitrary error text.
    result = {"state":row["state"],"task_id":spec["task_id"],"operation":row["operation"]}
    if row["operation"] == "compute":
        result["compute_receipt_sha256"] = row["compute_receipt_sha256"]
        if row["state"] == "succeeded":
            result["output_sha256"] = row["compute_receipt"]["output_sha256"]
    return result


def observe(watch_id,*,root=None,runner=subprocess.run):
    folder=_root(root)
    _private_directory(folder)
    path=folder/(_id(watch_id)+".json")
    with background._lock(folder/"registry.lock",nonblocking=True):
        row=_load(root,watch_id)
        if row["state"] in TERMINAL:
            return row["receipt"]
        spec=row["spec"]
        if spec["kind"]=="github_actions":
            result=_github(spec,runner)
        elif spec["kind"]=="background":
            result=_background(spec)
        else:
            # Protected producers are observed only by the authorized relay.
            # No fallback to reading their private local files.
            return None
        if result is None:
            return None
        event={"watch_id":watch_id,"kind":spec["kind"],"repository":spec["repository"],
               "spec_digest":row["spec_digest"],"observed_at":timestamp(),**result}
        background._atomic(path,{**row,"state":event["state"],"receipt":event,"receipt_digest":digest(event)})
        return event


def sweep(root=None,*,runner=subprocess.run,limit=4):
    """Poll only durably suspended watches; one bounded scan, no launch."""
    from .quota_suspension import active
    folder=_root(root)
    if not folder.exists() and not folder.is_symlink():
        return {"observed":0,"terminal":0}
    from . import scoped_continuation as scoped
    _private_directory(folder)
    out={"observed":0,"terminal":0}
    with background._lock(folder/"sweep.lock",nonblocking=True):
        rows=sorted({r["watch_id"] for r in active(root) if r["reason"]=="external_receipt"
                     and (enabled() or scoped.permits_suspension(root,r))
                     and receipt(r["watch_id"],r["spec_digest"],root=root) is None})
        cursor_path=folder/"cursor"
        try:
            cursor=background._read(cursor_path)
        except FileNotFoundError:
            cursor={"schema":1,"last":""}
        if cursor.get("schema")!=1 or type(cursor.get("last")) is not str:
            raise ValueError("external_watch_cursor_invalid")
        start=next((i for i,v in enumerate(rows) if v>cursor["last"]),0)
        for watch_id in (rows[start:]+rows[:start])[:max(0,min(4,limit))]:
            try:
                out["observed"]+=1
                if observe(watch_id,root=root,runner=runner) is not None:
                    out["terminal"]+=1
            except (OSError,ValueError,RuntimeError,TypeError,KeyError,subprocess.SubprocessError):
                pass
            finally:
                background._atomic(cursor_path,{"schema":1,"last":watch_id})
    return out
