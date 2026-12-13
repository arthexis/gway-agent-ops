"""Direct CLI orphan recovery requires strong systemd identity and cgroup proof."""
import fcntl
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from gway_agent_ops.direct_recovery import (
    direct_supervision, direct_unit, recover_direct,
)
from gway_agent_ops.dispatch import admission, Busy, timestamp
from gway_agent_ops.observation import observe

REF = "arthexis/example#11"
AT = "2026-10-13T15:00:00Z"
ID = "a" * 32


class DirectRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "dispatch"
        coordination = patch("gway_agent_ops.coordination.configured", return_value=None)
        coordination.start()
        self.addCleanup(coordination.stop)
        self.at = timestamp(AT)
        self.unit = direct_unit(REF, self.at)
        self.cgroup = "/user.slice/user-1000.slice/user@1000.service/app.slice/" + self.unit
        self.supervisor = direct_supervision(
            REF, self.at, invocation=ID, cgroup_text="0::" + self.cgroup)
        self.assertIsNotNone(self.supervisor)
        bus = patch("gway_agent_ops.direct_recovery.systemd_user_environment",
                    return_value={"XDG_RUNTIME_DIR": "/run/user/1000"})
        bus.start()
        self.addCleanup(bus.stop)

    def accepted(self, *, supervised=True):
        with patch("gway_agent_ops.direct_recovery.direct_supervision",
                   return_value=self.supervisor if supervised else None):
            with admission(REF, AT, state_dir=self.root):
                pass
        self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "accepted")

    def evidence(self, **overrides):
        props = {
            "LoadState": "loaded", "ActiveState": "inactive", "SubState": "dead",
            "InvocationID": ID, "KillMode": "control-group", "Restart": "no",
            "TasksCurrent": "0", "MainPID": "0", "ControlPID": "0",
            "ControlGroup": self.cgroup,
        }
        props.update(overrides)
        return Mock(return_value=subprocess.CompletedProcess(
            ["systemctl"], 0, "\n".join(f"{k}={v}" for k,v in props.items()) + "\n", ""))

    def test_supervisor_comes_only_from_dedicated_kernel_cgroup(self):
        self.assertIsNone(direct_supervision(REF, self.at, invocation=ID,
            cgroup_text="0::/user.slice/other.service"))
        self.assertIsNone(direct_supervision(REF, self.at, invocation="invalid",
            cgroup_text="0::" + self.cgroup))
        self.assertIsNone(direct_supervision(REF, self.at, invocation=ID,
            cgroup_text="0::" + self.cgroup + "\n0::" + self.cgroup))
        self.assertEqual(self.supervisor["unit"], self.unit)

    def test_operator_reconciles_inactive_direct_codex_not_external_jobs(self):
        self.accepted()
        runner = self.evidence()
        self.assertEqual(recover_direct(REF, AT, state_dir=self.root,
                                        runner=runner)["state"], "interrupted")
        self.assertEqual(runner.call_args.args[0][:4],
                         ["systemctl", "--user", "show", self.unit])
        observed = observe(REF, AT, state_dir=self.root)
        self.assertEqual(observed["state"], "interrupted")
        self.assertEqual(observed["admin_work_state"], "not_attested")
        self.assertEqual(len(list((self.root / "outbox").glob("*.json"))), 1)
        with admission("arthexis/example#13", AT, state_dir=self.root):
            pass
        self.assertEqual(recover_direct(REF, AT, state_dir=self.root,
                                        runner=Mock())["state"], "already_terminal")

    def test_direct_reconciliation_failure_preserves_accepted_identity(self):
        self.accepted()
        with patch("gway_agent_ops.reporting.enqueue",
                   side_effect=OSError("synthetic fsync failure")):
            with self.assertRaisesRegex(OSError, "synthetic fsync failure"):
                recover_direct(REF, AT, state_dir=self.root, runner=self.evidence())
        self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "accepted")
        with self.assertRaises(Busy):
            with admission("arthexis/example#13", AT, state_dir=self.root):
                pass

    def test_operator_recovery_uses_verified_same_user_bus(self):
        self.accepted()
        runner = self.evidence()
        self.assertEqual(recover_direct(REF, AT, state_dir=self.root,
                                        runner=runner)["state"], "interrupted")
        self.assertEqual(runner.call_args.kwargs["env"]["XDG_RUNTIME_DIR"],
                         "/run/user/1000")

    def test_recover_direct_without_bus_fails_closed(self):
        self.accepted()
        runner = Mock()
        with patch("gway_agent_ops.direct_recovery.systemd_user_environment",
                   side_effect=ValueError("agent_user_bus_unavailable")):
            with self.assertRaisesRegex(ValueError, "agent_user_bus_unavailable"):
                recover_direct(REF, AT, state_dir=self.root, runner=runner)
        runner.assert_not_called()
        self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "accepted")
        self.assertFalse((self.root / "outbox").exists())
        with self.assertRaises(Busy):
            with admission("arthexis/example#13", AT, state_dir=self.root):
                pass

    def test_legacy_direct_orphan_stays_blocked(self):
        self.accepted(supervised=False)
        runner = Mock()
        with self.assertRaisesRegex(ValueError, "direct_supervision_missing"):
            recover_direct(REF, AT, state_dir=self.root, runner=runner)
        runner.assert_not_called()
        with self.assertRaises(Busy):
            with admission("arthexis/example#13", AT, state_dir=self.root):
                pass

    def test_running_execution_lock_prevents_recovery(self):
        self.accepted()
        fd = os.open(self.root / "execution.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, "execution_active"):
                recover_direct(REF, AT, state_dir=self.root, runner=Mock())
        finally:
            os.close(fd)

    def test_repo_writer_lock_prevents_direct_recovery(self):
        self.accepted()
        from gway_agent_ops.capacity import repo_lock
        fd = os.open(repo_lock(self.root, REF), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            runner = Mock()
            with self.assertRaisesRegex(ValueError, "execution_active"):
                recover_direct(REF, AT, state_dir=self.root, runner=runner)
            runner.assert_not_called()
        finally:
            os.close(fd)

    def test_park_failure_keeps_acceptance(self):
        self.accepted()
        with patch("gway_agent_ops.workspace_parking.park", side_effect=ValueError("writer")):
            with self.assertRaisesRegex(ValueError, "writer"):
                recover_direct(REF, AT, state_dir=self.root, runner=self.evidence(), park_workspace=True)
        self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "accepted")

    def test_no_proof_no_write(self):
        for change in (
            {"ActiveState": "active"}, {"TasksCurrent": "1"},
            {"InvocationID": "b" * 32}, {"KillMode": "process"},
            {"MainPID": "231"}, {"ControlPID": "33"},
            {"SubState": "running"}, {"ControlGroup": "/other.service"},
            {"LoadState": "not-found"},
        ):
            with self.subTest(change=change):
                if not (self.root / "accepted.jsonl").exists():
                    self.accepted()
                with self.assertRaisesRegex(ValueError, "direct_supervisor"):
                    recover_direct(REF, AT, state_dir=self.root,
                                   runner=self.evidence(**change))
                self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "accepted")
                self.assertFalse((self.root / "outbox").exists())

    def test_unconfirmed_or_corrupt_systemd_output_stays_blocked(self):
        self.accepted()
        for payload in ("", "ActiveState=inactive\n", "ActiveState=inactive\nActiveState=inactive\n"):
            with self.subTest(payload=payload):
                runner = Mock(return_value=subprocess.CompletedProcess([], 0, payload, ""))
                with self.assertRaises(ValueError):
                    recover_direct(REF, AT, state_dir=self.root, runner=runner)
                self.assertFalse((self.root / "outbox").exists())

    def test_operator_reconciles_failed_failed_unit_after_sigkill(self):
        self.accepted()
        self.assertEqual(recover_direct(REF, AT, state_dir=self.root,
                                        runner=self.evidence(ActiveState="failed",
                                                             SubState="failed"))["state"],
                         "interrupted")
        self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "interrupted")
        self.assertEqual(len(list((self.root / "outbox").glob("*.json"))), 1)

    def test_failed_unit_with_descendants_or_restart_policy_stays_blocked(self):
        self.accepted()
        for properties in (
            {"ActiveState": "failed", "SubState": "failed", "TasksCurrent": "1"},
            {"ActiveState": "failed", "SubState": "failed", "Restart": "on-failure"},
            {"ActiveState": "failed", "SubState": "failed", "Restart": "always"},
            {"ActiveState": "failed", "SubState": "failed", "InvocationID": "c" * 32},
            {"ActiveState": "failed", "SubState": "failed", "KillMode": "process"},
            {"ActiveState": "failed", "SubState": "dead"},
        ):
            with self.subTest(properties=properties):
                with self.assertRaises(ValueError):
                    recover_direct(REF, AT, state_dir=self.root,
                                   runner=self.evidence(**properties))
                self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "accepted")
                self.assertFalse((self.root / "outbox").exists())

    def test_restarted_invocation_or_reused_pid_cannot_recover(self):
        self.accepted()
        # PID 0 is not enough: a restarted unit has a new InvocationID and
        # must not be confused with the original killed CLI process.
        for changes in (
            {"InvocationID": "b" * 32},
            {"TasksCurrent": "2", "MainPID": "0", "ControlPID": "0"},
            {"TasksCurrent": "18446744073709551615"},
            {"MainPID": "0", "ControlPID": "0", "ActiveState": "activating"},
            {"ControlGroup": "/user.slice/restarted.service"},
            {"KillMode": "mixed"},
        ):
            with self.subTest(changes=changes):
                runner = self.evidence(**changes)
                with self.assertRaises(ValueError):
                    recover_direct(REF, AT, state_dir=self.root, runner=runner)
                self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "accepted")
        self.assertFalse((self.root / "outbox").exists())

    def test_legacy_unsupervised_record_cannot_use_pid_or_elapsed_time(self):
        self.accepted(supervised=False)
        with self.assertRaisesRegex(ValueError, "direct_supervision_missing"):
            recover_direct(REF, AT, state_dir=self.root, runner=self.evidence(
                TasksCurrent="0", MainPID="0", ActiveState="inactive"))
        self.assertFalse((self.root / "outbox").exists())

    def test_external_scope_may_outlive_explicit_codex_reconciliation(self):
        self.accepted()
        external = {"pid": 4811, "alive": True, "scope": "independent-job.scope"}
        self.assertTrue(external["alive"])
        self.assertEqual(recover_direct(REF, AT, state_dir=self.root,
                                        runner=self.evidence())["state"], "interrupted")
        self.assertTrue(external["alive"])
        self.assertEqual(observe(REF, AT, state_dir=self.root)["admin_work_state"],
                         "not_attested")
        self.assertEqual(len(list((self.root / "outbox").glob("*.json"))), 1)



    def test_unset_task_counter_requires_absent_kernel_cgroup_and_stable_identity(self):
        from gway_agent_ops.direct_recovery import _systemd_inactive
        runner = self.evidence(ActiveState="failed", SubState="failed",
                               TasksCurrent="[not set]", ControlGroup="")
        with patch("gway_agent_ops.direct_recovery._cgroup_absent", return_value=True) as absent:
            _systemd_inactive(self.supervisor, runner=runner)
            self.assertEqual(absent.call_count, 2)
            self.assertEqual(runner.call_count, 2)
        for values in ((False,), (True, False)):
            with patch("gway_agent_ops.direct_recovery._cgroup_absent", side_effect=values):
                with self.assertRaises(ValueError):
                    _systemd_inactive(self.supervisor, runner=runner)
        with patch("gway_agent_ops.direct_recovery._cgroup_absent", return_value=True):
            for changes in ({"ControlGroup": self.cgroup}, {"InvocationID": "b"*32},
                            {"MainPID": "123"}, {"Restart": "always"}, {"TasksCurrent": "1"}):
                props = dict(ActiveState="failed", SubState="failed", TasksCurrent="[not set]", ControlGroup="")
                props.update(changes)
                with self.assertRaises(ValueError):
                    _systemd_inactive(self.supervisor, runner=self.evidence(**props))
            runner.side_effect = [runner.return_value, self.evidence(InvocationID="b"*32).return_value]
            with self.assertRaises(ValueError):
                _systemd_inactive(self.supervisor, runner=runner)


if __name__ == "__main__":
    unittest.main()
