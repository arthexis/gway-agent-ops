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
    journal = Journal(ref, at, root=root)
    binding = journal.confirm(1)
    if (type(row) is not dict or row.get("schema") != 1
            or row.get("issue") != ref or row.get("at") != at
            or row.get("thread_id") != binding["thread_id"]
            or row.get("turn_id") != binding["turn_id"]
            or row.get("account") != binding["account"]
            or row.get("journal_at") != binding["updated_at"]
            or row.get("reason") != "included_usage_exhausted"
            or not journal.classify()["quota_recovery_candidate"]):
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
        if observe(row["issue"], row["at"], state_dir=root)["state"] == "quota_suspended":
            result.append(record_for(row["issue"], row["at"], root))
    return result


def pending_repo(ref, root=None):
    repo = ref.split("#", 1)[0].casefold()
    from .quota_resume import pending_release_repo
    return (pending_release_repo(Path(root or DEFAULT_STATE),ref)
            or any(row["issue"].split("#", 1)[0].casefold() == repo for row in active(root)))


def public_status(root=None):
    return [{"issue": row["issue"], "at": row["at"], "suspended_at": row["suspended_at"],
             "reason": row["reason"], "state": "quota_suspended"}
            for row in active(root)]
