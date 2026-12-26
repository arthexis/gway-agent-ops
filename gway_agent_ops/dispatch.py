"""Bounded, repository-isolated timestamp-addressed dispatch admission.

The caller must validate GitHub trust *before* entering admission, and retain
the context until execution ends. This module never invokes Codex.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

ISSUE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9][0-9]*$")
DEFAULT_STATE = Path.home() / ".local/share/gway-agent-ops/dispatch"


def timestamp(value: str | None = None, *, now: datetime | None = None) -> str:
    """Normalize to UTC; retain microseconds so retries compare consistently."""
    instant = datetime.now(timezone.utc) if value is None else datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("dispatch timestamp requires a timezone")
    instant = instant.astimezone(timezone.utc)
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if instant > current + timedelta(minutes=5):
        raise ValueError("dispatch timestamp is too far in the future")
    return instant.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _private_directory(path: Path, *, create: bool = True) -> None:
    if create:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise ValueError("dispatch path is not a regular directory")
    if info.st_uid != os.getuid() or (info.st_mode & 0o077):
        raise PermissionError("dispatch directory must be owned and private")


class Busy(Exception):
    """Another invocation occupies the requested repository or capacity."""


class Duplicate(Exception):
    """The same issue and timestamp was previously accepted."""


@contextlib.contextmanager
def preparation_gate(state_dir=None):
    """Fence cooperating workspace preparation before dispatch acceptance.

    A direct CLI invocation has no request record yet. Keep its clone/index
    changes inside the existing submission gate; do not accept the work early
    or introduce a second lock namespace. Actual execution still uses the
    normal per-repository admission lock.
    """
    from .background import _lock
    root = Path(state_dir or DEFAULT_STATE)
    _private_directory(root)
    requests = root/"requests"
    _private_directory(requests)
    with _lock(requests/"submission.lock") as fd:
        yield fd


@contextlib.contextmanager
def admission(issue: str, at: str, *, state_dir: Path | None = None, comment_baseline: int | None = None, allow_local: bool = True):
    """Atomically deduplicate and accept under an exclusive one-shot lock.

    A previously accepted key always reports Duplicate, even after restart.
    The lock is retained until the caller leaves this context. No queue.
    """
    if not ISSUE.fullmatch(issue):
        raise ValueError("invalid issue identity")
    if comment_baseline is not None and (type(comment_baseline) is not int or comment_baseline < 0):
        raise ValueError("invalid comment baseline")
    at = timestamp(at)
    directory = Path(state_dir or DEFAULT_STATE)
    _private_directory(directory)
    requests = directory / "requests"
    _private_directory(requests)
    gate_path = requests / "submission.lock"
    if gate_path.is_symlink():
        raise ValueError("unsafe submission lock")
    from .capacity import capacity, issue_mode, locked, repo_lock, same_scope, task_lock, unresolved, writer_record_present
    scoped = issue_mode()
    lock_path = task_lock(directory, issue)
    if lock_path.is_symlink():
        raise ValueError("unsafe lock path")
    gate_fd = os.open(gate_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(gate_fd, fcntl.LOCK_EX)
        from .restore_issue import recovered
        if recovered(directory, issue, at):
            raise Duplicate("restored invocation requires reconciliation")
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except BaseException:
        os.close(gate_fd)
        raise
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("unsafe lock file")
        if locked(directory / "execution.lock"):
            raise Busy("legacy single-slot invocation is still active")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Busy("another invocation is using this repository") from exc
        if scoped and locked(repo_lock(directory, issue)):
            raise Busy("repository-wide writer is active")
        if writer_record_present(directory, issue):
            raise Busy("repository writer reconciliation required")
        from .repository_leases import present as repository_lease_present
        if repository_lease_present(directory, issue):
            raise Busy("repository has an external durable lease")
        # A cancelled or failed reservation must never become accepted later.
        from .observation import observe
        if observe(issue, at, state_dir=directory)["state"] in ("released", "preacceptance_failed"):
            raise Duplicate("request already terminal")
        from .continuation import pending_repo
        from .quota_suspension import pending_repo as quota_pending_repo
        if pending_repo(issue, at, directory, issue_scoped=scoped) or quota_pending_repo(issue, directory, issue_scoped=scoped):
            raise Busy("repository has a suspended continuation")
        active = [row for row in unresolved(directory)
                  if (row[0].casefold(), row[1]) != (issue.casefold(), at)]
        if len(active) >= capacity():
            raise Busy("node execution capacity is full")
        if any(same_scope(row[0], issue, issue_scoped=scoped)
               for row in active):
            raise Busy("another invocation is using this repository")
        log = directory / "accepted.jsonl"
        if log.is_symlink():
            raise ValueError("unsafe dispatch journal")
        fd = os.open(log, os.O_CREAT | os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise PermissionError("unsafe dispatch journal")
            with os.fdopen(fd, "r+", encoding="utf-8") as handle:
                from .observation import observe
                terminal = {"finished", "codex_failed", "interrupted", "released", "yielded"}
                for line in handle:
                    row = json.loads(line)
                    if row["issue"].casefold() == issue.casefold() and row["at"] == at:
                        raise Duplicate("this issue and timestamp were already accepted")
                    if (observe(row["issue"], row["at"], state_dir=directory)["state"]
                            not in terminal
                            and same_scope(row["issue"], issue, issue_scoped=scoped)):
                        raise Busy("a previously accepted invocation is unresolved in this repository")
                from .coordination import reserve_admission
                from .reporting import _key
                marker = requests / (_key(issue, at) + ".json")
                claim = reserve_admission(issue, at, marker=marker, allow_local=allow_local)
                record = {"issue": issue, "at": at, "accepted_at": timestamp()}
                if claim is not None:
                    record["coordination_claim"] = claim
                elif allow_local:
                    from .coordination import configured, local_invocation, require
                    destination = configured(directory)
                    if destination is not None:
                        require(local_invocation(destination, issue, at))
                        record["local_destination"] = {"node": destination.node,
                                                       "epoch": destination.config["epoch"]}
                # A direct CLI worker may have a dedicated, identity-bound
                # systemd service. Capture provenance before accepting work.
                # Interactive/legacy CLI calls keep the existing fail-closed
                # semantics: they have no independently verifiable supervisor.
                from .direct_recovery import direct_supervision
                supervisor = direct_supervision(issue, at)
                if supervisor is not None:
                    record["direct_supervisor"] = supervisor
                if comment_baseline is not None:
                    record["comment_baseline"] = comment_baseline
                handle.write(json.dumps(record, separators=(",", ":")) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            # fdopen owns the descriptor once entered; close only if it was
            # rejected before ownership transferred.
            raise
        fcntl.flock(gate_fd, fcntl.LOCK_UN)
        try:
            from .activity_feed import publish
            publish(issue, at, "accepted")
        except Exception:
            pass
        yield record
        # A context exit alone is not terminal evidence. In particular an
        # audit timeout records codex_failed with no observed return code.
        if claim is not None:
            try:
                terminal = observe(issue, at, state_dir=directory)
                if terminal.get("state") in ("finished", "codex_failed", "yielded") and type(terminal.get("exit_code")) is int:
                    from .coordination import release_if_configured
                    release_if_configured(issue, at, claim, root=directory)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                # Preserve the claim on every uncertain path.
                pass
    finally:
        os.close(descriptor)
        os.close(gate_fd)
