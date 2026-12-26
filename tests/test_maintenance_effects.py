"""Linux owner integration with synthetic release, manager and checkpoint authority."""

import fcntl
import importlib.util
import json
import os
import time
import unittest
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from gway_agent_ops import maintenance_effects as effects

spec = importlib.util.spec_from_file_location(
    "fixture_release", Path(__file__).with_name("test_release_observation.py")
)
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)


def prepare(case):
    """Disposable external locks and paired indexes for tests only."""
    folder = case.home / "owner-fixture"
    folder.mkdir(mode=0o700)
    case.locks = {}
    pins = set()
    for role in sorted(effects.WRITERS):
        path = folder / role
        path.touch(mode=0o600)
        stream = path.open("rb")
        case.addCleanup(stream.close)
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        case.locks[role] = path, stream.fileno()
        st = path.stat()
        pins.add((role, st.st_dev, st.st_ino))
    for name in effects.RECONCILE:
        (case.unit_dir / name).write_text(name)
        case.digests[name] = sha256(name.encode()).hexdigest()
    entries = [[1, "rollback", "b" * 64, "c" * 64]]
    case.indexes = (folder / "intent", folder / "settled")
    digests = []
    for path in case.indexes:
        data = json.dumps(
            {"kind": path.name, "generation": "a" * 64, "entries": entries},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        path.write_bytes(data)
        path.chmod(0o600)
        digests.append(sha256(data).hexdigest())
    case.pin = effects.Checkpoint(
        Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "a" * 64,
        1,
        *digests,
        effects.capacity.capacity(),
        frozenset(pins),
    )


@unittest.skipIf(os.getuid() == 0, "non-root installed owner")
class OwnerEffects(unittest.TestCase):
    def setUp(self):
        case = self.case = fixtures.ReleaseObservationTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        prepare(case)

    def scope(self):
        c = self.case
        return effects.observe(
            c.owner,
            checkpoint=c.pin,
            indexes=c.indexes,
            locks=c.locks,
            options=c.options,
            deadline_ns=time.monotonic_ns() + 12_000_000_000,
        )

    def test_no_permission_and_expiry(self):
        with self.scope() as read:
            self.assertFalse(read("1" * 64).backup_admitted)
            self.assertEqual(read("2" * 64).durable_effects, "unknown")
        with self.assertRaises(ValueError):
            read("3" * 64)

    def test_unknown_or_moved_writer(self):
        self.case.locks.pop("direct_install")
        with self.assertRaises(ValueError), self.scope():
            self.fail()

    def test_unlocked_fence(self):
        with self.assertRaisesRegex(ValueError, "lock-lost"), self.scope():
            fcntl.flock(self.case.locks["ansible"][1], fcntl.LOCK_UN)

    def test_lost_dispatch_flock(self):
        with self.assertRaisesRegex(ValueError, "lock-lost"), self.scope():
            identity = self.case.owner._identity
            fcntl.flock(identity.fds[identity.dispatch_root / "quota-probe.lock"], fcntl.LOCK_UN)

    def test_lease_appears(self):
        with self.assertRaisesRegex(ValueError, "lease evidence"), self.scope():
            leases = self.case.root / "dispatch/repository-leases"
            leases.mkdir(mode=0o700, exist_ok=True)
            (leases / "external").touch(mode=0o600)

    def test_partial_settlement_after_restart(self):
        path = self.case.indexes[1]
        path.write_bytes(b"{")
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "index-changed"), self.scope():
                self.fail()
        self.assertEqual(path.read_bytes(), b"{")

    def test_independently_pinned_disagreement(self):
        path = self.case.indexes[1]
        path.write_bytes(path.read_bytes().replace(b"rollback", b"prune"))
        self.case.pin = replace(
            self.case.pin, settlements_sha256=sha256(path.read_bytes()).hexdigest()
        )
        with self.assertRaisesRegex(ValueError, "unsettled"), self.scope():
            self.fail()

    def test_matching_omission(self):
        self.case.pin = replace(self.case.pin, high_water=2)
        with self.assertRaisesRegex(ValueError, "incomplete"), self.scope():
            self.fail()

    def test_capacity(self):
        with (
            self.assertRaisesRegex(ValueError, "owner-generation"),
            patch.object(effects.capacity, "capacity", return_value=self.case.pin.slots + 1),
            self.scope(),
        ):
            self.fail()

    def test_wrong_boot(self):
        self.case.pin = replace(self.case.pin, boot="other")
        with self.assertRaises(ValueError), self.scope():
            self.fail()

    def test_transition(self):
        with self.assertRaisesRegex(ValueError, "transition"), self.scope():
            self.case.fields["Job"] = "19"
