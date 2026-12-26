"""Offline issue inventory handoff. Never promotes a target or starts a worker."""
import hashlib
import json
import os
import stat

from .dispatch import ISSUE, timestamp
from .reporting import _key
from .restore_issue import _producer_status, reconcile, recovered
from .unit_effect import append, directory

FORMAT = "agentops-issue-inventory-v1"
LIMIT = 16 * 1024 * 1024


def _read(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_size > LIMIT):
        raise ValueError("invalid private evidence")
    return path.read_bytes()


def _identity(ref, at):
    if (not ISSUE.fullmatch(ref) or len(ref) > 512 or not isinstance(at, str)
            or at != timestamp(at)):
        raise ValueError("invalid frozen identity")
    return ref, at


def inventory(root):
    directory(root)
    result = set()
    try:
        ledger = _read(root / "accepted.jsonl")
    except FileNotFoundError:
        ledger = b""
    for line in ledger.splitlines():
        row = json.loads(line)
        result.add(_identity(row["issue"], row["at"]))
    for name in ("requests", "continuations", "quota-resumes", "quota-suspensions",
                 "initial-await-intents", "restored-issues", "local-reports", "outbox", "released"):
        folder = root / name
        try:
            directory(folder)
        except FileNotFoundError:
            continue
        for path in folder.iterdir():
            if path.suffix != ".json":
                continue
            row = json.loads(_read(path))
            ref, at = _identity(row["issue"], row["at"])
            key = _key(ref.casefold() if name == "restored-issues" else ref, at)
            if path.name != key + ".json":
                raise ValueError("unbound issue record")
            result.add((ref, at))
            if name == "continuations":
                result.add(_identity(ref, row["next_at"]))
    if len(result) > 100000:
        raise ValueError("unverified inventory coverage")
    return result


def capture(root, archive):
    directory(archive.parent)
    if archive.is_relative_to(root):
        raise ValueError("inventory must be stored independently")
    rows = inventory(root)
    if not rows:
        raise ValueError("empty inventory")
    payload = {"format": FORMAT, "issues": [
        [ref, at, _producer_status(root, ref, at)] for ref, at in sorted(rows)]}
    if len(json.dumps(payload).encode()) > LIMIT or inventory(root) != rows:
        raise ValueError("unstable or oversized inventory")
    digest = append(archive, payload)
    return dict(status="inventory_captured", sha256=digest, identities=len(rows))


def restore(root, archive, expected):
    # Install non-replay records for visible requests even if the independent
    # inventory is unavailable. An interrupted import is safe to repeat offline.
    local = inventory(root)
    for ref, at in sorted(local):
        reconcile(root, ref, at)
    directory(archive.parent)
    raw = _read(archive)
    if archive.is_relative_to(root) or hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("unverified independent inventory")
    data = json.loads(raw)
    if (type(data) is not dict or set(data) != {"format", "issues"}
            or data["format"] != FORMAT or type(data["issues"]) is not list
            or not 0 < len(data["issues"]) <= 100000):
        raise ValueError("invalid issue inventory")
    rows = {}
    for item in data["issues"]:
        if type(item) is not list or len(item) != 3 or item[2] not in (
                "unknown", "finished", "codex_failed", "interrupted"):
            raise ValueError("invalid producer status")
        rows[_identity(*item[:2])] = item[2]
    if len(rows) != len(data["issues"]) or not local <= rows.keys():
        raise ValueError("incomplete issue inventory")
    for ref, at in sorted(rows.keys() - local):
        reconcile(root, ref, at)
    if (not inventory(root) <= rows.keys()
            or not all(recovered(root, ref, at) for ref, at in rows)):
        raise ValueError("inventory changed during recovery")
    return dict(status="replay_suppressed", sha256=expected, identities=len(rows),
                unknown_reports=sum(value == "unknown" for value in rows.values()),
                automatic_resume=False)


def run(args):
    try:
        if args.operation == "initialize":
            from .restore_issue import initialize
            print(json.dumps(initialize(args.root)))
            return 0
        if args.operation == "capture":
            result = capture(args.root, args.archive)
        else:
            result = restore(args.root, args.archive, args.expected_sha256)
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        print(json.dumps(dict(format=FORMAT, status="unverified", automatic_resume=False)))
        return 1
    print(json.dumps(dict(format=FORMAT, **result)))
    return 0
