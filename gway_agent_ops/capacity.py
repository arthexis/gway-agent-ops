"""Bounded per-node AgentOps capacity without erasing accepted identities.

Callers serialize admission through requests/submission.lock; this module only
reads immutable request and report evidence. A request still counts until
terminal evidence is durable, regardless of lock ownership or elapsed time.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path

from .observation import display_acceptances, observe
from .submission_states import DEFERRED

TERMINAL = frozenset({"finished", "codex_failed", "interrupted", "released", "preacceptance_failed", "yielded", "quota_suspended", "external_waiting"})


def capacity() -> int:
    """Use a reviewed private host limit or preserve the automatic default."""
    from .environment import configured_worker_slots
    requested = configured_worker_slots()
    return requested if requested is not None else max(1, min(3, (os.cpu_count() or 2) - 1))


def repo_lock(root: Path, issue: str) -> Path:
    """Stable gway-reserve v0.1 compatibility contract; do not rename locks.

    If the independently installed library is present, verify parity and use
    its resource path. Old deployments need no new private-repo dependency.
    """
    repo = issue.split("#", 1)[0].casefold()
    legacy = root / ("execution-repo-" + hashlib.sha256(repo.encode()).hexdigest()[:24] + ".lock")
    try:
        from gway_reserve.core import repo_lock as shared_repo_lock
    except ModuleNotFoundError as exc:
        if exc.name != "gway_reserve":
            raise
        return legacy
    shared = shared_repo_lock(root, repo)
    if shared != legacy:
        raise ValueError("reservation_lock_contract_mismatch")
    return shared


def writer_record_present(root: Path, ref: str) -> bool:
    """Retained writer evidence fences the original repository even if unlocked.

    Callers make admission decisions under the existing submission gate.
    Unknown or malformed entries remain blockers; no cleanup or new lock.
    """
    from .dispatch import _private_directory
    folder = Path(root) / "workspace-writers"
    if not os.path.lexists(folder):
        return False
    _private_directory(folder, create=False)
    record = folder / (repo_lock(Path(root), ref).stem + ".json")
    return os.path.lexists(record)


def issue_mode() -> bool:
    from .coordination import isolated_issue_workspaces
    return isolated_issue_workspaces()


def same_scope(left: str, right: str, *, issue_scoped: bool) -> bool:
    if issue_scoped:
        return left.casefold() == right.casefold()
    return left.split("#", 1)[0].casefold() == right.split("#", 1)[0].casefold()


def task_lock(root: Path, ref: str) -> Path:
    if not issue_mode():
        return repo_lock(root, ref)
    from .coordination import issue_key
    return root / ("execution-issue-" + issue_key(ref) + ".lock")


def locked(path: Path) -> bool:
    """Only the same owner's regular lock files may be inspected."""
    import stat
    if path.is_symlink():
        raise ValueError("unsafe execution lock")
    if not path.exists():
        return False
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        meta = os.fstat(fd)
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
                or meta.st_mode & 0o077):
            raise ValueError("unsafe execution lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
    finally:
        os.close(fd)


def unresolved(root: Path, *, display_snapshot: bool = False) -> list[tuple[str, str, str]]:
    """Deduplicate request + acceptance records; invalid journals fail closed."""
    identities: dict[tuple[str, str], str] = {}
    # Only informational callers opt in. Never reuse mutable pending, suspended,
    # yielded, or unknown state; authoritative admission uses the default path.
    finished = set()
    snapshot = display_acceptances(root) if display_snapshot else None

    def observe_state(ref, at):
        key = (ref, at)
        if display_snapshot and key in finished:
            return "finished"
        options = {"_display_acceptances": snapshot} if snapshot is not None else {}
        result = observe(ref, at, state_dir=root, _include_progress=False, **options)
        state = result["state"]
        if result.get("capacity_state") == "released":
            return None  # capacity only; does not assert execution success
        if display_snapshot and state == "finished" and result.get("execution_terminal") is True:
            finished.add(key)
        return state

    requests = root / "requests"
    if requests.is_symlink() or (requests.exists() and not requests.is_dir()):
        raise ValueError("unsafe requests directory")
    if requests.exists():
        for path in sorted(requests.glob("*.json")):
            if path.is_symlink():
                raise ValueError("unsafe request journal")
            record = json.loads(path.read_text(encoding="utf-8"))
            ref, at = record.get("issue"), record.get("at")
            if not isinstance(ref, str) or not isinstance(at, str):
                raise ValueError("invalid request journal")
            state = observe_state(ref, at)
            if state is not None and state not in TERMINAL and state not in DEFERRED:
                identities[(ref, at)] = state
    journal = root / "accepted.jsonl"
    if journal.is_symlink():
        raise ValueError("unsafe acceptance journal")
    if journal.exists():
        for line in journal.read_text(encoding="utf-8").splitlines():
            record = json.loads(line)
            ref, at = record.get("issue"), record.get("at")
            if not isinstance(ref, str) or not isinstance(at, str):
                raise ValueError("invalid acceptance journal")
            state = observe_state(ref, at)
            if state is not None and state not in TERMINAL and state not in DEFERRED:
                identities[(ref, at)] = state
    return [(ref, at, state) for (ref, at), state in sorted(identities.items())]
