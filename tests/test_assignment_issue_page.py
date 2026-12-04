"""Bounded Assignments pages using only synthetic issue and receipt fixtures."""
from contextlib import redirect_stdout
from hashlib import sha256
import io
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from gway_agent_ops import cli
from gway_agent_ops.github_issues import IssueRejected
from gway_agent_ops.issue_views import list_issue_page


NOW = 1767225600  # 2026-01-01T00:00:00Z
AT = "2025-12-01T00:00:00.000000Z"


def issue(n, *, labels=(), repository="arthexis/example", **overrides):
    return {"number": n, "state": "open", "repository_url":
            "https://api.github.com/repos/" + repository,
            "user": {"login": "arthexis"}, "title": f"Example {n}", "comments": 0,
            "created_at": "2025-12-01T00:00:00Z",
            "labels": [{"name": label} for label in labels], **overrides}


class AssignmentPageTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.calls = []

    def run_page(self, items, total, *, incomplete=False, now=NOW, **opts):
        def runner(argv, **kwargs):
            self.assertEqual(argv[:2], ["gh", "api"])
            self.assertNotIn("GH_TOKEN", kwargs["env"])
            self.assertNotIn("GITHUB_TOKEN", kwargs["env"])
            self.calls.append(parse_qs(urlparse(argv[2]).query))
            data = {"items": items, "total_count": total, "incomplete_results": incomplete}
            return subprocess.CompletedProcess(argv, 0, json.dumps(data), "")
        args = {"allowed_repositories": ("arthexis/example", "a/repo", "z/repo")} | opts
        return list_issue_page(state_dir=self.root, runner=runner, clock=lambda: now, **args)

    def test_one_upstream_page_and_preserved_order_even_over_old_300_cap(self):
        rows = [issue(n, repository=("z/repo" if n % 2 else "a/repo")) for n in range(80, 55, -1)]
        first = self.run_page(rows, 355)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["page"], ["1"])
        self.assertEqual(self.calls[0]["per_page"], ["25"])
        self.assertEqual(self.calls[0]["sort"], ["created"])
        self.assertEqual(self.calls[0]["order"], ["desc"])
        self.assertIn("created:<=2026-01-01T00:00:00Z", self.calls[0]["q"][0])
        self.assertEqual([r["number"] for r in first["issues"]], list(range(80, 55, -1)))
        second = self.run_page(rows, 355, cursor=first["next_cursor"], now=NOW + 10)
        self.assertIsNotNone(second["next_cursor"])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[1]["page"], ["2"])
        self.assertEqual(self.calls[1]["q"], self.calls[0]["q"])

    def test_empty_filtered_page_has_continuation_unless_at_end(self):
        first = self.run_page([issue(2, labels=("gway-1000",))], 2, limit=1, node_filter="unassigned")
        self.assertEqual(first["issues"], [])
        self.assertTrue(first["next_cursor"])
        second = self.run_page([issue(1, labels=("bug",))], 2, limit=1,
                               node_filter="unassigned", cursor=first["next_cursor"])
        self.assertEqual([r["number"] for r in second["issues"]], [1])
        self.assertIsNone(second["next_cursor"])
        self.assertNotIn("no:label", self.calls[0]["q"][0])

    def test_exact_label_qualifiers_and_independent_scope_validation(self):
        first = self.run_page([issue(5, labels=("gway-005", "help wanted"))], 2,
                              limit=1, node_filter="gway-005", issue_label="help wanted")
        query = self.calls[0]["q"][0]
        self.assertIn('label:gway-005 label:"help wanted"', query)
        for change in ({"limit": 2}, {"node_filter": "gway-001"}, {"issue_label": "bug"},
                       {"now": NOW + 901}, {"now": NOW - 1}):
            with self.subTest(change=change), self.assertRaisesRegex(IssueRejected, "invalid_issue_cursor"):
                self.run_page([], 0, **({"limit": 1, "node_filter": "gway-005",
                    "issue_label": "help wanted", "cursor": first["next_cursor"]} | change))
        self.assertEqual(len(self.calls), 1)

    def test_invalid_input_and_cursor_are_rejected_before_search(self):
        for args in ({"limit": 51}, {"limit": True}, {"issue_label": 'test" is:pr'},
                     {"node_filter": "gway-005 is:pr"}, {"creator": "other"}):
            with self.subTest(args=args), self.assertRaisesRegex(IssueRejected, "invalid_issue_search"):
                self.run_page([], 0, **args)
        for cursor in ("?", "abc=", "a" * 769, "e30", "W10", "null", 1):
            with self.subTest(cursor=cursor), self.assertRaisesRegex(IssueRejected, "invalid_issue_cursor"):
                self.run_page([], 0, cursor=cursor)
        self.assertEqual(self.calls, [])

    def test_submitted_by_actual_local_receipts_not_label(self):
        self.root.joinpath("accepted.jsonl").write_text(
            json.dumps({"issue": "ARTHEXIS/example#4", "at": AT}) + "\n")
        requests = self.root / "requests"
        requests.mkdir()
        ref = "arthexis/example#3"
        marker = requests / (sha256((ref + "\n" + AT).encode()).hexdigest() + ".json")
        marker.write_text(json.dumps({"issue": ref, "at": AT, "state": "requested"}))
        first = self.run_page([issue(4), issue(3)], 3, limit=2)
        self.assertEqual(first["issues"], [])
        second = self.run_page([issue(2, labels=("gway-001",))], 3, limit=2,
                               cursor=first["next_cursor"])
        self.assertEqual([r["number"] for r in second["issues"]], [2])
        marker.rename(requests / "malformed.json")
        with self.assertRaisesRegex(IssueRejected, "issue_receipts_unavailable"):
            self.run_page([issue(4), issue(3)], 2, limit=2)

    def test_invalid_search_scope_rows_and_incomplete_pages_fail_closed(self):
        untrusted = (issue(1, user={"login": "other"}), issue(1, pull_request={}),
                     issue(1, state="closed"), issue(1, comments=-1),
                     issue(1, repository="../example"), issue(1, created_at="2026-01-02T00:00:00Z"))
        for row in untrusted:
            with self.subTest(row=row), self.assertRaises(IssueRejected):
                self.run_page([row], 1)
        with self.assertRaises(IssueRejected):
            self.run_page([issue(1), issue(1)], 2)
        for items, count, flag in (([issue(1)], 2, False), ([], 0, True), ([issue(1)], 1001, False)):
            with self.subTest(count=count, flag=flag), self.assertRaisesRegex(IssueRejected, "issue_search_incomplete"):
                self.run_page(items, count, incomplete=flag)

    def test_cli_json_envelope(self):
        expected = {"issues": [], "next_cursor": "opaque"}
        with (patch.dict("os.environ", {"GWAY_AGENT_ALLOWED_REPOS": "arthexis/example"}),
              patch("gway_agent_ops.issue_views.list_issue_page", return_value=expected) as load):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli.main(["issues-page", "--limit", "15", "--cursor",
                                           "token", "--node-filter", "gway-001", "--issue-label",
                                           "help wanted", "--json"]), 0)
        self.assertEqual(json.loads(output.getvalue())["data"], expected)
        load.assert_called_once_with(allowed_repositories=("arthexis/example",), limit=15,
                                     cursor="token", node_filter="gway-001", issue_label="help wanted")

    def test_out_of_scope_repositories_never_project_and_keep_continuation(self):
        allowed = ("ARTHEXIS/example", "a/repo")
        first = self.run_page([issue(2, repository="other/private", title="private title",
                                     labels=("private label",))], 2,
                              limit=1, allowed_repositories=allowed)
        self.assertEqual(first["issues"], [])
        self.assertIsNotNone(first["next_cursor"])
        self.assertNotIn("private", json.dumps(first))
        for changed in (("other/private",), ("arthexis/example",), ("arthexis/example", "a/repo", "z/repo")):
            with self.subTest(changed=changed), self.assertRaisesRegex(IssueRejected, "invalid_issue_cursor"):
                self.run_page([], 0, limit=1, cursor=first["next_cursor"],
                              allowed_repositories=changed)
        self.assertEqual(len(self.calls), 1)
        second = self.run_page([issue(1, repository="arthexis/example")], 2,
                              limit=1, cursor=first["next_cursor"],
                              allowed_repositories=("a/repo", "arthexis/example", "a/repo"))
        self.assertEqual([r["number"] for r in second["issues"]], [1])
        self.assertIsNone(second["next_cursor"])

    def test_invalid_authorized_repository_scope_never_queries_github(self):
        for scope in (None, (), ("*",), ("arthexis/../other",), ("arthexis/other repo:x/y",),
                      ("arthexis/example", ""), (5,)):
            with self.subTest(scope=scope), self.assertRaisesRegex(
                    IssueRejected, "issue_repository_allowlist_unavailable"):
                self.run_page([], 0, allowed_repositories=scope)
        self.assertEqual(self.calls, [])

    def test_cli_requires_configured_repository_scope(self):
        for invalid_env in ({}, {"GWAY_AGENT_ALLOWED_REPOS": ""},
                            {"GWAY_AGENT_ALLOWED_REPOS": "arthexis/example,other/*"}):
            with self.subTest(env=invalid_env), patch.dict("os.environ", invalid_env, clear=True):
                output = io.StringIO()
                with patch("gway_agent_ops.issue_views.list_issue_page") as read, redirect_stdout(output):
                    self.assertEqual(cli.main(["issues-page", "--json"]), 1)
                read.assert_not_called()
                error = json.loads(output.getvalue())["error"]
                self.assertEqual(error["code"], "issue_repository_allowlist_unavailable")
