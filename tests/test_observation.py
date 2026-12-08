import json
import tempfile
import unittest
from pathlib import Path
from gway_agent_ops.observation import observe
from gway_agent_ops.reporting import enqueue


class ObservationTests(unittest.TestCase):
    def test_unknown_accepted_and_finished(self):
        issue = "arthexis/example#3"
        at = "2026-10-13T15:00:00Z"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(observe(issue, at, state_dir=root)["state"], "unknown")
            (root / "accepted.jsonl").write_text(json.dumps({
                "issue": issue, "at": "2026-10-13T15:00:00.000000Z"}) + "\n")
            self.assertEqual(observe(issue, at, state_dir=root)["state"], "accepted")
            enqueue(issue, "2026-10-13T15:00:00.000000Z", state_dir=root,
                    status="finished", exit_code=0)
            result = observe(issue, at, state_dir=root)
            self.assertEqual(result["state"], "finished")
            self.assertEqual(result["exit_code"], 0)
            from gway_agent_ops.reporting import _key
            outbox = root / "outbox" / (_key(issue, "2026-10-13T15:00:00.000000Z") + ".json")
            delivered = root / "delivered"
            delivered.mkdir()
            (delivered / outbox.name).write_text(json.dumps({
                "status": "finished", "exit_code": 0,
                "marker": "agent-dispatch:" + _key(issue, "2026-10-13T15:00:00.000000Z")}))
            outbox.unlink()
            observed = observe(issue, at, state_dir=root)
            self.assertEqual(observed["state"], "finished")
            self.assertTrue(observed["reported"])

    def test_crash_window_prefers_durable_delivered_receipt(self):
        issue = "arthexis/example#4"
        at = "2026-10-13T15:00:00.000000Z"
        from gway_agent_ops.reporting import _key, enqueue
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.joinpath("accepted.jsonl").write_text(
                json.dumps({"issue": issue, "at": at}) + "\n")
            enqueue(issue, at, state_dir=root, status="finished", exit_code=0,
                    findings_state="validated",
                    findings={"summary": "The offline observation test completed.",
                              "findings": ["Checked persistence and recovery."],
                              "evidence": ["Synthetic durable receipt fixture."],
                              "limitations": "Only synthetic data inspected."})
            key = _key(issue, at) + ".json"
            delivered = root / "delivered"
            delivered.mkdir()
            delivered.joinpath(key).write_text(json.dumps(
                {"status": "finished", "exit_code": 0,
                 "marker": "agent-dispatch:" + _key(issue, at),
                 "findings_state": "validated"}))
            observed = observe(issue, at, state_dir=root)
            self.assertEqual(observed["state"], "finished")
            self.assertEqual(observed["findings_state"], "validated")
            self.assertTrue(observed["delivery_confirmed"])
            self.assertTrue(observed["reported"])
            self.assertTrue((root / "outbox" / key).exists())

    def test_corrupt_acceptance_journal_never_becomes_unknown_or_terminal(self):
        issue = "arthexis/example#3"
        at = "2026-10-13T15:00:00Z"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = root / "accepted.jsonl"
            for entry in ("[]\n", "null\n", '{"issue":123,"at":"x"}\n',
                          '{"issue":"arthexis/example#3","at":"2026-10-13T15:00:00.000000Z"}\n[]\n'):
                with self.subTest(entry=entry):
                    ledger.write_text(entry)
                    with self.assertRaisesRegex(ValueError, "invalid acceptance journal"):
                        observe(issue, at, state_dir=root)

    def test_broken_acceptance_symlink_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "accepted.jsonl").symlink_to("missing-file")
            with self.assertRaisesRegex(ValueError, "unsafe dispatch journal"):
                observe("arthexis/example#3", "2026-10-13T15:00:00Z",
                        state_dir=root)

    def test_lifecycle_timestamps_are_recorded_not_inferred(self):
        from gway_agent_ops.reporting import _key
        issue, at = "arthexis/example#5", "2026-10-13T15:00:00.000000Z"
        submit_time = "2026-10-13T19:00:00.000000Z"
        accept_time = "2026-10-13T19:00:01.000000Z"
        start_time = "2026-10-13T19:00:02.000000Z"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            requests = root / "requests"
            requests.mkdir(mode=0o700)
            key = _key(issue, at) + ".json"
            (requests / key).write_text(json.dumps(
                {"issue": issue, "at": at, "state": "requested",
                 "source": "scheduled", "trigger": "scheduler-due",
                 "submitted_at": submit_time}))
            (root / "accepted.jsonl").write_text(json.dumps(
                {"issue": issue, "at": at, "accepted_at": accept_time}) + "\n")
            enqueue(issue, at, state_dir=root, status="finished", exit_code=0,
                    execution_started_at=start_time)
            result = observe(issue, at, state_dir=root)
            self.assertEqual(result["at"], at)
            self.assertEqual(result["source"], "scheduled")
            self.assertEqual(result["trigger"], "scheduler-due")
            self.assertEqual(result["submitted_at"], submit_time)
            self.assertEqual(result["accepted_at"], accept_time)
            self.assertEqual(result["execution_started_at"], start_time)
            self.assertGreaterEqual(result["terminal_recorded_at"], start_time)
            self.assertNotIn("delivered_at", result)

    def test_rejects_invalid_issue(self):
        with self.assertRaises(ValueError):
            observe("owner/repo/pull/2", "2026-10-13T15:00:00Z")


if __name__ == "__main__":
    unittest.main()


class ObservationSummaryTests(unittest.TestCase):
    def test_summary_is_read_only_and_skips_progress(self):
        from unittest.mock import patch
        from gway_agent_ops.observation import observe_summary
        issue, at = "arthexis/example#3", "2026-10-13T15:00:00.000000Z"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "missing"
            unknown = observe_summary(issue, at, state_dir=root)
            self.assertEqual(unknown["state"], "unknown")
            self.assertFalse(root.exists())
            root.mkdir()
            ledger = root / "accepted.jsonl"
            ledger.write_text(json.dumps({"issue": issue, "at": at}) + "\n")
            before = ledger.read_bytes()
            with patch("gway_agent_ops.observation.read_progress") as progress:
                full = observe(issue, at, state_dir=root)
                progress.assert_called_once()
                progress.reset_mock()
                accepted = observe_summary(issue, at, state_dir=root)
                progress.assert_not_called()
            self.assertEqual(accepted["state"], full["state"])
            self.assertNotIn("progress", accepted)
            self.assertEqual(ledger.read_bytes(), before)

    def test_summary_never_includes_findings_or_freeform_extras(self):
        from unittest.mock import patch
        from gway_agent_ops.observation import observe_summary
        issue, at = "arthexis/example#3", "2026-10-13T15:00:00.000000Z"
        report = dict(issue=issue, at=at, state="finished", delivery_confirmed=False,
                      execution_terminal=True, findings={"summary": "synthetic"},
                      progress={"text": "synthetic"}, source="private source")
        with patch("gway_agent_ops.observation.observe", return_value=report):
            result = observe_summary(issue, at)
        self.assertEqual(result, dict(schema="agentops/observe-summary/v1",
                                     issue=issue, at=at, state="finished",
                                     delivery_confirmed=False, execution_terminal=True))
