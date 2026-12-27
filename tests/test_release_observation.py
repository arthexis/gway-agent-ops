"""Real local flocks, synthetic releases and a simulated user manager only."""
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from subprocess import run as REAL_RUN
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import patch

from gway_agent_ops import background, coordination, dispatch, maintenance_boundary as boundary
from gway_agent_ops import release_observation as observer, release_reconcile as repair
from gway_agent_ops import release_build as build, release_state as state, release_retention


@unittest.skipIf(os.getuid() == 0, "requires a non-root owner")
class ReleaseObservationTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        home = self.home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        root = self.root = home / ".local/share/gway-agent-ops"
        d, b = root / "dispatch", root / "background"
        for path in (d, b, d / "requests"):
            path.mkdir(mode=0o700, parents=True)
        for lock in (d/"requests/submission.lock", b/"registry.lock", b/"worker.lock", root/state.LOCK):
            lock.touch(mode=0o600)
        uid = os.getuid()
        account = SimpleNamespace(pw_uid=uid, pw_dir=str(home))
        for obj, attr, value in ((boundary.pwd, "getpwuid", account), (Path, "home", home),
                                 (coordination, "load_config", None)):
            stack.enter_context(patch.object(obj, attr, return_value=value))
        stack.enter_context(patch.object(dispatch, "DEFAULT_STATE", d))
        stack.enter_context(patch.object(background, "STATE", b))
        self.owner = stack.enter_context(boundary.held_owner_boundary(d, b, expected_uid=uid))
        self.revision, self.previous = "a"*40, "b"*40
        records = []
        for role, sha in (("previous", self.previous), ("current", self.revision)):
            target = root/"releases"/sha
            (target/"bin").mkdir(parents=True)
            for name in ("agent", "agent-mcp"):
                exe = target/"bin"/name
                exe.write_text("fixture")
                exe.chmod(0o700)
            identity = repair.identity(target)
            build._record_complete(target, identity)
            records.append({"sha": sha, "identity": identity})
            (root/role).symlink_to(target)
        state.write_history(root, records)
        self.current = target
        (home/".local/bin").mkdir()
        (home/".local/bin/agent").symlink_to(target/"bin/agent")
        manifest = json.dumps(repair.provider_fields(root/"current", self.revision)).encode()
        stack.enter_context(patch.object(repair, "trusted_manifest", return_value=manifest))
        self.unit_dir = home/".config/systemd/user"
        self.unit_dir.mkdir(parents=True)
        self.digests = {}
        for name in observer.UNITS:
            (self.unit_dir/name).write_text(name)
            self.digests[name] = sha256(name.encode()).hexdigest()
        self.options = dict(revision=self.revision, previous=self.previous,
                            manifest_sha256=sha256(manifest).hexdigest(), unit_digests=self.digests)
        self.fields = {}
        self.show = stack.enter_context(patch.object(observer.subprocess, "run", side_effect=self.manager))

    def manager(self, command, **kwargs):
        self.assertEqual(command[:3], ["/usr/bin/systemctl", "--user", "show"])
        self.assertGreater(kwargs["timeout"], 0)
        name = command[3]
        fields = dict(Id=name, LoadState="loaded", ActiveState="inactive", SubState="dead",
                      Job="0", NeedDaemonReload="no", FragmentPath=self.unit_dir/name,
                      DropInPaths="", StateChangeTimestampMonotonic="27")
        fields.update(self.fields)
        return SimpleNamespace(stdout="".join(f"{k}={v}\n" for k, v in fields.items()))

    def observe(self, **options):
        return observer.observe(self.owner, **{**self.options,
                                "deadline_ns": time.monotonic_ns()+20_000_000_000, **options})

    def test_same_lock_as_install_and_prune_fresh_samples_only(self):
        with self.observe() as read:
            first = read("1"*64)
            self.assertFalse(first.backup_admitted)
            self.assertFalse(first.external_writers_covered)
            self.assertEqual(first.durable_effects, "unknown")
            with self.assertRaises(BlockingIOError), state.locked(self.home):
                self.fail("writer acquired lock")
            with self.assertRaises(BlockingIOError):
                release_retention.prune(home=self.home, apply=True)
            self.assertGreater(read("2"*64).sampled_ns, first.sampled_ns)
        with self.assertRaises(TimeoutError):
            read("3"*64)
        with state.locked(self.home), self.assertRaises(BlockingIOError), self.observe():
            self.fail("reader acquired busy lock")

    def test_incomplete_coverage_and_copied_owner_rejected(self):
        for changes in ({"manifest_sha256": "0"*64}, {"unit_digests": {}},
                        {"previous": "d"*40}, {"unit_digests": dict.fromkeys(observer.UNITS, "1"*64)}):
            with self.assertRaises(ValueError), self.observe(**changes):
                self.fail("incomplete registration")
        self.owner = dict(self.owner)
        with self.assertRaises(ValueError), self.observe():
            self.fail("copied projection")

    def test_unit_jobs_restart_and_replay(self):
        for self.fields in ({"Job": "12"}, {"ActiveState": "activating"}, {"NeedDaemonReload": "yes"},
                            {"DropInPaths": "unknown"}, {"SubState": "running"}, {"Job": ""}):
            with self.assertRaises(ValueError), self.observe():
                self.fail("unstable unit")
        self.fields = {}
        with self.assertRaisesRegex(ValueError, "generation"), self.observe() as read:
            self.fields["StateChangeTimestampMonotonic"] = "39"
            read("1"*64)
        with self.assertRaisesRegex(ValueError, "repeated"), self.observe() as read:
            read("1"*64)
            read("1"*64)

    def test_deadline_and_swallowed_failure_invalidate_context(self):
        with self.assertRaises(TimeoutError), self.observe(deadline_ns=1):
            self.fail("expired")
        with self.assertRaises(TimeoutError), self.observe() as read:
            with patch.object(time, "monotonic_ns", return_value=10**25), self.assertRaises(TimeoutError):
                read("1"*64)

    def test_interruption_survives_reader_restart_and_is_not_repaired(self):
        for path in (self.current/build.PENDING, self.root/".build-abc", self.root/".verified-abc",
                     self.home/".local/bin/.agent-release-abc", self.root/".agent-release-abc",
                     self.unit_dir/("." + observer.UNITS[0] + ".abc")):
            path.touch(mode=0o600)
            for _ in range(2):
                with self.assertRaises(ValueError), self.observe():
                    self.fail("pending state")
            self.assertTrue(path.exists())
            path.unlink()
        (self.current/build.COMPLETE).write_text("wrong")
        with self.assertRaises(ValueError), self.observe():
            self.fail("invalid build evidence")

    def test_partial_prune_even_with_verified_inode(self):
        candidate = self.root/"releases"/("c"*40)
        candidate.mkdir()
        identity = repair.identity(candidate)
        state.write_history(self.root, [{"sha": candidate.name, "identity": identity},
                                        *state.read_history(self.root)])
        build._record_complete(candidate, identity)
        with self.assertRaises(FileNotFoundError), self.observe():
            self.fail("missing candidate CLI")
        self.assertTrue(candidate.exists())

    def test_release_changed_during_manager_probe(self):
        def race(command, **kwargs):
            if command[3] == observer.UNITS[-1]:
                (self.root/"previous").unlink()
            return self.manager(command, **kwargs)
        self.show.side_effect = race
        with self.assertRaises(ValueError), self.observe():
            self.fail("rollback identity lost")

    def test_lease_and_owner_lock_loss_invalidate_series(self):
        folder = self.root/"dispatch/repository-leases"
        folder.mkdir(mode=0o700)
        with self.assertRaisesRegex(ValueError, "lease evidence"), self.observe():
            (folder/"new").touch()
        (folder/"new").unlink()
        with self.assertRaises(ValueError), self.observe() as read:
            lock = self.root/"background/worker.lock"
            lock.unlink()
            lock.touch(mode=0o600)
            read("1"*64)

    def test_lock_replacement_and_absence(self):
        lock = self.root/state.LOCK
        with self.assertRaises(ValueError), self.observe() as read:
            lock.unlink()
            lock.touch(mode=0o600)
            read("1"*64)
        lock.unlink()
        with self.assertRaises(FileNotFoundError), self.observe():
            self.fail("missing lock")
        self.assertFalse(lock.exists())

    def publication(self):
        from gway_agent_ops import publication_review, release_effect
        stage = self.root/".build-abcdefgh"
        stage.mkdir(mode=0o700)
        (stage/"source.tar").write_bytes(b"retained")
        old = self.root/"releases"/("c"*40)
        (old/"bin").mkdir(parents=True)
        (old/"bin/agent").write_bytes(b"legacy")
        (old/"bin/agent").chmod(0o700)
        with state.locked(self.home) as root:
            release_effect.begin(root, "install", [self.revision])()
        pin = sha256((self.root/".release-events-v1").read_bytes()).hexdigest()
        return publication_review.PublicationReview(pin, tuple(sorted(
            publication_review.retained_root(self.root, path) for path in (stage, old))))

    def test_current_publication_preserves_legacy_and_excludes_real_writer(self):
        review = self.publication()
        with self.assertRaises(ValueError), self.observe():
            self.fail("full inventory must still reject retained builds")
        with state.locked(self.home), self.assertRaises(BlockingIOError), self.observe(publication=review):
            self.fail("publisher active")
        with self.observe(publication=review) as read:
            sample = read("7"*64)
            self.assertTrue(sample.publication_only)
            self.assertEqual(sample.retained_unverified, 2)
            self.assertFalse(sample.backup_admitted or sample.external_writers_covered)
            self.assertEqual(sample.durable_effects, "unknown")
            with self.assertRaises(BlockingIOError), state.locked(self.home):
                self.fail("writer entered")
        self.assertEqual((self.root/".build-abcdefgh/source.tar").read_bytes(), b"retained")
        self.assertEqual(len(state.read_history(self.root)), 2)

    def test_unregistered_changed_and_pending_publication(self):
        from dataclasses import replace
        review = self.publication()
        for bad in (replace(review, retained=()), replace(review, journal_sha256="0"*64)):
            with self.assertRaises(ValueError), self.observe(publication=bad):
                self.fail("incomplete independent evidence")
        for path in (self.root/".release-effect-pending-1", self.current/build.PENDING,
                     self.root/"releases"/("c"*40)/build.PENDING):
            path.touch()
            with self.assertRaises(ValueError), self.observe(publication=review):
                self.fail("pending effect")
            path.unlink()
        with self.assertRaises(ValueError), self.observe(publication=review):
            self.fail("changed retained identity")

    def test_retained_stage_swapped_and_worker_crash(self):
        from gway_agent_ops import release_effect
        review = self.publication()
        with self.assertRaises(ValueError), self.observe(publication=review) as read:
            stage = self.root/".build-abcdefgh"
            stage.rename(self.home/"retained")
            stage.mkdir(mode=0o700)
            read("9"*64)
        with state.locked(self.home) as root:
            release_effect.begin(root, "install", [self.revision])
        with self.assertRaisesRegex(ValueError, "pending publication"), self.observe(publication=review):
            self.fail("orphan intent")

    def test_publication_requires_independent_active_and_rollback_identity(self):
        review = self.publication()
        (self.root/"previous").unlink()
        (self.root/"previous").symlink_to(self.root/"releases"/("c"*40))
        with self.assertRaises(ValueError), self.observe(publication=review):
            self.fail("unverified rollback")

    def test_unpaired_writer_even_if_new_tip_supplied(self):
        from dataclasses import replace
        review = self.publication()
        log = self.root/".release-events-v1"
        log.write_bytes(log.read_bytes().splitlines(keepends=True)[0])
        bad = replace(review, journal_sha256=sha256(log.read_bytes()).hexdigest())
        with self.assertRaisesRegex(ValueError, "unverified release sequence"), self.observe(publication=bad):
            self.fail("unpaired intent")

    def test_partial_prune_not_accepted_as_legacy(self):
        review = self.publication()
        (self.root/"releases"/("c"*40)/"bin/agent").unlink()
        with self.assertRaises(FileNotFoundError), self.observe(publication=review):
            self.fail("incomplete candidate")

    def test_real_subprocess_cannot_publish_while_held(self):
        import sys
        review = self.publication()
        run = REAL_RUN
        script = """from gway_agent_ops.release_state import locked
import sys
try:
    with locked(sys.argv[1]):
        raise SystemExit(1)
except BlockingIOError:
    raise SystemExit(75)
"""
        with self.observe(publication=review) as read:
            result = run([sys.executable, "-B", "-c", script, str(self.home)], timeout=5)
            self.assertEqual(result.returncode, 75)
            self.assertTrue(read("2"*64).publication_only)

    def test_retention_larger_than_history_window(self):
        from dataclasses import replace
        from gway_agent_ops.publication_review import retained_root
        review = self.publication()
        retained = list(review.retained)
        for number in range(33):
            old = self.root/"releases"/format(number, "040x")
            (old/"bin").mkdir(parents=True)
            (old/"bin/agent").touch(mode=0o700)
            retained.append(retained_root(self.root, old))
        review = replace(review, retained=tuple(sorted(retained)))
        with self.observe(publication=review) as read:
            self.assertEqual(read("5"*64).retained_unverified, 35)
        self.assertEqual(len(state.read_history(self.root)), 2)

    def test_isolated_publication_authority_requires_actual_parent_lock(self):
        import sys
        review = self.publication()
        app = self.home/"observer.pyz"
        script = Path(__file__).resolve().parents[1]/"scripts/build-publication-observer.py"
        REAL_RUN([sys.executable, "-IBS", script, app], check=True, timeout=5)
        info = (self.root/state.LOCK).stat()
        request = dict(operation="publisher:agentops", holder=os.getpid(), uid=os.getuid(),
                       node=os.uname().nodename.split(".")[0],
                       lock=[info.st_dev, info.st_ino], tip=review.journal_sha256,
                       boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                       revision=self.revision, executable=str(self.root/"current/bin/agent-mcp"),
                       inputs=dict(previous=self.previous, retained=review.retained),
                       end=time.monotonic_ns()+20_000_000_000)

        def invoke(**extra):
            return REAL_RUN([sys.executable, "-IBS", app], input=json.dumps(dict(request, **extra)),
                            capture_output=True, text=True, timeout=5, env={"HOME": str(self.home)})

        self.assertNotEqual(invoke().returncode, 0)
        with state.locked(self.home):
            valid = invoke()
            self.assertEqual(valid.returncode, 0, valid.stderr)
            self.assertFalse(json.loads(valid.stdout)["backup_admitted"])
            self.assertNotEqual(invoke(tip="0"*64).returncode, 0)
            self.assertNotEqual(invoke(end=0).returncode, 0)
            self.assertNotEqual(invoke(inputs={}).returncode, 0)
            (self.root/".release-effect-pending-test").touch()
            self.assertNotEqual(invoke().returncode, 0)
