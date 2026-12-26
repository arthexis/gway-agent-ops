"""Stale reservation recovery requires actual, inactive systemd evidence."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from gway_agent_ops.capacity import unresolved
from gway_agent_ops.nonblocking import submit
from gway_agent_ops.observation import observe
from gway_agent_ops.stale_recovery import PENDING_GRACE, reconcile_pending

REF = "owner/repo#1"
AT = "2026-10-13T15:00:00Z"
NOW = datetime(2026, 10, 13, 15, 6, tzinfo=timezone.utc)
ABSENT = ("LoadState=not-found\nActiveState=inactive\nJob=0\n"
          "MainPID=0\nControlPID=0\nTasksCurrent=0\nControlGroup=\n")
ACTIVE = ("LoadState=loaded\nActiveState=active\nJob=0\n"
          "MainPID=123\nControlPID=0\nTasksCurrent=1\n"
          "ControlGroup=/user.slice/test.service\n")


class StaleRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        coordination = patch("gway_agent_ops.coordination.configured", return_value=None)
        coordination.start()
        self.addCleanup(coordination.stop)
        self.bus = patch("gway_agent_ops.stale_recovery.systemd_user_environment",
                         return_value={"XDG_RUNTIME_DIR": "/run/user/1000"})
        self.bus.start()
        self.addCleanup(self.bus.stop)
        self.release_bus = patch("gway_agent_ops.nonblocking.systemd_user_environment",
                                 return_value={"XDG_RUNTIME_DIR": "/run/user/1000"})
        self.release_bus.start()
        self.addCleanup(self.release_bus.stop)

    def seed(self):
        with patch("gway_agent_ops.nonblocking.resolve", return_value={"labels": []}), \
             patch("gway_agent_ops.nonblocking._launch_prerequisites", return_value="/fake/agent"):
            out = submit(REF, AT, state_dir=self.root,
                         runner=Mock(return_value=Mock(returncode=0)))
        self.assertEqual(out["state"], "requested")

    @staticmethod
    def runner(unit_state):
        calls = []
        def run(argv, **_):
            calls.append(argv)
            if argv[:3] == ["systemctl", "--user", "show"]:
                return Mock(returncode=0, stdout=unit_state)
            if argv[:3] == ["systemctl", "--user", "stop"]:
                return Mock(returncode=0, stdout="")
            if argv[:3] == ["systemctl", "--user", "is-active"]:
                return Mock(returncode=3, stdout="inactive\n")
            raise AssertionError(argv)
        return run, calls

    def test_absent_unit_after_restore_does_not_authorize_retirement(self):
        from gway_agent_ops.restore_issue import reconcile
        self.seed()
        from gway_agent_ops import executor, nonblocking
        from gway_agent_ops.dispatch import Duplicate
        reconcile(self.root, REF, AT)
        marker, = (self.root / "requests").glob("*.json")
        original = marker.read_bytes()
        with self.assertRaises(Duplicate):
            executor.execute(REF, at=AT, state_dir=self.root, workspace_root=self.root,
                             resolver=Mock(side_effect=AssertionError))
        with self.assertRaisesRegex(ValueError, "restored_invocation_unknown"):
            nonblocking.release(REF, AT, state_dir=self.root, automatic_absent=True,
                                runner=Mock(side_effect=AssertionError))
        self.assertEqual(marker.read_bytes(), original)
        run, calls = self.runner(ABSENT)
        outcome = reconcile_pending(state_dir=self.root, now=NOW, runner=run)
        self.assertEqual(outcome["recovered"], [])
        self.assertEqual(calls, [])
        self.assertFalse((self.root / "released").exists())

    def test_absent_old_unit_released_once_and_same_identity_never_reused(self):
        self.seed()
        run, calls = self.runner(ABSENT)
        outcome = reconcile_pending(state_dir=self.root, now=NOW, runner=run)
        self.assertEqual(outcome["recovered"], [REF])
        self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "released")
        self.assertEqual(len([x for x in calls if x[2] == "stop"]), 0)
        self.assertEqual(len([x for x in calls if x[2] == "show"]), 2)
        self.assertEqual(reconcile_pending(state_dir=self.root, now=NOW, runner=run)
                         ["recovered"], [])
        self.assertEqual(unresolved(self.root), [])

    def test_unit_appearing_between_probes_is_not_stopped(self):
        self.seed()
        probes = iter([ABSENT, ACTIVE])
        calls = []
        def run(argv, **kwargs):
            calls.append(argv)
            if argv[2] != "show":
                raise AssertionError(argv)
            return Mock(returncode=0, stdout=next(probes))
        result = reconcile_pending(state_dir=self.root, now=NOW, runner=run)
        self.assertEqual(result["recovered"], [])
        self.assertEqual(result["unresolved"], [REF])
        self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "requested")
        self.assertEqual(len(calls), 2)

    def test_running_or_ambiguous_workers_never_released(self):
        self.seed()
        for state in (ACTIVE, "LoadState=not-found\nActiveState=inactive\n",
                      ABSENT.replace("Job=0", "Job=9")):
            with self.subTest(state=state):
                run, calls = self.runner(state)
                self.assertEqual(reconcile_pending(state_dir=self.root,
                                 now=NOW, runner=run)["recovered"], [])
                self.assertEqual(observe(REF, AT, state_dir=self.root)["state"],
                                 "requested")
                self.assertFalse(any(argv[2] == "stop" for argv in calls))

    def test_grace_period_and_accepted_worker_preserved(self):
        self.seed()
        run, calls = self.runner(ABSENT)
        early = datetime(2026, 10, 13, 15, 4, tzinfo=timezone.utc)
        self.assertEqual(reconcile_pending(state_dir=self.root, now=early,
                                          runner=run)["recovered"], [])
        self.assertEqual(calls, [])
        (self.root / "accepted.jsonl").write_text(json.dumps({
            "issue": REF, "at": "2026-10-13T15:00:00.000000Z"}) + "\n")
        self.assertEqual(reconcile_pending(state_dir=self.root, now=NOW,
                                          runner=run)["recovered"], [])
        self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "accepted")
        self.assertEqual(calls, [])

    def test_accepted_stopped_worker_only_after_runtime_grace(self):
        self.seed()
        accepted_at = "2026-10-13T15:00:00.000000Z"
        (self.root / "accepted.jsonl").write_text(
            json.dumps({"issue": REF, "at": accepted_at}) + "\n")
        run, calls = self.runner(ABSENT)
        self.assertEqual(reconcile_pending(
            state_dir=self.root,
            now=datetime(2026, 10, 13, 16, 1, tzinfo=timezone.utc),
            runner=run)["recovered"], [])
        self.assertEqual(calls, [])
        result = reconcile_pending(
            state_dir=self.root,
            now=datetime(2026, 10, 13, 16, 6, tzinfo=timezone.utc),
            runner=run)
        self.assertEqual(result["recovered"], [REF])
        observed = observe(REF, AT, state_dir=self.root)
        self.assertEqual(observed["state"], "released")
        self.assertEqual(observed["admin_work_state"], "not_attested")
        records = list((self.root / "outbox").glob("*.json"))
        self.assertEqual(len(records), 1)
        self.assertEqual(json.loads(records[0].read_text())["status"], "interrupted")

    def test_legacy_direct_acceptance_not_auto_recovered(self):
        (self.root / "accepted.jsonl").write_text(
            json.dumps({"issue": REF, "at": "2026-10-13T15:00:00.000000Z"}) + "\n")
        runner = Mock()
        result = reconcile_pending(
            state_dir=self.root,
            now=datetime(2026, 10, 13, 18, tzinfo=timezone.utc),
            runner=runner)
        self.assertEqual(result["recovered"], [])
        self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "accepted")
        runner.assert_not_called()

    def test_unavailable_systemd_never_turns_uncertainty_into_terminal(self):
        self.seed()
        with patch("gway_agent_ops.stale_recovery.systemd_user_environment",
                   side_effect=ValueError("bus unavailable")):
            result = reconcile_pending(state_dir=self.root, now=NOW,
                                       runner=Mock())
        self.assertEqual(result["unresolved"], [REF])
        self.assertEqual(observe(REF, AT, state_dir=self.root)["state"],
                         "requested")


if __name__ == "__main__":
    unittest.main()
