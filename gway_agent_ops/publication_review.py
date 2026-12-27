"""AgentOps owner readback for the current publication only. No cleanup authority."""
from dataclasses import dataclass
from hashlib import sha256
import json
import os
import re

from . import maintenance_boundary, release_effect as effect
from .release_policy import SHA, owner_directory, private_file
from .release_state import LOCK


@dataclass(frozen=True)
class PublicationReview:
    # Supplied by the independent reviewer, never enrolled by the observer.
    journal_sha256: str
    # Relative path, device, inode, mtime_ns and ctime_ns of retained roots.
    retained: tuple


def retained_root(root, path):
    info = owner_directory(path)
    return (str(path.relative_to(root)), info.st_dev, info.st_ino,
            info.st_mtime_ns, info.st_ctime_ns)


def _canonical(row):
    return json.dumps(row, sort_keys=True, separators=(",", ":")).encode()


def verify(root, review, retained, current, previous, budget):
    """Called inside observe's continuous lock and owner/lease boundary."""
    if (type(review) is not PublicationReview or tuple(sorted(retained)) != review.retained
            or not re.fullmatch("[0-9a-f]{64}", review.journal_sha256)):
        raise ValueError("independent publication review mismatch")
    sequence = root / ".release-events-v1"
    receipt = root / effect.RETURNED
    if private_file(sequence).st_size > 4194304 or private_file(receipt).st_size > 65536:
        raise ValueError("oversized release evidence")
    raw = maintenance_boundary._read(sequence, budget)
    lines = raw.splitlines(keepends=True)
    if not (0 < len(lines) <= 8192 and len(lines) % 2 == 0
            and sha256(raw).hexdigest() == review.journal_sha256):
        raise ValueError("unverified release sequence")
    lock = private_file(root / LOCK)
    identity = [lock.st_dev, lock.st_ino]
    chain = sha256()
    generation = None
    for seq, line in enumerate(lines, 1):
        row = json.loads(line)
        if seq == 1:
            generation = row["generation"]
        if not (line == _canonical(row) + b"\n"
                and set(row) == {"generation", "seq", "previous", "kind", "uid", "lock",
                                 "resource", "operation", "targets", "node", "boot"}
                and re.fullmatch("[a-f0-9]{64}", generation) and row["generation"] == generation
                and re.fullmatch("[a-f0-9-]{36}", row["boot"])
                and type(row["uid"]) is int and type(row["seq"]) is int
                and type(row["lock"]) is list and all(type(n) is int for n in row["lock"])
                and row["uid"] == os.getuid() and row["node"] == os.uname().nodename
                and row["resource"] == root.name and row["lock"] == identity
                and row["operation"] in ("install", "publish", "prune", "reconcile")
                and type(row["targets"]) is list and all(SHA.fullmatch(t) for t in row["targets"])
                and row.pop("seq") == seq and row.pop("previous") == chain.hexdigest()
                and row.pop("kind") == ("intent" if seq % 2 else "returned")):
            raise ValueError("invalid publication event")
        if seq % 2:
            intent = row
        elif row != intent:
            raise ValueError("unpaired publication event")
        chain.update(line)
    data = maintenance_boundary._read(receipt, budget)
    result = json.loads(data)
    if not (data == _canonical(result) and type(result["schema"]) is int and result.pop("schema") == 1
            and re.fullmatch("[a-f0-9]{32}", result.pop("nonce"))
            and all(type(n) is int for n in result["lock"])
            and result == {key: row[key] for key in ("operation", "targets", "boot", "lock")}
            and re.fullmatch("[a-f0-9-]{36}", result["boot"])):
        raise ValueError("release return mismatch")
    op, targets = result["operation"], result["targets"]
    if op == "prune":
        if any(os.path.lexists(root / "releases" / sha) for sha in targets):
            raise ValueError("unresolved prune")
    elif op == "publish":
        if len(targets) != 2 or targets[0] != current:
            raise ValueError("unexpected publication")
    elif targets != ([current] if op == "install" else [current, previous]):
        raise ValueError("unexpected active release")
    return sha256(data).hexdigest()
