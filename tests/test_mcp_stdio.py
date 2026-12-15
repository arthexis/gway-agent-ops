"""MCP provider contract regression tests with scoped write tool."""
import unittest
import json
from unittest.mock import patch

from gway_agent_ops import mcp_stdio


class McpStdioTests(unittest.TestCase):
    def test_catalog_classifies_mutation(self):
        response = mcp_stdio.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = {tool["name"] for tool in response["result"]["tools"]}
        self.assertEqual(names, {"issues", "assignment_candidates", "status", "preview", "observe", "report", "submit",
                                 "reservation_cancel", "schedule", "scheduled_list", "scheduled_get", "schedule_cancel",
                                 "recurring_create", "recurring_list", "recurring_get",
                                 "recurring_pause", "recurring_resume", "recurring_cancel",
                                 "daily_health_create", "daily_health_status", "daily_health_pause", "daily_health_resume", "daily_health_cancel",
                                 "task_start", "task_cancel", "task_status", "task_list",
                                 "workspace_session_open", "workspace_session_status", "workspace_session_renew", "workspace_session_close"})
        writes = ("submit", "reservation_cancel", "schedule", "schedule_cancel", "recurring_create",
                  "recurring_pause", "recurring_resume", "recurring_cancel",
                  "daily_health_create", "daily_health_pause", "daily_health_resume", "daily_health_cancel", "task_start", "task_cancel",
                  "workspace_session_open", "workspace_session_renew", "workspace_session_close")
        self.assertTrue(all(tool["annotations"]["readOnlyHint"] == (tool["name"] not in writes)
                            for tool in response["result"]["tools"]))

    def test_assignment_candidates_reuses_pager_and_keeps_empty_continuation(self):
        with patch.object(mcp_stdio, "list_issue_page", return_value={
                "issues": [], "next_cursor": "continuation"}) as page:
            self.assertEqual(mcp_stdio.call_tool("assignment_candidates", {}),
                             {"issues": [], "next_cursor": "continuation"})
            page.assert_called_once_with(limit=25, cursor=None)
            page.reset_mock()
            reply = mcp_stdio.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": "assignment_candidates",
                                                 "arguments": {"limit": 10, "cursor": "next-page"}}})
            page.assert_called_once_with(limit=10, cursor="next-page")
            self.assertFalse(reply["result"].get("isError", False))

    def test_assignment_candidates_rejects_invalid_or_operational_arguments(self):
        with patch.object(mcp_stdio, "list_issue_page") as page:
            for args in ({"limit": True}, {"limit": 0}, {"limit": 51}, {"cursor": None},
                         {"cursor": "--not/a/cursor"}, {"cursor": "a" * 769},
                         {"path": "/tmp"}, {"ref": "owner/repo#1"}):
                with self.subTest(args=args), self.assertRaisesRegex(ValueError, "invalid_arguments"):
                    mcp_stdio.call_tool("assignment_candidates", args)
            page.assert_not_called()

    def test_assignment_candidates_returns_stable_cursor_error(self):
        from gway_agent_ops.github_issues import IssueRejected

        with patch.object(mcp_stdio, "list_issue_page", side_effect=IssueRejected("invalid_issue_cursor")):
            reply = mcp_stdio.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": "assignment_candidates",
                                                 "arguments": {"cursor": "expired"}}})
        self.assertTrue(reply["result"]["isError"])
        self.assertEqual(json.loads(reply["result"]["content"][0]["text"]),
                         {"error": "invalid_issue_cursor"})

    def test_reservation_cancel_uses_existing_release_without_extra_auth(self):
        args = {"ref": "arthexis/ocpp-reports#264",
                "at": "2026-11-19T21:16:50.159883Z"}
        with patch.object(mcp_stdio, "issue_release",
                          return_value={"state": "released"}) as release:
            self.assertEqual(mcp_stdio.call_tool("reservation_cancel", args),
                             {"state": "released"})
            release.assert_called_once_with(args["ref"], args["at"],
                                            pending_only=True)

    def test_reservation_cancel_never_reports_accepted_as_cancelled(self):
        args = {"ref": "arthexis/ocpp-reports#264",
                "at": "2026-11-19T21:16:50.159883Z"}
        with patch.object(mcp_stdio, "issue_release",
                          side_effect=ValueError("reservation_already_accepted")):
            reply = mcp_stdio.handle({"jsonrpc": "2.0", "id": 11,
                "method": "tools/call", "params": {
                    "name": "reservation_cancel", "arguments": args}})
        self.assertTrue(reply["result"]["isError"])
        self.assertEqual(json.loads(reply["result"]["content"][0]["text"]),
                         {"error": "reservation_already_accepted"})

    def test_cancel_invalid_input_never_reaches_release(self):
        with patch.object(mcp_stdio, "issue_release") as release:
            for args in ({}, {"ref": "bad", "at": "2026-11-19T20:00:00Z"},
                         {"ref": "owner/repo#1", "at": 13},
                         {"ref": "owner/repo#1", "at": "x", "extra": 1}):
                with self.subTest(args=args), self.assertRaises(ValueError):
                    mcp_stdio.call_tool("reservation_cancel", args)
            release.assert_not_called()

    def test_scheduled_mcp_routes_reuse_existing_scheduler_authority(self):
        # The federated gateway enforces gway:execute; the provider must not
        # invent a second per-principal authorization policy.
        from gway_agent_ops import scheduler
        cases = (
            ("schedule", {"ref": "arthexis/gway-agent-ops#80",
                          "run_at": "2026-11-20T16:00:00-06:00", "execution_mode": "automatic"},
             "create", {"schedule_id": "a" * 64}),
            ("schedule_cancel", {"schedule_id": "a" * 64},
             "cancel", {"state": "cancelled"}),
        )
        for name, arguments, target, expected in cases:
            with self.subTest(name=name), patch.object(scheduler, target,
                                                      return_value=expected) as action:
                response = mcp_stdio.handle({
                    "jsonrpc": "2.0", "id": 9, "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                })
                self.assertFalse(response["result"].get("isError", False))
                self.assertEqual(json.loads(response["result"]["content"][0]["text"]),
                                 expected)
                if name == "schedule":
                    action.assert_called_once_with(arguments["ref"], arguments["run_at"],
                                                   request_at=None, execution_mode="automatic")
                else:
                    action.assert_called_once_with(arguments["schedule_id"])

    def test_recurring_mcp_types_and_lifecycle(self):
        from gway_agent_ops import recurring_store
        definition_id = "a" * 64
        cases = (
            ("recurring_create", {"ref": "arthexis/ocpp-csms#346", "every": "1h", "execution_mode": "automatic"},
             "define", {"id": definition_id}),
            ("recurring_get", {"definition_id": definition_id},
             "get", {"id": definition_id}),
            ("recurring_pause", {"definition_id": definition_id},
             "transition", {"state": "paused"}),
            ("recurring_resume", {"definition_id": definition_id},
             "transition", {"state": "active"}),
            ("recurring_cancel", {"definition_id": definition_id},
             "transition", {"state": "cancelled"}),
        )
        for name, args, target, expected in cases:
            with self.subTest(name=name), patch.object(recurring_store, target,
                                                      return_value=expected):
                response = mcp_stdio.handle({"jsonrpc": "2.0", "id": 5,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": args}})
                self.assertFalse(response["result"].get("isError"))
                self.assertEqual(json.loads(response["result"]["content"][0]["text"]), expected)
        invalid = mcp_stdio.handle({"jsonrpc": "2.0", "id": 6,
            "method": "tools/call",
            "params": {"name": "recurring_create", "arguments": {
                "ref": "arthexis/ocpp-csms#346", "every": 123, "execution_mode": "automatic"}}})
        self.assertTrue(invalid["result"]["isError"])

    def test_submit_missing_arguments_cannot_be_called(self):
        result = mcp_stdio.handle({"jsonrpc": "2.0", "id": 2,
                                   "method": "tools/call",
                                   "params": {"name": "submit", "arguments": {}}})
        self.assertTrue(result["result"]["isError"])

    def test_status_exposes_independent_budget_windows(self):
        admission = {"state": "idle", "available": True, "active_issue": None, "active_at": None}
        five_hour = {"remaining_percent": 42, "resets_at": "2026-11-09T08:00:00Z",
                     "source": "codex_session_rate_limits", "observed_at": "2026-11-09T03:00:00Z",
                     "available": True}
        with patch.object(mcp_stdio, "admission_status", return_value=admission), \
             patch.object(mcp_stdio, "read_budgets", return_value={"five_hour": five_hour, "weekly": None}):
            response = mcp_stdio.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                         "params": {"name": "status", "arguments": {}}})
        data = json.loads(response["result"]["content"][0]["text"])
        self.assertEqual(data["admission"], admission)
        self.assertFalse(data["active"])
        self.assertEqual(data["budget"]["five_hour"], five_hour)
        self.assertFalse(data["budget"]["weekly"]["available"])
        self.assertIsNone(data["budget"]["weekly"]["remaining_percent"])

    def test_status_with_unavailable_budgets(self):
        with patch.object(mcp_stdio, "admission_status", return_value={"state": "busy", "available": False}), \
             patch.object(mcp_stdio, "read_budgets", return_value={"five_hour": None, "weekly": None}):
            data = mcp_stdio.call_tool("status", {})
        self.assertTrue(data["active"])
        self.assertIsNone(data["budget"]["five_hour"]["remaining_percent"])
        self.assertIsNone(data["budget"]["weekly"]["remaining_percent"])

    def test_preview_requires_exact_ref(self):
        result = mcp_stdio.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                   "params": {"name": "preview", "arguments": {"ref": "../secret"}}})
        self.assertTrue(result["result"]["isError"])

    def test_safe_error_classification(self):
        from gway_agent_ops.github_issues import IssueRejected
        from gway_agent_ops.executor import ExecutionError
        cases = [
            (IssueRejected("repository_not_allowed"), "repository_not_allowed"),
            (ExecutionError("repository_allowlist_missing"), "repository_allowlist_missing"),
            (IssueRejected("github_unavailable"), "github_unavailable"),
            (RuntimeError("token=secret"), "provider_unavailable"),
        ]
        for exc, code in cases:
            with self.subTest(code=code):
                with patch.object(mcp_stdio, "call_tool", side_effect=exc):
                    response = mcp_stdio.handle({"jsonrpc": "2.0", "id": 6,
                        "method": "tools/call", "params": {"name": "issues", "arguments": {}}})
                result = response["result"]
                self.assertTrue(result["isError"])
                self.assertEqual(json.loads(result["content"][0]["text"]), {"error": code})
                self.assertNotIn("secret", str(result))

    def test_initialize_and_notification(self):
        init = mcp_stdio.handle({"jsonrpc": "2.0", "id": 5, "method": "initialize"})
        self.assertEqual(init["result"]["serverInfo"]["name"], "gway-agent-ops")
        self.assertIsNone(mcp_stdio.handle({"jsonrpc": "2.0",
                                            "method": "notifications/initialized"}))


