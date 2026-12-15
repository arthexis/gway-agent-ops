import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from gway_agent_ops.cli import main, parse_issue_ref, EVENTS, NOT_IMPLEMENTED


class AgentCliTests(unittest.TestCase):
    def test_refs(self):
        self.assertEqual(parse_issue_ref("arthexis/repo#41"), ("arthexis/repo", 41))
        self.assertEqual(parse_issue_ref("41", "arthexis/repo"), ("arthexis/repo", 41))
        for ref, repo in (("41", None), ("0", "arthexis/repo"),
                          ("arthexis/repo#0", None), ("x", None),
                          ("arthexis/repo#41;bad", None),
                          ("arthexis/repo#41", "different/repo")):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                parse_issue_ref(ref, repo)

    def test_commands_are_explicit_stubs(self):
        variants = [["hook", event] for event in EVENTS]
        for args in variants:
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args), NOT_IMPLEMENTED)
                if "--json" in args:
                    self.assertIn('"status":"not_implemented"', out.getvalue())
                    self.assertEqual(err.getvalue(), "")
                else:
                    self.assertIn("not implemented", err.getvalue())

    def test_report_flush_never_executes_agent(self):
        with patch("gway_agent_ops.reporting.flush", return_value={"sent": 1, "pending": 0}) as flush:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["report", "--json"]), 0)
            self.assertIn('"sent":1', out.getvalue())
            flush.assert_called_once_with()

    def test_submit_malformed_label_metadata_denial(self):
        from gway_agent_ops.github_issues import IssueRejected
        with patch("gway_agent_ops.nonblocking.submit", side_effect=IssueRejected("invalid_issue_labels")):
            with contextlib.redirect_stdout(io.StringIO()) as response:
                rc = main(["submit", "owner/repo#2", "--at", "2026-10-21T20:17:23Z", "--execution-mode", "automatic", "--json"])
        self.assertEqual(rc, 1)
        self.assertIn("invalid_issue_labels", response.getvalue())
    def test_bad_ref_exit_code(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as result:
            main(["issue", "invalid"])
        self.assertEqual(result.exception.code, 2)

    def test_invalid_runtime_configuration_fails_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "runtime.env"
            path.write_text("UNSAFE=1\n")
            path.chmod(0o600)
            with patch("gway_agent_ops.environment.CONFIGURATION", path), \
                    patch.dict(os.environ, {}, clear=True), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(["issues", "--json"]), 1)
        self.assertIn("runtime_configuration_invalid", output.getvalue())

    def test_resume_cli_error_handlers_are_sanitized(self):
        import json
        import subprocess
        ref = "arthexis/example#1"
        at = "2026-10-13T01:00:00Z"
        for command, target, exc in (
            ("quota-resume-worker", "execute", ValueError("workspace_process_scan_unavailable")),
            ("quota-resume-worker", "execute", subprocess.TimeoutExpired(["private"], 1)),
            ("quota-resume-reconcile", "reconcile", ValueError("private detail")),
        ):
            with patch("gway_agent_ops.quota_resume."+target, side_effect=exc), contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(main([command, ref, "--at", at, "--generation", "1"]), 1)
                row = json.loads(err.getvalue())
                self.assertEqual(row["state"], "quota_resume_unconfirmed")
                self.assertNotIn("private", err.getvalue())
                if str(exc) == "workspace_process_scan_unavailable":
                    self.assertEqual(row["stage"], "workspace_fence")
