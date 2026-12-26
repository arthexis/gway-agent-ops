"""Durable P3.2 local suspension; no automatic resumption or claim release."""
from pathlib import Path
import hashlib

from . import background
from .app_server_journal import Journal
from .app_server_transport import Unconfirmed
from .dispatch import DEFAULT_STATE, _private_directory, timestamp
from .reporting import _key


def _folder(root):
    return Path(root or DEFAULT_STATE) / "quota-suspensions"


def record_for(ref, at, root=None):
    folder = _folder(root)
    if folder.is_symlink():
        raise ValueError("unsafe_quota_suspensions")
    path = folder / (_key(ref, at) + ".json")
    if not path.exists() and not path.is_symlink():
        return None
    _private_directory(folder)
    row = background._read(path)
    if type(row) is not dict:
        raise ValueError("invalid_quota_suspension")
    journal = Journal(ref, at, root=root)
    external = row.get("reason") == "external_receipt"
    binding = journal.confirm(0 if external else 1)
    if (type(row) is not dict or row.get("schema") != 1
            or row.get("issue") != ref or row.get("at") != at
            or row.get("thread_id") != binding["thread_id"]
            or row.get("turn_id") != binding["turn_id"]
            or row.get("account") != binding["account"]
            or row.get("journal_at") != binding["updated_at"]
            or row.get("reason") not in ("included_usage_exhausted","external_receipt")
            or (external and (binding.get("interrupt") is not None or not background.ID.fullmatch(row.get("watch_id",""))
                              or not background.SHA.fullmatch(row.get("spec_digest",""))))
            or (not external and not journal.classify()["quota_recovery_candidate"])):
        raise ValueError("invalid_quota_suspension")
    timestamp(row["suspended_at"])
    from .quota_resume import latest_suspension
    return latest_suspension(Path(root or DEFAULT_STATE),row)


def persist(journal):
    """Called while executor retains accepted repository lock, after cleanup."""
    from .observation import observe
    folder = journal.folder.parent / "quota-suspensions"
    root = folder.parent
    try:
        binding = journal.confirm(1)
        if not journal.classify()["quota_recovery_candidate"]:
            raise Unconfirmed("quota_suspension_ineligible")
        _private_directory(folder)
        path = folder / (_key(journal.ref, journal.at) + ".json")
        with background._lock(folder / "suspension.lock"):
            prior = record_for(journal.ref, journal.at, root)
            if prior is not None:
                return prior
            if observe(journal.ref, journal.at, state_dir=root)["state"] != "accepted":
                raise Unconfirmed("quota_suspension_dispatch_unconfirmed")
            row = {"schema": 1, "issue": journal.ref, "at": journal.at,
                   "thread_id": binding["thread_id"], "turn_id": binding["turn_id"],
                   "account": binding["account"], "journal_at": binding["updated_at"],
                   "reason": "included_usage_exhausted", "suspended_at": timestamp()}
            background._atomic(path, row)
            return row
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise Unconfirmed("quota_suspension_unconfirmed") from None


def persist_external(journal,watch_id,token):
    """Only after the exact successful, reaped App Server yield boundary."""
    from . import external_receipts as receipts, quota_resume
    if not receipts.enabled() or not quota_resume.enabled():
        raise Unconfirmed("external_await_disabled")
    spec_digest=receipts.verify_intent(watch_id,token,journal.ref.split("#",1)[0],root=journal.folder.parent)
    return publish_external(journal,watch_id,spec_digest)


def publish_external(journal,watch_id,spec_digest,*,expected_epoch=None):
    from . import quota_resume
    from .observation import observe
    from .workspace_parking import binding as workspace_binding
    root=journal.folder.parent
    result=journal.confirm(0)
    if (result.get("interrupt") is not None
            or observe(journal.ref,journal.at,state_dir=root)["state"] not in ("accepted","quota_resume_uncertain")):
        raise Unconfirmed("external_await_boundary_unverified")
    accepted=quota_resume._accepted(root,journal.ref,journal.at)
    box=quota_resume.coordination.configured(root)
    from . import scoped_continuation as scoped
    scope=scoped.journal_scope(journal,box,settlement=True) if box is not None else None
    if box is None or (box.config.get("quota_probe_coordination") is not True and scope is None):
        raise Unconfirmed("external_await_coordination_unavailable")
    if scope is not None:
        from .external_receipts import _load
        watch=_load(root,watch_id)
        scoped.validate_watch(scope,watch_id,watch["spec"])
        if watch["spec_digest"]!=spec_digest:
            raise Unconfirmed("scoped_watch_identity_changed")
    if expected_epoch is not None and box.config["epoch"]!=expected_epoch:
        raise Unconfirmed("external_await_epoch_changed")
    quota_resume.coordination.verify_acceptance(box,journal.ref,journal.at,accepted)
    bound=workspace_binding(journal.ref,journal.at,root)
    if bound is None:
        raise Unconfirmed("external_await_workspace_unbound")
    quota_resume._workspace(journal.ref,result,bound)
    folder=_folder(root)
    _private_directory(folder)
    path=folder/(_key(journal.ref,journal.at)+".json")
    with background._lock(folder/"suspension.lock"):
        if path.exists() or path.is_symlink():
            raise Unconfirmed("external_await_duplicate")
        row={"schema":1,"issue":journal.ref,"at":journal.at,
             "thread_id":result["thread_id"],"turn_id":result["turn_id"],"account":result["account"],
             "journal_at":result["updated_at"],"reason":"external_receipt","suspended_at":timestamp(),
             "watch_id":watch_id,"spec_digest":spec_digest,"epoch":box.config["epoch"]}
        background._atomic(path,row)
    return row


def active(root=None):
    """Observe only unresolved suspensions; old released identities cannot revive."""
    from .observation import observe
    folder = _folder(root)
    if not folder.exists() and not folder.is_symlink():
        return []
    _private_directory(folder)
    result = []
    for path in sorted(folder.glob("*.json")):
        row = background._read(path)
        if path.name != _key(row["issue"], row["at"]) + ".json":
            raise ValueError("invalid_quota_suspension")
        if observe(row["issue"], row["at"], state_dir=root)["state"] in ("quota_suspended","external_waiting"):
            result.append(record_for(row["issue"], row["at"], root))
    return result


def pending_repo(ref, root=None, *, issue_scoped=False):
    from .capacity import same_scope
    from .quota_resume import pending_release_repo
    return (pending_release_repo(Path(root or DEFAULT_STATE),ref,issue_scoped=issue_scoped)
            or any(same_scope(row["issue"], ref, issue_scoped=issue_scoped) for row in active(root)))


def public_status(root=None):
    return [{"issue": row["issue"], "at": row["at"], "suspended_at": row["suspended_at"],
             "reason": row["reason"], "state": "external_waiting" if row["reason"]=="external_receipt" else "quota_suspended"}
            for row in active(root)]
