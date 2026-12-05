"""Status-only reuse must not change authoritative admission checks."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gway_agent_ops import capacity, admission_status, mcp_stdio, observation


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

    def test_positive_acceptances_parse_once_only_in_display_scan(self):
        ledger = self.root / "accepted.jsonl"
        records = [{"issue": f"owner/repo#{i}", "at": self.at} for i in range(1, 7)]
        ledger.write_text("".join(json.dumps(r) + "\n" for r in records))
        with patch.object(observation, "_ledger_rows", wraps=observation._ledger_rows) as parse:
            live = capacity.unresolved(self.root)
            self.assertEqual(len(live), 6)
            self.assertGreater(parse.call_count, len(live))
            parse.reset_mock()
            self.assertEqual(capacity.unresolved(self.root, display_snapshot=True), live)
            self.assertEqual(parse.call_count, 1)

    def test_replaced_ledger_and_missing_acceptance_use_live_lookup(self):
        ledger = self.root / "accepted.jsonl"
        original = dict(self.record, accepted_at=self.at)
        ledger.write_text(json.dumps(original) + "\n")
        snapshot = observation.display_acceptances(self.root)
        other = dict(issue="owner/repo#2", at=self.at, accepted_at=self.at)
        replacement = ledger.with_suffix(".new")
        replacement.write_text(json.dumps(other) + "\n")
        replacement.replace(ledger)
        self.assertEqual(observation.observe(
            other["issue"], self.at, state_dir=self.root, _display_acceptances=snapshot)["state"], "accepted")
        self.assertEqual(observation.observe(
            self.ref, self.at, state_dir=self.root, _display_acceptances=snapshot)["state"], "unknown")

    def test_duplicate_acceptance_uses_last_valid_timestamp_as_before(self):
        ledger = self.root / "accepted.jsonl"
        ledger.write_text("".join(json.dumps(row) + "\n" for row in (
            dict(self.record, accepted_at="first"), dict(self.record, accepted_at="second"), self.record)))
        want = observation.observe(self.ref, self.at, state_dir=self.root)
        got = observation.observe(self.ref, self.at, state_dir=self.root,
                                  _display_acceptances=observation.display_acceptances(self.root))
        self.assertEqual(got, want)
        self.assertEqual(got["accepted_at"], "second")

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
