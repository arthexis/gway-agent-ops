"""Identity-bound preservation of newly created managed checkouts.

Call park only after dispatch termination evidence under the admission locks.
Never modify arbitrary legacy checkouts. No stash, reset, clean or deletion.
"""
from contextlib import contextmanager
import ctypes
import hashlib
import os
from pathlib import Path
import stat
import subprocess

from . import background, workspace
from .dispatch import DEFAULT_STATE, ISSUE, _private_directory, timestamp
from .reporting import _key

MARKER = "agentops-created.json"


def _identity(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("workspace_identity_unsafe")
    return [info.st_dev, info.st_ino]


def mark_created(checkout, repository, *, enrolled=False):
    """Called for a fresh unpublished clone only."""
    checkout = Path(checkout)
    background._atomic(checkout / ".git" / MARKER, {
        "schema": 1, "repository": repository.casefold(),
        "identity": _identity(checkout), "git_identity": _identity(checkout / ".git"),
        **({"origin": "enrolled"} if enrolled else {})})


def _provenance(path, repository):
    marker = path / ".git" / MARKER
    if not marker.exists() and not marker.is_symlink():
        return None
    row = background._read(marker)
    expected = {"schema": 1, "repository": repository.casefold(),
                "identity": _identity(path), "git_identity": _identity(path / ".git")}
    if row.get("origin") == "enrolled":
        expected["origin"] = "enrolled"
    if row != expected:
        raise ValueError("workspace_provenance_changed")
    return row


def snapshot(path, repository):
    path = Path(path)
    return {"path": str(path.resolve(strict=True)), "identity": _identity(path),
            "provenance": _provenance(path, repository)}


def _record(ref, at, root):
    return Path(root or DEFAULT_STATE) / "workspace-bindings" / (_key(ref, at) + ".json")


def bind(ref, at, *, checkout, initial, root=None):
    current = snapshot(checkout, ref.split("#", 1)[0])
    if current != initial:
        raise ValueError("workspace_changed_before_execution")
    if current["provenance"] is None:
        return False
    record = _record(ref, at, root)
    _private_directory(record.parent)
    if record.exists() or record.is_symlink():
        raise ValueError("workspace_binding_exists")
    background._atomic(record, {"schema": 1, "issue": ref, "at": at, **current})
    return True


def binding(ref, at, root=None):
    record = _record(ref, at, root)
    if not record.exists() and not record.is_symlink():
        return None
    _private_directory(record.parent)
    row = background._read(record)
    if (type(row) is not dict or row.get("schema") != 1
            or row.get("issue") != ref or row.get("at") != at
            or type(row.get("path")) is not str
            or type(row.get("provenance")) is not dict):
        raise ValueError("workspace_binding_invalid")
    return row


def _configured_root():
    from .environment import load_runtime_environment
    settings = {}
    load_runtime_environment(environ=settings)
    value = settings.get("GWAY_AGENT_WORKSPACE_ROOT")
    if not value:
        raise ValueError("workspace_root_unconfigured")
    path = Path(value)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("workspace_root_unsafe")
    _identity(path)
    if path.stat().st_mode & 0o077:
        raise ValueError("workspace_root_unsafe")
    return path


def _overlaps(value, path):
    if type(value) is not str or not Path(value).is_absolute():
        return False
    other = Path(value)
    return other.is_relative_to(path) or path.is_relative_to(other)


@contextmanager
def no_background_writers(path):
    with background._lock(background._root() / "registry.lock", nonblocking=True):
        for directory in background._root().iterdir():
            if not background.ID.fullmatch(directory.name):
                continue
            _private_directory(directory)
            task = background._read(directory / "record.json")
            if task["state"] not in background.TERMINAL:
                if (_overlaps(task.get("target"), path) or _overlaps(task.get("source"), path)):
                    raise ValueError("workspace_background_active")
        yield


PROCESS_PROBE = Path("/usr/local/libexec/gway-agentops-workspace-probe")


def _protected_process_probe(path):
    """Optional root-installed scanner; never execute a user-owned helper."""
    try:
        for p in (PROCESS_PROBE, *PROCESS_PROBE.parents):
            info = p.lstat()
            if (info.st_uid != 0 or info.st_mode & 0o022
                    or not (stat.S_ISREG(info.st_mode) if p == PROCESS_PROBE else stat.S_ISDIR(info.st_mode))):
                raise ValueError("workspace_process_scan_unavailable")
        result = subprocess.run(["/usr/bin/sudo", "-n", str(PROCESS_PROBE)],
                                input=str(path)+"\n", text=True, capture_output=True,
                                timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("workspace_process_scan_unavailable") from None
    if result.returncode != 0 or result.stdout not in ("clear\n", "active\n"):
        raise ValueError("workspace_process_scan_unavailable")
    if result.stdout == "active\n":
        raise ValueError("workspace_process_active")


def check_processes(path):
    try:
        _check_processes(path)
    except PermissionError:
        # No skipping a same-UID nondumpable process; repeat the entire scan
        # with the protected read-only probe or fail closed.
        _protected_process_probe(path)


def _check_processes(path):
    """Conservative same-UID cwd/fd check, not proof about arbitrary services."""
    count = descriptors = 0
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        count += 1
        if count > 4096:
            raise ValueError("workspace_process_scan_limit")
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            for link in (proc / "cwd", *(proc / "fd").iterdir()):
                descriptors += 1
                if descriptors > 32768:
                    raise ValueError("workspace_process_scan_limit")
                try:
                    target = os.readlink(link)
                except FileNotFoundError:
                    continue
                # Ancestor directory fds alone are not evidence of a writer.
                if target.startswith("/") and Path(target.removesuffix(" (deleted)")).is_relative_to(path):
                    raise ValueError("workspace_process_active")
        except FileNotFoundError:
            continue


def enroll(repository, *, root=None):
    """Explicit owner enrollment of an idle checkout in the configured root.

    Never bind historical dispatches retroactively. Only future executions
    inherit this provenance. No files except the private .git marker change.
    """
    from .workspace_access import writer, _repo
    repository = _repo(repository)
    base = _configured_root()
    with writer(repository, actor="terminal", root=root):
        lock = base / (".workspace-" + hashlib.sha256(repository.encode()).hexdigest() + ".lock")
        with background._lock(lock, nonblocking=True):
            owner, name = repository.split("/")
            parent = workspace._match(base, owner)
            path = workspace._match(parent, name) if parent else None
            if path is None:
                raise ValueError("workspace_missing")
            workspace._validate(path, repository)
            with no_background_writers(path):
                check_processes(path)
                if _provenance(path, repository) is None:
                    mark_created(path, repository, enrolled=True)
                return {"repository": repository, "state": "enrolled"}


def _rename_noreplace(source, target):
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1) != 0:
        raise ValueError("workspace_park_rename_failed")


def park(ref, at, *, root=None):
    """Durable rename intent then preserve the complete checkout by inode."""
    if type(ref) is not str or not ISSUE.fullmatch(ref):
        raise ValueError("workspace_binding_invalid")
    at = timestamp(at)
    row = binding(ref, at, root)
    if row is None:
        raise ValueError("workspace_provenance_missing")
    repo = ref.split("#", 1)[0]
    return park_bound(repo, row, archive_id=_key(ref, at),
                      metadata={"issue": ref, "at": at}, root=root)


def park_bound(repo, row, *, archive_id, metadata, root=None):
    """Trusted caller holds submission and exact repository locks."""
    import re
    if not re.fullmatch(r"[0-9a-f]{64}", archive_id):
        raise ValueError("workspace_archive_id_invalid")
    base = _configured_root()
    path = Path(row["path"])
    parts = path.relative_to(base).parts
    if len(parts) != 2 or "/".join(parts).casefold() != repo.casefold():
        raise ValueError("workspace_binding_changed")
    _identity(path.parent)
    if path.parent.resolve(strict=True) != path.parent:
        raise ValueError("workspace_binding_changed")
    parked = path.parent / (".parked-" + archive_id)
    folder = Path(root or DEFAULT_STATE) / "workspace-parking"
    _private_directory(folder)
    receipt = folder / (archive_id + ".json")
    lock = base / (".workspace-" + hashlib.sha256(repo.casefold().encode()).hexdigest() + ".lock")
    expected = {"schema": 1, **metadata, "path": str(path),
                "parked": str(parked), "identity": row["identity"]}
    bound = {k: row[k] for k in ("path", "identity", "provenance")}
    with background._lock(lock, nonblocking=True):
        with no_background_writers(path):
            if receipt.exists() or receipt.is_symlink():
                intent = background._read(receipt)
                if intent != {**expected, "phase": intent.get("phase")} or intent.get("phase") not in ("prepared", "parked"):
                    raise ValueError("workspace_park_receipt_invalid")
            else:
                if parked.exists() or parked.is_symlink():
                    raise ValueError("workspace_park_collision")
                if snapshot(path, repo) != bound:
                    raise ValueError("workspace_binding_changed")
                workspace._validate(path, repo)
                check_processes(path)
                intent = {**expected, "phase": "prepared"}
                background._atomic(receipt, intent)
            if parked.exists() or parked.is_symlink():
                if (_identity(parked) != row["identity"]
                        or _provenance(parked, repo) != row["provenance"]):
                    raise ValueError("workspace_park_collision")
                if path.exists() and _identity(path) == row["identity"]:
                    raise ValueError("workspace_park_ambiguous")
            else:
                if intent["phase"] != "prepared":
                    raise ValueError("workspace_park_missing")
                if snapshot(path, repo) != bound:
                    raise ValueError("workspace_binding_changed")
                check_processes(path)
                _rename_noreplace(path, parked)
            background._sync_dir(path.parent)
            if intent["phase"] != "parked":
                background._atomic(receipt, {**expected, "phase": "parked"})
    return {"state": "workspace_parked", "archive": parked.name}
