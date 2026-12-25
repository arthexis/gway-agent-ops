"""Adversarial capacity, idempotency and parallel-repository execution tests."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from gway_agent_ops.admission_status import status
from gway_agent_ops.capacity import capacity, repo_lock, unresolved
from gway_agent_ops.dispatch import Busy, Duplicate, admission
from gway_agent_ops.nonblocking import submit
from gway_agent_ops.observation import observe

AT = "2026-10-13T15:00:00Z"


class CapacityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.patchers = [
            patch("gway_agent_ops.nonblocking.resolve", return_value={"labels": []}),
            patch("gway_agent_ops.nonblocking._launch_prerequisites",
                  return_value="/usr/bin/agent"),
            patch("gway_agent_ops.nonblocking._same_user_runtime_dir",
                  return_value="/run/user/1000"),
            patch("gway_agent_ops.capacity.os.cpu_count", return_value=4),
        ]
        for item in self.patchers:
            item.start()
            self.addCleanup(item.stop)

    def submit(self, ref, at=AT):
        return submit(ref, at, state_dir=self.root,
                      runner=Mock(return_value=Mock(returncode=0)))

    def test_three_independent_repositories_not_one_global_slot(self):
        for number in (1, 2, 3):
            result = self.submit(f"owner/repo{number}#1")
            self.assertEqual(result["state"], "requested")
        snapshot = status(state_dir=self.root)
        self.assertEqual(snapshot["capacity"], 3)
        self.assertEqual(snapshot["active_count"], 3)
        self.assertFalse(snapshot["available"])
        fourth = self.submit("owner/repo4#1")
        self.assertEqual(fourth["state"], "busy")
        self.assertEqual(fourth["reason"], "capacity_full")
        self.assertEqual(len(list((self.root / "requests").glob("*.json"))), 3)
        self.assertEqual(self.submit("owner/repo1#1")["state"], "already_requested")

    def test_one_repository_remains_isolated(self):
        self.assertEqual(self.submit("owner/repo1#1")["state"], "requested")
        self.assertTrue(status(state_dir=self.root)["available"])
        other = self.submit("owner/repo1#2")
        self.assertEqual(other["state"], "busy")
        self.assertEqual(other["reason"], "repository_active")
        self.assertEqual(self.submit("owner/repo2#1")["state"], "requested")
        with self.assertRaises(Busy):
            with admission("owner/repo1#9", "2026-10-13T15:01:00Z",
                           state_dir=self.root):
                pass

    def test_issue_scope_admits_separate_issues_and_blocks_repeat(self):
        from gway_agent_ops.capacity import task_lock
        with patch("gway_agent_ops.capacity.issue_mode", return_value=True), \
             patch("gway_agent_ops.coordination.reserve_admission", return_value={"marker": "synthetic"}):
            with admission("owner/repo#1", AT, state_dir=self.root):
                with admission("owner/repo#2", AT, state_dir=self.root):
                    self.assertEqual(len(unresolved(self.root)), 2)
                    self.assertNotEqual(task_lock(self.root,"owner/repo#1"),
                                        task_lock(self.root,"owner/repo#2"))
                    with self.assertRaises(Busy):
                        with admission("OWNER/Repo#1", "2026-10-13T15:03:00Z", state_dir=self.root):
                            pass

    def test_repository_alias_casing_cannot_bypass_checkout_lock(self):
        self.assertEqual(self.submit("Owner/Repo#1")["state"], "requested")
        attempt = self.submit("owner/repo#2")
        self.assertEqual(attempt["state"], "busy")
        self.assertEqual(attempt["reason"], "repository_active")
        with self.assertRaises(Busy):
            with admission("owner/repo#3", AT, state_dir=self.root):
                pass

    def test_pending_reservation_is_counted_during_worker_admission(self):
        self.submit("owner/one#1")
        self.submit("owner/two#1")
        self.submit("owner/three#1")
        # A worker consuming its own request does not require a fourth slot.
        with admission("owner/two#1", AT, state_dir=self.root):
            self.assertEqual(status(state_dir=self.root)["active_count"], 3)
            with self.assertRaises(Busy):
                with admission("owner/four#1", AT, state_dir=self.root):
                    pass
        with self.assertRaises(Duplicate):
            with admission("owner/two#1", AT, state_dir=self.root):
                pass

    def test_capacity_scales_with_cpu(self):
        with patch("gway_agent_ops.capacity.os.cpu_count", return_value=2):
            self.assertEqual(capacity(), 1)
            self.assertEqual(self.submit("owner/a#1")["state"], "requested")
            self.assertEqual(self.submit("owner/b#1")["state"], "busy")
        with patch("gway_agent_ops.capacity.os.cpu_count", return_value=3):
            self.assertEqual(capacity(), 2)
            self.assertEqual(self.submit("owner/b#1")["state"], "requested")
            self.assertEqual(self.submit("owner/c#1")["state"], "busy")

    def test_owner_private_eight_slots_are_shared_by_admission_and_display(self):
        from gway_agent_ops import environment
        config = self.root / "runtime.env"
        config.write_text("GWAY_AGENT_WORKER_SLOTS=8\n")
        config.chmod(0o600)
        with patch.object(environment, "CONFIGURATION", config), patch.dict(
                os.environ, {"GWAY_AGENT_WORKER_SLOTS": "1"}):
            self.assertEqual(capacity(), 8)  # A process env cannot split the authority.
            for number in range(8):
                self.assertEqual(self.submit(f"owner/repo{number}#1")["state"], "requested")
            self.assertEqual(status(state_dir=self.root)["capacity"], 8)
            self.assertEqual(status(state_dir=self.root)["active_count"], 8)
            self.assertEqual(self.submit("owner/ninth#1")["reason"], "capacity_full")

    def test_invalid_private_slots_never_fall_back_silently(self):
        from gway_agent_ops import environment
        config = self.root / "runtime.env"
        config.write_text("GWAY_AGENT_WORKER_SLOTS=9\n")
        config.chmod(0o600)
        with patch.object(environment, "CONFIGURATION", config):
            with self.assertRaisesRegex(ValueError, "worker slots"):
                capacity()
        config.write_text("GWAY_AGENT_WORKER_SLOTS=8\n")
        config.chmod(0o644)
        with patch.object(environment, "CONFIGURATION", config):
            with self.assertRaisesRegex(ValueError, "private"):
                capacity()

    def test_corrupt_request_fails_closed(self):
        (self.root / "requests").mkdir(mode=0o700)
        (self.root / "requests" / "broken.json").write_text('{"issue": 5}')
        with self.assertRaisesRegex(ValueError, "invalid request journal"):
            self.submit("owner/one#1")
        self.assertEqual(len(list((self.root / "requests").glob("*.json"))), 1)

    def test_parallel_work_is_not_a_retry_of_old_request(self):
        old = self.submit("owner/one#1")
        self.assertEqual(old["state"], "requested")
        self.assertEqual(self.submit("owner/two#1")["state"], "requested")
        self.assertEqual(observe("owner/one#1", AT, state_dir=self.root)["state"],
                         "requested")
        self.assertEqual(self.submit("owner/one#1")["state"], "already_requested")


if __name__ == "__main__":
    unittest.main()
