"""Unregistered maintenance evidence. No writer, recovery or admission entry point."""

import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from . import capacity
from . import maintenance_boundary as owner_api
from . import release_observation as release
from .release_activation import _unit_snapshot

RECONCILE = ("gway-agent-ops-reconcile.service", "gway-agent-ops-reconcile.timer")
WRITERS = frozenset(
    {
        "direct_install",
        "ansible",
        "publication",
        "activation",
        "rollback",
        "build",
        "prune",
        "quarantine",
        "manager",
        "external_workspace",
    }
)


def require(value, reason):
    if not value:
        raise ValueError(reason)


@dataclass(frozen=True)
class Checkpoint:
    # The owner supervisor must obtain these pins independently of both files.
    boot: str
    generation: str
    high_water: int
    intents_sha256: str
    settlements_sha256: str
    slots: int
    locks: frozenset  # (writer, device, inode)


@dataclass(frozen=True)
class Reading:
    release: release.Sample
    evidence_sha256: str
    slots: int
    reconcile_transitions: tuple
    durable_effects: str = "unknown"
    backup_admitted: bool = False


def evidence_digest(pin):
    """Bind independently approved generation, writer identities and both indexes."""
    fields = [
        pin.boot,
        pin.generation,
        pin.high_water,
        pin.intents_sha256,
        pin.settlements_sha256,
        pin.slots,
        sorted(pin.locks),
    ]
    return sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


def _locked(path, fd):
    st = os.fstat(fd)
    key = owner_api._file_identity(st, os.getuid())
    require(
        path.is_absolute()
        and path.resolve(strict=True) == path
        and release._stamp(path.lstat()) == release._stamp(st),
        "writer-lock-identity",
    )
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        parts = line.split()
        if (
            len(parts) == 9
            and parts[0] == "lock:"
            and parts[7:] == ["0", "EOF"]
            and parts[2:6] == ["FLOCK", "ADVISORY", "WRITE", str(os.getpid())]
        ):
            major, minor, inode = parts[6].split(":")
            if key == (os.makedev(int(major, 16), int(minor, 16)), int(inode)):
                return key
    raise ValueError("writer-lock-lost")


def _index(path, pin, kind, checkpoint, budget):
    require(path.is_absolute() and path.resolve(strict=True) == path, "index-path")
    before = release._stamp(path.lstat())
    data = budget.read(path)
    require(
        sha256(data).hexdigest() == pin and release._stamp(path.lstat()) == before, "index-changed"
    )
    row = json.loads(data)
    require(
        type(row) is dict
        and set(row) == {"generation", "kind", "entries"}
        and row["generation"] == checkpoint.generation
        and row["kind"] == kind
        and json.dumps(row, sort_keys=True, separators=(",", ":")).encode() == data
        and type(row["entries"]) is list
        and len(row["entries"]) == checkpoint.high_water,
        "index-incomplete",
    )
    seen = set()
    for i, entry in enumerate(row["entries"], 1):
        # The fourth field binds the expected final receipt, including cleanup.
        require(
            type(entry) is list
            and len(entry) == 4
            and type(entry[0]) is int
            and entry[0] == i
            and entry[1] in WRITERS
            and all(type(v) is str and release.DIGEST.fullmatch(v) for v in entry[2:])
            and entry[2] not in seen,
            "index-entry",
        )
        seen.add(entry[2])
    return row["entries"], before


