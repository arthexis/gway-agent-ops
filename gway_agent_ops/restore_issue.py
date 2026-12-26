"""Offline recovery of individual frozen issue identities. Never launches work."""
import argparse
import json
import os
from pathlib import Path
import stat

from .dispatch import DEFAULT_STATE, _private_directory, preparation_gate, timestamp
from .reporting import _key, _validate_report, _write
from .unit_effect import append, directory, sync


CUTOFF = "dispatch-cutoff.json"


def initialize(root):
    """Only prepare a new private offline destination. Never reset an installation."""
    directory(root)
    if root == DEFAULT_STATE or any(root.iterdir()):
        raise ValueError("expected an empty offline dispatch directory")
    cutoff = timestamp()
    append(root / CUTOFF, {"cutoff": cutoff})
    return {"format": "agentops-dispatch-cut-v1", "status": "initialized",
            "cutoff": cutoff, "automatic_resume": False}


def incoming_at(at):
    """Only a new public submission can replace a pre-cut request time."""
    from .dispatch import DEFAULT_STATE, timestamp
    if type(at) is not str:
        raise ValueError("invalid_timestamp")
    return timestamp() if predates_cut(DEFAULT_STATE, at) else at


def read_cutoff(root):
    path = root / CUTOFF
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > 128):
        raise ValueError("unsafe dispatch cutoff")
    record = json.loads(path.read_bytes())
    if (type(record) is not dict or set(record) != {"cutoff"}
            or not isinstance(record["cutoff"], str)
            or timestamp(record["cutoff"]) != record["cutoff"]):
        raise ValueError("invalid dispatch cutoff")
    return record["cutoff"]


def predates_cut(root, at):
    cutoff = read_cutoff(root)
    return cutoff is not None and timestamp(at) <= cutoff


def _path(root, ref, at):
    return root / "restored-issues" / (_key(ref.casefold(), at) + ".json")


def recovered(root, ref, at):
    """Even a damaged recovery record must prevent another invocation."""
    if predates_cut(root, at):
        return True
    path = _path(root, ref, at)
    try:
        _private_directory(path.parent, create=False)
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _producer_status(source, ref, at):
    # Read only identity-bound producer reports. Delivery acknowledgments,
    # unit receipts and a missing journal never prove an application result.
    directory(source)
    statuses = set()
    for name in ("local-reports", "outbox"):
        folder = source / name
        try:
            directory(folder)
            path = folder / (_key(ref, at) + ".json")
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 1024 * 1024):
            return "unknown"
        report = _validate_report(json.loads(path.read_bytes()), ref, at)
        statuses.add(report["status"])
    if len(statuses) == 1 and statuses <= {"finished", "codex_failed", "interrupted"}:
        return statuses.pop()
    return "unknown"


def reconcile(root, ref, at, *, producer=None):
    at = timestamp(at)
    path = _path(root, ref, at)
    directory(root)
    with preparation_gate(root):
        _private_directory(path.parent)
        sync(root)
        if not recovered(root, ref, at):
            _write(path, {"issue": ref, "at": at, "automatic_resume": False})
    status = "unknown"
    if producer is not None:
        try:
            if not producer.samefile(root):
                status = _producer_status(producer, ref, at)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            pass
    return {"issue": ref, "at": at, "producer_status": status,
            "automatic_resume": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("issue")
    parser.add_argument("at")
    parser.add_argument("--producer", type=Path)
    args = parser.parse_args()
    print(json.dumps(reconcile(args.root, args.issue, args.at, producer=args.producer)))