if __name__ == "__main__":
    unittest.main()


def test_transport_trace_is_separate_from_caller_arguments():
    rid = "a"*32
    args = {"ref":"arthexis/example#1", "at":"2026-10-13T15:00:00Z", "execution_mode":"automatic"}
    request = {"jsonrpc":"2.0","id":rid,"method":"tools/call",
               "params":{"name":"submit","arguments":args}}
    with patch.object(mcp_stdio,"issue_submit",return_value={"state":"requested"}) as submit:
        result = mcp_stdio.handle(request)
        submit.assert_called_once_with(args["ref"],args["at"],source="remote-api",
                                        trigger="mcp-submit",execution_mode="automatic",trace_id=rid)
    assert json.loads(result["result"]["content"][0]["text"])["mcp_trace_id"] == rid
    request["params"]["arguments"] = {**args, "trace_id":"b"*32}
    with patch.object(mcp_stdio,"issue_submit") as submit:
        assert mcp_stdio.handle(request)["result"]["isError"]
        submit.assert_not_called()


class ObserveSummaryMcpTests(unittest.TestCase):
    def test_explicit_boolean_does_not_change_legacy(self):
        from unittest.mock import patch
        from gway_agent_ops import mcp_stdio
        args = {"ref": "arthexis/example#3", "at": "2026-10-13T15:00:00Z"}
        with patch.object(mcp_stdio, "observe") as full, patch.object(mcp_stdio, "observe_summary") as summary:
            self.assertIs(mcp_stdio.call_tool("observe", args), full.return_value)
            self.assertIs(mcp_stdio.call_tool("observe", {**args, "summary_only": False}), full.return_value)
            self.assertIs(mcp_stdio.call_tool("observe", {**args, "summary_only": True}), summary.return_value)
            with self.assertRaisesRegex(ValueError, "invalid_arguments"):
                mcp_stdio.call_tool("observe", {**args, "summary_only": 1})
