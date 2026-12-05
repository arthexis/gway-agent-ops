"""Status-only reuse must not change authoritative admission checks."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gway_agent_ops import capacity, admission_status, mcp_stdio


class DisplaySnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ref = "owner/repo#1"
        self.at = "2026-12-04T00:00:00.000000Z"
        self.record = {"issue": self.ref, "at": self.at}
        (self.root / "requests").mkdir()
        (self.root / "requests" / "one.json").write_text(json.dumps(self.record))
        (self.root / "accepted.jsonl").write_text(json.dumps(self.record) + "\n")

    def test_finished_only_reused_within_one_display_scan(self):
        terminal = {"state": "finished", "execution_terminal": True}
        with patch.object(capacity, "observe", return_value=terminal) as obs:
            self.assertEqual(capacity.unresolved(self.root), [])
            self.assertEqual(obs.call_count, 2)
            obs.reset_mock()
            self.assertEqual(capacity.unresolved(self.root, display_snapshot=True), [])
            self.assertEqual(obs.call_count, 1)
            self.assertEqual(capacity.unresolved(self.root, display_snapshot=True), [])
            self.assertEqual(obs.call_count, 2)

    def test_other_states_are_always_observed_again(self):
        for state in ("requested", "accepted", "quota_suspended", "yielded",
                      "released", "unknown", "finished"):
            with self.subTest(state=state), patch.object(
                    capacity, "observe", side_effect=[
                        {"state": state}, {"state": "accepted"}]) as obs:
                self.assertEqual(capacity.unresolved(self.root, display_snapshot=True),
                                 [(self.ref, self.at, "accepted")])
                self.assertEqual(obs.call_count, 2)

    def test_corrupt_duplicate_journal_is_still_rejected(self):
        (self.root / "accepted.jsonl").write_text(json.dumps(self.record) + "\n{}\n")
        with patch.object(capacity, "observe", return_value={
                "state": "finished", "execution_terminal": True}):
            with self.assertRaises(ValueError):
                capacity.unresolved(self.root, display_snapshot=True)

    def test_display_opt_in_does_not_change_default_status(self):
        with patch.object(admission_status, "unresolved", return_value=[]) as scan:
            admission_status.status(state_dir=self.root)
            scan.assert_called_once_with(self.root)
            scan.reset_mock()
            admission_status.status(state_dir=self.root, display_snapshot=True)
            scan.assert_called_once_with(self.root, display_snapshot=True)

    def test_mcp_status_uses_display_snapshot(self):
        with patch.object(mcp_stdio, "admission_status",
                          return_value={"available": True}) as status, \
             patch.object(mcp_stdio, "read_budgets",
                          return_value={"five_hour": None, "weekly": None}):
            mcp_stdio.call_tool("status", {})
            status.assert_called_once_with(display_snapshot=True)


if __name__ == "__main__":
    unittest.main()
