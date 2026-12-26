"""Cooperative local writer access for terminal Codex and Remote commands.

Reuse the exact per-repository dispatch lock, not a new inference slot.
No new remote execution API, no arbitrary shell evaluation, no TTL takeover.
A caller using raw shell/Git without this wrapper is not fenced by it.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys

from . import background, capacity, workspace
from .dispatch import DEFAULT_STATE, _private_directory, timestamp
from .github_issues import REPOSITORY

ACTORS = ("terminal", "remote")


def _repo(repository):
    if (type(repository) is not str or not REPOSITORY.fullmatch(repository)
            or any(part in (".", "..") for part in repository.split("/"))):
        raise ValueError("workspace_repository_invalid")
    return repository.casefold()


def _same_repo(ref, repository):
    return ref.split("#", 1)[0].casefold() == repository


def _available(root, repository):
    from .continuation import pending_repo
    from .quota_suspension import pending_repo as quota_pending
    if capacity.writer_record_present(root, repository):
        raise ValueError("workspace_writer_reconciliation_required")
    if capacity.locked(root / "execution.lock"):
        raise ValueError("workspace_legacy_execution_active")
    if any(_same_repo(ref, repository) for ref, _, _ in capacity.unresolved(root)):
        raise ValueError("workspace_dispatch_reserved")
    probe = repository + "#1"
    if pending_repo(probe, timestamp(), root) or quota_pending(probe, root):
        raise ValueError("workspace_suspended")


@contextmanager
def writer(repository, *, actor, root=None, token=None, checkout=None):
    repository = _repo(repository)
    if actor not in ACTORS:
        raise ValueError("workspace_actor_invalid")
    root = Path(root or DEFAULT_STATE)
    _private_directory(root)
    requests = root / "requests"
    _private_directory(requests)
    lock = capacity.repo_lock(root, repository)
    records = root / "workspace-writers"
    record = records / (lock.stem + ".json")
    # Same ordering as admission/parking. No waiting on a busy repository.
    with background._lock(requests / "submission.lock", nonblocking=True):
        _private_directory(records)
        fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            import fcntl
            background._private_file(lock)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _available(root, repository)
            from .repository_leases import authorize_writer
            authorize_writer(root, repository, token, checkout=checkout)
            from .writer_reconciliation import process_identity
            evidence = {"schema": 1, "repository": repository,
                "actor": actor, "started_at": timestamp(), "pid": os.getpid(),
                "process_identity": process_identity(os.getpid())}
            background._atomic(record, evidence)
        except BaseException:
            os.close(fd)
            raise
    try:
        yield fd
    except BaseException:
        # An interrupted wrapper cannot prove cleanup of its descendants.
        # Preserve the original identity record for owner reconciliation.
        raise
    else:
        # The body has returned; retirement is not a new admission. Wait
        # for the existing gate while retaining our original repository
        # description and durable evidence. Gate holders only *try* the
        # repository flock (nonblocking), so this cannot create a circular
        # wait with cooperating admission/lease/maintenance callers.
        # Then independently lock the same inode after closing our
        # description. An inherited descriptor still blocks retirement.
        with background._lock(requests / "submission.lock"):
            check = os.open(lock, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                original, candidate, named = os.fstat(fd), os.fstat(check), lock.lstat()
                if ((original.st_dev, original.st_ino) != (candidate.st_dev, candidate.st_ino)
                        or (candidate.st_dev, candidate.st_ino) != (named.st_dev, named.st_ino)):
                    raise ValueError("workspace_writer_lock_replaced")
                os.close(fd)
                fd = None
                fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)
                named = lock.lstat()
                if ((candidate.st_dev, candidate.st_ino) != (named.st_dev, named.st_ino)
                        or background._read(record) != evidence):
                    raise ValueError("workspace_writer_evidence_changed")
                record.unlink()
                background._sync_dir(records)
            finally:
                os.close(check)
    finally:
        if fd is not None:
            os.close(fd)


def run(repository, command, *, actor, cwd=None, root=None, runner=subprocess.run, token=None):
    repository = _repo(repository)
    if not command or any(type(arg) is not str or not arg or "\x00" in arg for arg in command):
        raise ValueError("workspace_command_invalid")
    path = Path(cwd or Path.cwd()).resolve(strict=True)
    # Explicit local checkout, never infer a repository from user text.
    workspace._validate(path, repository)
    with writer(repository, actor=actor, root=root, token=token, checkout=path) as fd:
        workspace._validate(path, repository)
        # Keep the descriptor in the immediate child as well as the wrapper.
        # An abrupt wrapper exit must not instantly unlock a live child.
        kwargs = {"cwd": path, "check": False}
        if token is not None or "GWAY_RESERVATION" in os.environ:
            kwargs["env"] = {k: v for k,v in os.environ.items() if k != "GWAY_RESERVATION"}
        # Retain the existing writer context through the last adopted child.
        # A supervisor fault raises inside writer(), preserving durable intent.
        read_fd, write_fd = os.pipe()
        try:
            with os.fdopen(write_fd, "wb") as send:
                supervisor = Path(__file__).resolve().with_name("workspace_supervisor.py")
                argv = [sys.executable, "-IBS", str(supervisor), str(fd), str(send.fileno()), *command]
                kwargs["pass_fds"] = (fd, send.fileno())
                result = runner(argv, **kwargs)
            os.set_blocking(read_fd, False)
            code = os.read(read_fd, 2)
            if result.returncode or len(code) != 1:
                raise RuntimeError("workspace_descendants_unconfirmed")
            return code[0]
        finally:
            os.close(read_fd)


def active(root=None):
    """Sanitized best-effort projection; kernel lock remains authority."""
    root = Path(root or DEFAULT_STATE)
    folder = root / "workspace-writers"
    if not folder.exists() and not folder.is_symlink():
        return []
    _private_directory(folder)
    output = []
    accepted_repos = {ref.split("#", 1)[0].casefold() for ref, _, _ in capacity.unresolved(root)}
    for path in sorted(folder.glob("*.json")):
        try:
            record = background._read(path)
        except FileNotFoundError:
            continue
        repo = _repo(record["repository"])
        lock = capacity.repo_lock(root, repo)
        if (record.get("schema") != 1 or record.get("actor") not in ACTORS
                or path.name != lock.stem + ".json"):
            raise ValueError("workspace_writer_record_invalid")
        if repo not in accepted_repos and capacity.locked(lock):
            output.append({"repository": repo, "actor": record["actor"],
                           "started_at": record["started_at"], "state": "locked"})
    return output
