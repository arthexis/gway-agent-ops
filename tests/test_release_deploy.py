"""Focused tests for the owner-managed release activation contract."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from gway_agent_ops import release_deploy as deployment, release_build as build


class AdmissionTests(unittest.TestCase):
    def test_idle_with_pending_work_is_blocked(self):
        from types import SimpleNamespace
        state = {"state": "idle", "active_count": 0}
        with patch.dict("sys.modules", {"gway_agent_ops.admission_status":
                                        SimpleNamespace(status=lambda: state)}):
            deployment.require_idle()
            for key in ("reservations", "explicit_submissions", "repository_leases",
                        "external_writers", "quota_suspensions", "retained_resume_reservations"):
                state[key] = ["pending"]
                with self.assertRaises(ValueError):
                    deployment.require_idle()
                del state[key]


class CanonicalDeployTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.sha = "a" * 40
        self.old_sha = "b" * 40
        self.root = self.home / ".local/share/gway-agent-ops"
        self.entry = self.home / ".local/bin/agent"
        self.releases = self.root / "releases"
        self.releases.mkdir(parents=True)
        self.entry.parent.mkdir(parents=True)
        for sha in (self.sha, self.old_sha):
            exe = self.releases / sha / "bin/agent"
            exe.parent.mkdir(parents=True)
            exe.write_text("#!/bin/sh\nexit 0\n")
            exe.chmod(0o755)
        self.entry.symlink_to(self.releases / self.old_sha / "bin/agent")
        self.source = self.home / "source"
        self.source.mkdir()
        templates = self.source / "packaging/systemd"
        templates.mkdir(parents=True)
        for name in deployment.SCHEDULER_UNITS:
            (templates / name).write_text("[Unit]\nDescription=Owner scheduler fixture\n")
        reports = self.source / "systemd"
        reports.mkdir()
        for name in deployment.REPORT_UNITS:
            (reports / name).write_text("[Unit]\nDescription=Owner report fixture\n")

        (self.source / "ansible/tasks").mkdir(parents=True)
        (self.source / "ansible/tasks/verify.yml").write_text("fixture")
        (self.source / "ansible/publish-mcp.yml").write_text("fixture")
        self.git, sha = self._committed_source()
        (self.releases / self.sha).rename(self.releases / sha)
        self.sha = sha
        candidate = self.releases / sha
        build._record_complete(candidate, build.directory_identity(candidate))
        idle = patch.object(deployment, "require_idle")
        self.idle = idle.start()
        self.addCleanup(idle.stop)

    def install(self, failing=None, *, publish_mcp=False):
        def run(argv, **kwargs):
            if argv == [str(self.entry), failing]:
                raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(argv, 0)
        return deployment.install(self.source, expected_sha=self.sha, home=self.home,
                                  run=run, publish_mcp=publish_mcp)

    def _committed_source(self):
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.source), *args], text=True).strip()
        git("init", "-q")
        git("config", "user.name", "Isolated fixture")
        git("config", "user.email", "fixture@example.invalid")
        (self.source / "pyproject.toml").write_text("[build-system]\n")
        git("add", ".")
        git("commit", "-qm", "Approved source")
        return git, git("rev-parse", "HEAD")

    def test_existing_install_clean_cut_and_next_dispatch(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import Mock
        from gway_agent_ops import coordination, nonblocking, release_policy
        from gway_agent_ops.dispatch import admission, timestamp
        from gway_agent_ops.observation import observe
        from gway_agent_ops.reporting import enqueue

        self.idle.side_effect = release_policy.require_idle
        root = self.root / "dispatch"
        config = {"schema": 1, "epoch": "1"*32, "members": ["gway-001", "gway-004"],
                  "general_pickup_accepted": False, "explicit_mcp_local_admission": True}
        ref = "arthexis/test#140"
        runner = Mock(return_value=Mock(returncode=0))

        def submit(at):
            return nonblocking.submit(ref, at, source="remote-api", trigger="mcp-submit",
                                      state_dir=root, runner=runner)["state"]

        with (patch.object(coordination, "configured",
                           lambda path: coordination.Mailbox(path, config, node="gway-001")),
              patch("gway_agent_ops.managed_app_server.enabled", return_value=False),
              patch.object(nonblocking, "resolve", return_value={"labels": []}),
              patch.object(nonblocking, "_launch_prerequisites", return_value="/usr/bin/agent"),
              patch.object(nonblocking, "_same_user_runtime_dir", return_value=None)):
            from gway_agent_ops.restore_issue import reconcile
            root.mkdir(mode=0o700)
            legacy = timestamp()
            reconcile(root, ref, legacy)
            old = timestamp()
            self.assertEqual(submit(old), "awaiting_dispatch")
            with patch("gway_agent_ops.upgrade_dispatch._write", side_effect=OSError), self.assertRaises(OSError):
                self.install()
            self.assertEqual(self.install()["discarded_pending"], 1)
            self.assertEqual(submit(old), "discarded")
            self.assertEqual(submit(legacy), "discarded")
            self.assertFalse(list((root / "restored-issues").iterdir()))
            self.assertEqual(submit(timestamp()), "awaiting_dispatch")
            self.assertEqual(self.install()["discarded_pending"], 1)
            self.assertFalse(list((root / "requests").glob("*.json")))
            runner.assert_not_called()
            fresh = timestamp()
            self.assertEqual(submit(fresh), "awaiting_dispatch")
            now = datetime.now(timezone.utc)
            sample = {"available": True, "plan": "plus", "applicable": True,
                      "source": "codex_app_server_rate_limits", "remaining_percent": 90,
                      "observed_at": now.isoformat(), "resets_at": (now + timedelta(hours=1)).isoformat()}
            nonblocking.tick_explicit(state_dir=root, runner=runner, now=now, maintenance=lambda: False,
                                      budget_reader=lambda: dict(five_hour=sample, weekly=sample))
            runner.assert_called_once()
            self.assertIn(fresh, runner.call_args.args[0])
            with admission(ref, fresh, state_dir=root):
                enqueue(ref, fresh, state_dir=root, status="finished", exit_code=0)
            self.assertEqual(observe(ref, fresh, state_dir=root)["state"], "finished")

    def test_new_release_and_repeat_keep_pinned_checkout_clean(self):
        git, sha = self.git, self.sha
        (self.releases / sha).rename(self.home / "unused-release")
        builds = []
        destination = self.releases / sha

        def run(argv, **kwargs):
            if argv[1:3] == ["-m", "venv"]:
                (destination / "bin").mkdir(parents=True)
            elif argv[0] == str(destination / "bin/pip"):
                staged = Path(argv[-1])
                builds.append(staged)
                self.assertNotEqual(staged, self.source)
                self.assertEqual(kwargs["cwd"], staged)
                self.assertEqual((staged / "pyproject.toml").read_bytes(),
                                 (self.source / "pyproject.toml").read_bytes())
                self.assertFalse((staged / ".git").exists())
                (staged / "build").mkdir()
                (staged / "build/generated.py").write_text("build side effect")
                exe = destination / "bin/agent"
                exe.write_text("#!/bin/sh\nexit 0\n")
                exe.chmod(0o755)
            return subprocess.CompletedProcess(argv, 0)

        for _ in range(2):
            result = deployment.install(self.source, expected_sha=sha, home=self.home, run=run)
            self.assertEqual(result["installed_sha"], sha)
            phases = result["timings_us"]
            self.assertNotIn("ansible", phases)
            self.assertNotIn("publication_checks", phases)
            self.assertTrue(all(type(v) is int and v >= 0 for v in phases.values()))
            self.assertEqual(git("status", "--porcelain", "--untracked-files=all"), "")
            self.assertEqual(self.entry.resolve(), destination / "bin/agent")
            self.assertFalse(list(self.root.glob(".build-*")))
        self.assertEqual(len(builds), 1)
        self.assertFalse(builds[0].exists())

    def test_failed_build_cleans_staging_not_source_or_previous_release(self):
        git, sha = self.git, self.sha
        (self.releases / sha).rename(self.home / "unused-release")
        destination = self.releases / sha

        def run(argv, **kwargs):
            if argv[1:3] == ["-m", "venv"]:
                (destination / "bin").mkdir(parents=True)
            elif argv[0] == str(destination / "bin/pip"):
                staged = Path(argv[-1])
                (staged / "build").mkdir()
                raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(argv, 0)

        with self.assertRaises(subprocess.CalledProcessError):
            deployment.install(self.source, expected_sha=sha, home=self.home, run=run)
        self.assertEqual(git("status", "--porcelain", "--untracked-files=all"), "")
        self.assertFalse(list(self.root.glob(".build-*")))
        self.assertEqual(self.entry.resolve(), self.releases / self.old_sha / "bin/agent")

    def recover(self, run):
        return deployment.install(self.source, expected_sha=self.sha, home=self.home,
                                  recover_build=True, run=run)

    def test_interrupted_build_never_runs_partial_tools_and_can_be_rebuilt(self):
        dest = self.releases / self.sha
        dest.rename(self.home / "unused-release")

        def interrupted(argv, **kwargs):
            if argv[1:3] == ["-m", "venv"]:
                (dest / "bin").mkdir()
                (dest / "bin/agent").write_bytes(b"partial")
                (dest / "bin/agent").chmod(0o700)
                raise KeyboardInterrupt
            self.fail(argv)

        with self.assertRaises(KeyboardInterrupt):
            deployment.install(self.source, expected_sha=self.sha, home=self.home, run=interrupted)
        with self.assertRaises(build.IncompleteBuild):
            deployment.install(self.source, expected_sha=self.sha, home=self.home, run=self.fail)
        self.assertEqual(self.entry.resolve(), self.releases / self.old_sha / "bin/agent")

        def rebuild(argv, **kwargs):
            if argv[1:3] == ["-m", "venv"]:
                self.assertFalse((dest / "bin").exists())
                (dest / "bin").mkdir()
            elif argv[0] == str(dest / "bin/pip"):
                (dest / "bin/agent").touch(mode=0o700)
            return subprocess.CompletedProcess(argv, 0)

        receipt = self.recover(rebuild)
        saved = Path(receipt["quarantined_build"])
        self.assertEqual(saved.parent.parent, self.root / "quarantine")
        self.assertEqual((saved / "bin/agent").read_bytes(), b"partial")
        self.assertTrue((dest / build.COMPLETE).is_file())
        self.assertFalse((dest / build.PENDING).exists())
        self.assertEqual(self.entry.resolve(), dest / "bin/agent")
        self.assertNotIn("quarantined_build", self.install())

    def test_protect_every_activation_pointer_even_without_verification(self):
        dest = self.releases / self.sha
        (dest / build.COMPLETE).unlink()
        for link in (self.root / "current", self.root / "previous", self.entry):
            link.unlink(missing_ok=True)
            link.symlink_to(dest / "bin/agent" if link == self.entry else dest)
            with self.assertRaisesRegex(ValueError, "referenced"):
                self.recover(self.fail)
            link.unlink()
            self.assertTrue(dest.is_dir())
        self.assertFalse((self.root / "quarantine").exists())

    def test_completed_and_legacy_verified_candidates_are_protected(self):
        dest = self.releases / self.sha
        with self.assertRaisesRegex(ValueError, "completed"):
            self.recover(self.fail)
        (dest / build.COMPLETE).unlink()
        deployment._write_history(self.root, [
            {"sha": self.sha, "identity": build.directory_identity(dest)}])
        with self.assertRaisesRegex(ValueError, "verified"):
            self.recover(self.fail)
        self.assertEqual(self.install()["installed_sha"], self.sha)

    def test_unsafe_quarantine_or_marker_is_never_followed(self):
        dest = self.releases / self.sha
        marker = dest / build.COMPLETE
        marker.unlink()
        marker.symlink_to(self.source / "pyproject.toml")
        with self.assertRaises(ValueError):
            self.recover(self.fail)
        marker.unlink()
        (self.root / "quarantine").symlink_to(self.source)
        with self.assertRaises(ValueError):
            self.recover(self.fail)
        self.assertTrue(dest.is_dir())

    def test_recovery_cannot_be_combined_with_maintenance(self):
        for other in ("--prune", "--reconcile", "--refresh-declaration"):
            with patch("sys.stderr"), self.assertRaises(SystemExit) as error:
                deployment.main(["--expected-sha", self.sha, "--recover-build", other])
            self.assertEqual(error.exception.code, 2)

    def test_appliance_install_requires_live_publication(self):
        with patch.object(deployment, "install", return_value={}) as install, patch("builtins.print"):
            deployment.main(["--appliance", "--expected-sha", self.sha])
        self.assertTrue(install.call_args.kwargs["publish_mcp"])
        self.assertTrue(install.call_args.kwargs["verify_live"])

    def test_receipt_and_prune_follow_persisted_history(self):
        old = (self.releases / self.old_sha).stat()
        deployment._write_history(self.root, [
            {"sha": self.old_sha, "identity": [old.st_dev, old.st_ino]}])
        with patch.object(deployment, "_write_history", side_effect=OSError("full")):
            receipt = self.install()
        self.assertFalse(receipt["prune_enabled"])
        self.assertEqual(deployment.prune(home=self.home, apply=True)["status"], "blocked")
        self.assertTrue(self.install()["prune_enabled"])
        self.assertEqual(deployment.prune(home=self.home)["status"], "candidates_ready")

    def test_success_creates_current_previous_and_history_without_deleting(self):
        # Release directories already exist, so no real venv or pip is invoked.
        self.install()
        self.assertEqual(self.entry.resolve(), self.releases / self.sha / "bin/agent")
        self.assertEqual((self.root / "current").resolve(), self.releases / self.sha)
        self.assertEqual((self.root / "previous").resolve(), self.releases / self.old_sha)
        self.assertEqual([r["sha"] for r in deployment._read_history(self.root)], [self.sha])
        self.assertTrue((self.releases / self.old_sha).exists())

    def test_scheduler_units_are_installed_idempotently_without_activation(self):
        self.install()
        units = self.home / ".config/systemd/user"
        for name in deployment.SCHEDULER_UNITS:
            self.assertEqual((units / name).read_text(),
                             "[Unit]\nDescription=Owner scheduler fixture\n")
        for name in deployment.REPORT_UNITS:
            self.assertEqual((units / name).read_text(),
                             "[Unit]\nDescription=Owner report fixture\n")
        names = deployment.SCHEDULER_UNITS + deployment.REPORT_UNITS
        before = {name: (units / name).stat().st_ino for name in names}
        self.install()
        self.assertEqual(before, {name: (units / name).stat().st_ino for name in names})
        self.assertFalse((units / "timers.target.wants").exists())

    def test_scheduler_units_reject_symlink_and_restore_cli(self):
        units = self.home / ".config/systemd/user"
        units.mkdir(parents=True)
        (units / deployment.SCHEDULER_UNITS[0]).symlink_to(self.source)
        with self.assertRaises(ValueError):
            self.install()
        self.assertEqual(self.entry.resolve(), self.releases / self.old_sha / "bin/agent")
        self.assertFalse((self.root / "current").exists())

    def test_report_unit_symlink_rejected_before_any_unit_changes(self):
        units = self.home / ".config/systemd/user"
        units.mkdir(parents=True)
        prior = units / deployment.SCHEDULER_UNITS[0]
        prior.write_text("prior scheduler")
        bad = units / deployment.REPORT_UNITS[-1]
        bad.symlink_to(self.source)
        with self.assertRaises(ValueError):
            self.install()
        self.assertEqual(prior.read_text(), "prior scheduler")
        self.assertTrue(bad.is_symlink())
        self.assertFalse((units / deployment.REPORT_UNITS[0]).exists())
        self.assertEqual(self.entry.resolve(), self.releases / self.old_sha / "bin/agent")

    def test_publish_failure_restores_old_units_and_absent_report_timer(self):
        units = self.home / ".config/systemd/user"
        units.mkdir(parents=True)
        prior = units / deployment.SCHEDULER_UNITS[0]
        prior.write_text("prior scheduler")
        prior.chmod(0o644)
        report = units / deployment.REPORT_UNITS[0]
        report.write_text("prior report")
        report.chmod(0o640)
        with patch.object(deployment, "_publish_mcp",
                          side_effect=subprocess.CalledProcessError(1, "publisher")):
            with self.assertRaises(subprocess.CalledProcessError):
                self.install(publish_mcp=True)
        self.assertEqual(prior.read_text(), "prior scheduler")
        self.assertEqual(prior.stat().st_mode & 0o777, 0o644)
        self.assertEqual(report.read_text(), "prior report")
        self.assertEqual(report.stat().st_mode & 0o777, 0o640)
        self.assertFalse((units / deployment.REPORT_UNITS[1]).exists())
        self.assertFalse((units / deployment.SCHEDULER_UNITS[1]).exists())
        self.assertEqual(self.entry.resolve(), self.releases / self.old_sha / "bin/agent")

    def test_invalid_reservation_bundle_leaves_old_release_active(self):
        def run(argv, **kwargs):
            if argv[-1] == "gway_agent_ops.reservation_bundle":
                raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(argv, 0)
        with self.assertRaises(subprocess.CalledProcessError):
            deployment.install(self.source, expected_sha=self.sha, home=self.home, run=run)
        self.assertEqual(self.entry.resolve(), self.releases / self.old_sha / "bin/agent")
        self.assertFalse((self.root / "current").exists())

    def test_both_launchers_agree_during_probes_and_roll_back_together(self):
        current = self.root / "current"
        current.symlink_to(self.releases / self.old_sha)
        initial = (current.readlink(), self.entry.readlink())
        observed = []

        def run(argv, **kwargs):
            if argv[0] == str(self.entry):
                observed.append(argv[1])
                self.assertEqual(current.resolve(), self.releases / self.sha)
                self.assertEqual(self.entry.resolve(), current.resolve() / "bin/agent")
                if argv[1] == "--version":
                    raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(argv, 0)

        with self.assertRaises(subprocess.CalledProcessError):
            deployment.install(self.source, expected_sha=self.sha, home=self.home, run=run)
        self.assertEqual(observed, ["--help", "--version"])
        self.assertEqual((current.readlink(), self.entry.readlink()), initial)
        self.assertFalse((self.root / "previous").is_symlink())
        self.assertFalse(any((self.home / ".config/systemd/user").iterdir()))

    def test_repeat_keeps_links_units_and_history_while_verifying_provider(self):
        with patch.object(deployment, "_publish_mcp") as publish:
            self.install(publish_mcp=True)
            paths = [self.entry, self.root / "current", self.root / "previous",
                     self.root / deployment.HISTORY, *(self.home / ".config/systemd/user").iterdir()]
            before = [path.lstat().st_ctime_ns for path in paths]
            self.install(publish_mcp=True)
            self.assertEqual(before, [path.lstat().st_ctime_ns for path in paths])
            self.assertEqual(publish.call_count, 2)

    def test_failed_installed_probe_restores_prior_link(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.install(failing="--version")
        self.assertEqual(self.entry.resolve(), self.releases / self.old_sha / "bin/agent")
        self.assertFalse((self.root / "current").exists())
        self.assertFalse((self.root / deployment.HISTORY).exists())

    def test_prune_excluded_during_preparation_and_receipt(self):
        stages = []

        def guard(name, fn):
            def checked(*args, **kwargs):
                with self.assertRaises(BlockingIOError):
                    deployment.prune(home=self.home, apply=True)
                stages.append(name)
                return fn(*args, **kwargs)
            return checked

        with (patch.object(deployment, "prepare_release", guard("build", deployment.prepare_release)),
              patch.object(deployment, "_write_history", guard("history", deployment._write_history)),
              patch.object(deployment, "retention_plan", guard("plan", deployment.retention_plan))):
            self.install()
        self.assertEqual(stages, ["build", "history", "plan"])
        with deployment.locked(self.home):
            pass

    def test_pointer_change_during_build_is_preserved(self):
        current = self.root / "current"
        prepare = deployment.prepare_release

        def change_pointer(*args, **kwargs):
            prepared = prepare(*args, **kwargs)
            current.symlink_to(self.releases / self.old_sha)
            return prepared

        with patch.object(deployment, "prepare_release", change_pointer):
            with self.assertRaisesRegex(ValueError, "pointers changed"):
                self.install()
        self.assertEqual(current.readlink(), self.releases / self.old_sha)
        self.assertEqual(self.entry.resolve(), self.releases / self.old_sha / "bin/agent")
        self.assertFalse((self.root / deployment.HISTORY).exists())

    def test_interrupted_publication_restores_units_and_links_before_unlock(self):
        from gway_agent_ops import release_activation as activation

        prior = self.entry.readlink()
        restore = activation._restore_links

        def check_restore(snapshot, staged):
            with self.assertRaises(BlockingIOError):
                deployment.prune(home=self.home)
            self.assertFalse(any((self.home / ".config/systemd/user").iterdir()))
            restore(snapshot, staged)

        with (patch.object(activation, "_restore_links", side_effect=check_restore) as rollback,
              patch.object(deployment, "_publish_mcp", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.install(publish_mcp=True)
        rollback.assert_called_once()
        self.assertEqual(self.entry.readlink(), prior)
        for name in ("current", "previous", deployment.HISTORY):
            self.assertFalse((self.root / name).exists())
            self.assertFalse((self.root / name).is_symlink())

    def test_publication_failure_restores_all_prior_pointers_under_owner_lock(self):
        old = self.releases / self.old_sha
        active = self.root / "current"
        previous = self.root / "previous"
        older = self.releases / ("c" * 40)
        older.mkdir()
        active.symlink_to(Path("releases") / self.old_sha)
        previous.symlink_to(older)
        initial = {link: link.readlink() for link in (active, self.entry, previous)}

        def publish(source, home, sha, *, run):
            self.assertEqual(sha, self.sha)
            self.assertEqual(active.resolve(), self.releases / self.sha)
            self.assertEqual(previous.resolve(), old)
            with self.assertRaises(BlockingIOError):
                with deployment.locked(home):
                    self.fail("publisher released the owner lock")
            raise subprocess.CalledProcessError(1, "publisher")

        with patch.object(deployment, "_publish_mcp", side_effect=publish):
            with self.assertRaises(subprocess.CalledProcessError):
                self.install(publish_mcp=True)
        self.assertEqual({link: link.readlink() for link in initial}, initial)
        self.assertFalse((self.root / deployment.HISTORY).exists())

    def test_rollback_preserves_unexpected_pointer_and_refuses_receipt(self):
        active = self.root / "current"
        prior = self.entry.readlink()
        other = self.releases / ("c" * 40)
        other.mkdir()

        def drift(*args, **kwargs):
            replacement = self.root / "other"
            replacement.symlink_to(other)
            replacement.replace(active)
            raise InterruptedError

        with patch.object(deployment, "_publish_mcp", side_effect=drift):
            with self.assertRaisesRegex(RuntimeError, "rollback could not be confirmed"):
                self.install(publish_mcp=True)
        self.assertEqual(active.readlink(), other)
        self.assertEqual(self.entry.readlink(), prior)
        self.assertFalse((self.root / deployment.HISTORY).exists())

    def test_drift_after_publisher_commit_never_reverts_only_local_half(self):
        previous = self.root / "previous"

        def drift(*args, **kwargs):
            replacement = self.root / "other"
            replacement.symlink_to(self.releases / self.sha)
            replacement.replace(previous)

        with patch.object(deployment, "_publish_mcp", side_effect=drift):
            with self.assertRaisesRegex(ValueError, "changed during publication"):
                self.install(publish_mcp=True)
        self.assertEqual(self.entry.resolve(), self.releases / self.sha / "bin/agent")
        self.assertEqual((self.root / "current").resolve(), self.releases / self.sha)
        self.assertFalse((self.root / deployment.HISTORY).exists())

    def test_unit_drift_during_probe_prevents_publication(self):
        from gway_agent_ops import release_activation as activation
        unit = self.home / ".config/systemd/user" / deployment.REPORT_UNITS[0]
        prior = self.entry.readlink()

        def drift(*args, **kwargs):
            unit.write_text("independently changed")

        with (patch.object(activation, "probe_cli", side_effect=drift),
              patch.object(deployment, "_publish_mcp") as publisher,
              self.assertRaisesRegex(RuntimeError, "unit rollback could not be confirmed")):
            self.install(publish_mcp=True)
        publisher.assert_not_called()
        self.assertEqual(unit.read_text(), "independently changed")
        self.assertEqual(self.entry.readlink(), prior)
        self.assertFalse((self.root / deployment.HISTORY).exists())

    def test_unit_drift_after_commit_blocks_acceptance_without_partial_rollback(self):
        unit = self.home / ".config/systemd/user" / deployment.REPORT_UNITS[0]

        def drift(*args, **kwargs):
            unit.write_text("independently changed")

        with patch.object(deployment, "_publish_mcp", side_effect=drift):
            with self.assertRaisesRegex(ValueError, "user unit changed during publication"):
                self.install(publish_mcp=True)
        self.assertEqual(unit.read_text(), "independently changed")
        self.assertEqual(self.entry.resolve(), self.releases / self.sha / "bin/agent")
        self.assertFalse((self.root / deployment.HISTORY).exists())

    def test_first_install_publication_failure_keeps_activation_absent(self):
        self.entry.unlink()
        failure = subprocess.CalledProcessError(1, "publisher")
        with patch.object(deployment, "_publish_mcp", side_effect=failure):
            with self.assertRaises(subprocess.CalledProcessError):
                self.install(publish_mcp=True)
        for path in (self.entry, self.root / "current", self.root / "previous"):
            self.assertFalse(path.is_symlink())
        self.assertFalse((self.root / deployment.HISTORY).exists())

    def test_successful_publication_records_verification(self):
        with patch.object(deployment, "_publish_mcp") as publisher:
            self.install(publish_mcp=True)
        self.assertEqual(publisher.call_count, 1)
        self.assertEqual(publisher.call_args.args, (self.source, self.home, self.sha))
        self.assertEqual([r["sha"] for r in deployment._read_history(self.root)], [self.sha])

    def test_live_probe_failure_rolls_back_pointers_and_does_not_record_candidate(self):
        active = self.root / "current"
        active.symlink_to(self.releases / self.old_sha)

        def publisher(source, home, sha, *, run, verify_live):
            self.assertTrue(verify_live)
            self.assertEqual(active.resolve(), self.releases / self.sha)
            raise subprocess.CalledProcessError(1, "MCP health")

        with (patch.object(deployment, "_publish_mcp", side_effect=publisher),
              self.assertRaises(subprocess.CalledProcessError)):
            deployment.install(self.source, expected_sha=self.sha, home=self.home,
                               run=lambda *args, **kw: None, publish_mcp=True, verify_live=True)
        self.assertEqual(active.resolve(), self.releases / self.old_sha)
        self.assertEqual(self.entry.resolve(), self.releases / self.old_sha / "bin/agent")
        self.assertFalse((self.root / "previous").is_symlink())
        self.assertFalse((self.root / deployment.HISTORY).exists())

    def test_publication_timings_are_non_overlapping(self):
        ticks = [0, 1000, 3000, 6000, 10000, 15000, 21000, 28000]
        with patch.object(deployment, "monotonic_ns", side_effect=ticks):
            receipt = self.install(publish_mcp=True)
        self.assertEqual(receipt["timings_us"], {
            "preflight": 1, "prepare_release": 2, "prepare_activation": 3,
            "activate": 4, "publication_checks": 5, "ansible": 6,
            "history_retention": 7, "total": 28,
        })

    def test_live_receipt_requires_publication_acceptance(self):
        with self.assertRaisesRegex(ValueError, "requires publication"):
            deployment.install(self.source, home=self.home, verify_live=True)
        with (patch.object(deployment, "_publish_mcp") as publisher):
            receipt = deployment.install(self.source, expected_sha=self.sha, home=self.home,
                                         run=lambda *args, **kw: None,
                                         publish_mcp=True, verify_live=True)
        self.assertEqual(receipt["live_mcp_sha"], self.sha)
        self.assertTrue(publisher.call_args.kwargs["verify_live"])

    def test_only_owner_pinned_checkout_can_refresh_broker_declaration(self):
        pinned = self.root / "checkouts" / self.sha
        with patch("subprocess.run") as run:
            deployment._publish_mcp(self.source, self.home, self.sha, run=run)
            self.assertEqual(run.call_args.args[0][-2:], ["-e", "agentops_revision=" + self.sha])
            deployment._publish_mcp(pinned, self.home, self.sha, run=run)
            self.assertEqual(run.call_args.args[0][-4:], [
                "-e", "agentops_deployment_checkout=" + str(pinned),
                "-e", "agentops_deployment_revision=" + self.sha,
            ])

    def test_install_rejects_unsafe_cli_permissions_before_activation(self):
        binary = self.releases / self.sha / "bin/agent"
        for mode in (0o775, 0o757, 0o655):
            with self.subTest(mode=oct(mode)):
                binary.chmod(mode)
                with self.assertRaisesRegex(ValueError, "untrusted owner executable"):
                    self.install()
                self.assertEqual(self.entry.resolve(), self.releases / self.old_sha / "bin/agent")
                self.assertFalse((self.root / "current").is_symlink())

    def test_symlinked_binary_directory_rejected(self):
        directory = self.releases / self.sha / "bin"
        directory.rename(self.home / "redirect")
        directory.symlink_to(self.home / "redirect")
        with self.assertRaisesRegex(ValueError, "unsafe owner directory"):
            self.install()
        self.assertFalse((self.root / deployment.HISTORY).exists())

    def test_shared_private_file_policy_for_lock_and_history(self):
        for name in (deployment.LOCK, deployment.HISTORY):
            with self.subTest(name=name):
                path = self.root / name
                path.write_text("{}")
                path.chmod(0o644)
                with self.assertRaisesRegex(ValueError, "unsafe owner file"):
                    self.install()
                path.unlink()
                self.assertFalse((self.root / "current").is_symlink())

    def test_missing_approval_dirty_and_untracked_before_build(self):
        with self.assertRaises(ValueError):
            self.install_revision(None)
        for name in ("untracked", "pyproject.toml"):
            path = self.source / name
            path.write_text("changed")
            with self.assertRaises(ValueError):
                self.install()
            path.unlink()
        self.idle.assert_not_called()

    def test_busy_before_build_or_activation(self):
        for sequence in ([ValueError("busy")], [None, ValueError("busy")]):
            self.idle.side_effect = sequence
            with self.assertRaisesRegex(ValueError, "busy"):
                self.install()
            self.assertEqual(self.entry.resolve(), self.releases / self.old_sha / "bin/agent")
            self.assertFalse((self.root / "current").exists())

    def test_hidden_input_changes_block_activation(self):
        for name in ("systemd/" + deployment.REPORT_UNITS[0], "ansible/publish-mcp.yml",
                     "ansible/tasks/verify.yml"):
            self.git("update-index", "--assume-unchanged", name)
            path = self.source / name
            original = path.read_bytes()
            path.write_bytes(b"changed")
            self.assertEqual(self.git("status", "--porcelain"), "")
            with self.assertRaisesRegex(ValueError, "differs from approved"):
                self.install(publish_mcp=True)
            self.assertFalse((self.root / "current").exists())
            path.write_bytes(original)

    def test_task_change_after_preflight_rolls_back_before_sudo(self):
        task = self.source / "ansible/tasks/verify.yml"
        self.git("update-index", "--assume-unchanged", "ansible/tasks/verify.yml")
        initial = self.entry.readlink()

        def change_task(argv, **kwargs):
            if argv == [str(self.entry), "--version"]:
                task.write_bytes(b"changed")
            self.assertNotEqual(argv[0], "sudo")
            return subprocess.CompletedProcess(argv, 0)

        with self.assertRaisesRegex(ValueError, "differs from approved"):
            deployment.install(self.source, expected_sha=self.sha, home=self.home,
                               publish_mcp=True, verify_live=True, run=change_task)
        self.assertEqual(self.entry.readlink(), initial)
        self.assertFalse((self.root / "current").is_symlink())
        self.assertFalse((self.root / deployment.HISTORY).exists())

    def test_legacy_standalone_playbook_and_untracked_task_directory(self):
        self.git("rm", "-q", "ansible/tasks/verify.yml")
        self.git("commit", "-qm", "Standalone playbook")
        sha = self.git("rev-parse", "HEAD")
        deployment.verify_playbook(self.source, sha)
        (self.source / "ansible/tasks").symlink_to(self.source / "systemd")
        with self.assertRaisesRegex(ValueError, "unsafe publication task"):
            deployment.verify_playbook(self.source, sha)

    def test_extra_ignored_task_rejected_before_activation(self):
        (self.source / ".git/info/exclude").write_text("ansible/tasks/extra.yml\n")
        (self.source / "ansible/tasks/extra.yml").write_bytes(b"ignored")
        self.assertEqual(self.git("status", "--porcelain"), "")
        with self.assertRaisesRegex(ValueError, "task inventory"):
            self.install(publish_mcp=True)
        self.assertFalse((self.root / "current").is_symlink())

    def test_rejects_unapproved_revision_before_mutation(self):
        with self.assertRaises(ValueError):
            self.install_revision("c" * 40)

    def install_revision(self, sha):
        return deployment.install(self.source, expected_sha=sha, home=self.home)

    def test_unsafe_activation_does_not_overwrite(self):
        self.entry.unlink()
        self.entry.symlink_to(self.home / "source")
        with self.assertRaises(ValueError):
            self.install()
        self.assertEqual(self.entry.resolve(), self.source)


if __name__ == "__main__":
    unittest.main()
