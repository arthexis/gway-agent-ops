"""Fixed internal receipt exchange over the existing trusted relay.

No public MCP method, bearer, principal selection, producer command or path.
The operator-authorized Watchtower relay is the evidence authority.
"""
from pathlib import Path
from . import background, coordination, external_receipts as e
from .dispatch import DEFAULT_STATE,timestamp
from .quota_resume import _accepted,_locks
from .quota_suspension import active


def _bound(root,box,watch_id,spec_digest):
    row=e._load(root,watch_id)
    if row["spec_digest"]!=spec_digest or row["spec"]["kind"] not in ("ansible","render"):
        raise ValueError("federated_receipt_identity_changed")
    matches=[s for s in active(root) if s["reason"]=="external_receipt"
             and s["watch_id"]==watch_id and s["spec_digest"]==spec_digest]
    if len(matches)!=1:
        raise ValueError("federated_receipt_wait_missing")
    suspended=matches[0]
    if suspended.get("epoch")!=box.config["epoch"]:
        raise ValueError("federated_receipt_epoch_changed")
    if suspended["issue"].split("#",1)[0].casefold()!=row["spec"]["repository"]:
        raise ValueError("federated_receipt_repository_changed")
    coordination.verify_acceptance(box,suspended["issue"],suspended["at"],_accepted(root,suspended["issue"],suspended["at"]))
    return row,suspended


def validate_result(spec,result):
    if type(result) is not dict:
        raise ValueError("federated_receipt_invalid")
    if spec["kind"]=="ansible":
        expected={k:spec[k] for k in ("application","request_id","revision")}
        if (set(result)!=set(expected)|{"state","exit_code"} or any(result[k]!=v for k,v in expected.items())
                or result["state"] not in ("succeeded","failed")):
            raise ValueError("federated_receipt_identity_changed")
        code=result["exit_code"]
        if (result["state"]=="succeeded" and (type(code) is not int or code!=0)
                or result["state"]=="failed" and code is not None and (type(code) is not int or code==0)):
            raise ValueError("federated_receipt_exit_invalid")
    else:
        expected={k:spec[k] for k in ("job_id","midi_sha256")}
        if (set(result)!=set(expected)|{"state"} or any(result[k]!=v for k,v in expected.items())
                or result["state"] not in e.TERMINAL):
            raise ValueError("federated_receipt_identity_changed")


def exchange(request,*,root=DEFAULT_STATE):
    root=Path(root)
    op=request.get("operation")
    query=op=="receipt-query"
    if op not in ("receipt-query","receipt-apply") or set(request)!=({"operation","epoch","watch_id","spec_digest"} if query else {"operation","epoch","watch_id","spec_digest","receipt"}):
        raise ValueError("federated_receipt_request_invalid")
    if not e.enabled():
        raise ValueError("external_await_disabled")
    box=coordination.configured(root)
    if box is None or request["epoch"]!=box.config["epoch"]:
        raise ValueError("federated_receipt_epoch_changed")
    watch_id,spec_digest=request["watch_id"],request["spec_digest"]
    base={"epoch":box.config["epoch"],"node":box.node,"watch_id":watch_id,"spec_digest":spec_digest}
    row=e._load(root,watch_id)
    if row["spec_digest"]!=spec_digest or row["spec"]["kind"] not in ("ansible","render"):
        raise ValueError("federated_receipt_identity_changed")
    if row["state"] in e.TERMINAL:
        if not query:
            validate_result(row["spec"],request["receipt"])
            if any(row["receipt"].get(k)!=v for k,v in request["receipt"].items()):
                raise ValueError("federated_receipt_conflict")
        return {**base,"state":"terminal"}
    row,suspended=_bound(root,box,watch_id,spec_digest)
    if query:
        return {**base,"state":"pending","spec":row["spec"]}
    # Lock ordering matches resume/retirement; recheck active exact binding.
    with _locks(root,suspended["issue"]):
        with background._lock(e._root(root)/"registry.lock",nonblocking=True):
            row,suspended=_bound(root,box,watch_id,spec_digest)
            validate_result(row["spec"],request["receipt"])
            if row["state"] in e.TERMINAL:
                if any(row["receipt"].get(k)!=v for k,v in request["receipt"].items()):
                    raise ValueError("federated_receipt_conflict")
            else:
                event={"watch_id":watch_id,"kind":row["spec"]["kind"],"repository":row["spec"]["repository"],
                       "spec_digest":spec_digest,"observed_at":timestamp(),**request["receipt"]}
                background._atomic(e._root(root)/(watch_id+".json"),
                    {**row,"state":event["state"],"receipt":event,"receipt_digest":e.digest(event)})
    return {**base,"state":"terminal"}