def _snapshot(owner, checkpoint, locks, indexes, deadline_ns):
    binding = owner.recheck()
    require(
        binding["canonical_roots"] is True
        and binding["uid"] == os.getuid()
        and Path("/proc/sys/kernel/random/boot_id").read_text().strip() == checkpoint.boot
        and capacity.capacity() == checkpoint.slots,
        "owner-generation",
    )
    identities = frozenset((role, *_locked(*pair)) for role, pair in locks.items())
    require(
        identities == checkpoint.locks and len({item[1:] for item in identities}) == len(locks),
        "writer-coverage",
    )
    internal = owner._identity.fds
    local = frozenset(_locked(path, fd) for path, fd in internal.items())
    require(
        len(local) == binding["held_lock_count"]
        and not local.intersection(item[1:] for item in identities),
        "owner-lock-set",
    )
    root = owner._identity.dispatch_root
    budget = owner_api._ObservationBudget()
    owner_api._check_records(root, budget)
    owner_api._check_orphan_writers(root, budget)
    owner_api._check_workspace_sessions(root, budget)
    owner_api._check_quota_probe(root, budget)
    active = {
        path for path in budget.paths(root, 1024, predicate=lambda p: p.match("execution*.lock"))
    }
    require(
        active == {p for p in internal if p.parent == root and p.match("execution*.lock")},
        "execution-lock-set",
    )
    background = owner._identity.background_root
    tasks = {
        p for p in budget.paths(background, 1024) if p.name not in ("registry.lock", "worker.lock")
    }
    require(
        tasks
        == {
            p.parent for p in internal if p.name == "record.lock" and p.parent.parent == background
        },
        "background-set",
    )
    for task in tasks:
        owner_api._check_background_record(task, budget)
    expected, first = _index(indexes[0], checkpoint.intents_sha256, "intent", checkpoint, budget)
    actual, last = _index(indexes[1], checkpoint.settlements_sha256, "settled", checkpoint, budget)
    require(expected == actual and first[:2] != last[:2], "effects-unsettled")
    require(time.monotonic_ns() < deadline_ns, "observation-expired")
    return binding, local, first, last


@contextmanager
def observe(owner, *, checkpoint, locks, indexes, options, deadline_ns):
    """Retain the canonical dispatch and release contexts and external fences."""
    require(
        type(owner) is owner_api._OwnerProof
        and type(checkpoint) is Checkpoint
        and type(checkpoint.slots) is int
        and 1 <= checkpoint.slots <= 8
        and type(checkpoint.high_water) is int
        and 0 <= checkpoint.high_water <= 4096
        and type(checkpoint.locks) is frozenset
        and all(type(dev) is int and type(ino) is int for _, dev, ino in checkpoint.locks)
        and type(locks) is dict
        and locks.keys() == WRITERS
        and type(indexes) is tuple
        and len(indexes) == 2
        and release.DIGEST.fullmatch(checkpoint.generation)
        and type(deadline_ns) is int
        and 0 < deadline_ns - time.monotonic_ns() <= 30_000_000_000,
        "observation-plan",
    )
    locks = {key: tuple(pair) for key, pair in locks.items()}
    options = dict(options)
    units = dict(options.pop("unit_digests"))
    require(set(units) == set(release.UNITS + RECONCILE), "unit-set")
    options["unit_digests"] = {key: units[key] for key in release.UNITS}
    pid, live = os.getpid(), True

    def guard():
        require(live and pid == os.getpid() and time.monotonic_ns() < deadline_ns, "inactive")
        return _snapshot(owner, checkpoint, locks, indexes, deadline_ns)

    def extra():
        folder = Path.home() / ".config/systemd/user"
        transitions = []
        for name in RECONCILE:
            path = folder / name
            item = _unit_snapshot(path)
            require(item and sha256(item[0]).hexdigest() == units[name], "reconcile-unit")
            transitions.append((release._unit(path, deadline_ns), release._stamp(path.lstat())))
        return tuple(transitions)

    baseline = guard(), extra()
    # No lock may substitute for the independently held native release lock.
    release_lock = (Path.home() / ".local/share/gway-agent-ops" / release.LOCK).lstat()
    require(
        (release_lock.st_dev, release_lock.st_ino)
        not in {(dev, ino) for _, dev, ino in checkpoint.locks},
        "release-lock-alias",
    )
    with release.observe(owner, deadline_ns=deadline_ns, **options) as read:

        def check():
            require(
                (guard(), extra()) == baseline and time.monotonic_ns() < deadline_ns, "owner-drift"
            )

        def sample(challenge):
            nonlocal live
            try:
                check()
                row = read(challenge)
                check()
                return Reading(row, evidence_digest(checkpoint), checkpoint.slots, baseline[1])
            except BaseException:
                live = False
                raise

        try:
            check()
            yield sample
            check()
        finally:
            live = False
