"""MCP stdio provider owned by AgentOps.

GWay Remote authenticates and authorizes federated tool calls; this provider
preserves live issue, approval, and execution gates.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

from .admission_status import status as admission_status
from .codex_budget import read_display_budgets as read_budgets
from .contracts import status_data
from .noninteractive import EXECUTION_MODE_SCHEMA, require_execution_mode
from .executor import ExecutionError, preview as issue_preview
from .issue_views import list_issue_page, list_issues
from .github_issues import IssueRejected
from .github_search import ASSIGNMENT_LIMIT, CURSOR_FORM, MAX_ASSIGNMENT_LIMIT
from .observation import observe, observe_summary
from .list_paging import PAGE_PROPERTIES, RECURRING_SECTIONS
from .nonblocking import submit as issue_submit, release as issue_release
from .result_recovery import report as recover_report
from .task_list_contract import TASK_LIST_CURSOR, TASK_LIST_MAX

MAX_MESSAGE = 65536
REF = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9][0-9]*$")
TOOLS = (
    {"name": "issues", "description": "List trusted issues and eligibility without dispatch.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "assignment_candidates",
     "description": "Read one page of open issues available to send from this node. Excludes locally submitted issues. Use next_cursor with the same limit; null means done, even if a page is empty.",
     "inputSchema": {"type": "object", "properties": {
         "limit": {"type": "integer", "minimum": 1, "maximum": MAX_ASSIGNMENT_LIMIT,
                   "default": ASSIGNMENT_LIMIT},
         "cursor": {"type": "string", "minLength": 1, "maxLength": 768,
                    "pattern": r"^[A-Za-z0-9_-]+$"},
     }, "additionalProperties": False}},
    {"name": "status", "description": "Inspect AgentOps admission state without dispatch.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "preview", "description": "Preview the trusted issue prompt; does not execute.",
     "inputSchema": {"type": "object", "properties": {"ref": {"type": "string"}},
                     "required": ["ref"], "additionalProperties": False}},
    {"name": "submit", "description": "Request one trusted issue with frozen UTC identity; requires gway:execute.",
     "inputSchema": {"type": "object", "properties": {"ref": {"type": "string"},
                     "at": {"type": "string"}}, "required": ["ref", "at"],
                     "additionalProperties": False}, "annotations": {"readOnlyHint": False}},
    {"name": "reservation_cancel",
     "description": "Cancel an unaccepted issue reservation after verifying its systemd worker is stopped; requires gway:execute. Never cancels running or accepted work.",
     "inputSchema": {"type": "object", "properties": {"ref": {"type": "string"},
                     "at": {"type": "string"}}, "required": ["ref", "at"],
                     "additionalProperties": False}, "annotations": {"readOnlyHint": False}},
    {"name": "schedule", "description": "Persist a future one-shot issue invocation; requires gway:execute.",
     "inputSchema": {"type": "object", "properties": {"ref": {"type": "string"},
                     "run_at": {"type": "string"}, "at": {"type": "string"}}, "required": ["ref", "run_at"],
                     "additionalProperties": False}},
    {"name": "scheduled_list", "description": "List scheduled tasks without dispatch. Set limit to page; pass next_cursor to continue.",
     "inputSchema": {"type": "object", "properties": PAGE_PROPERTIES, "additionalProperties": False},
     "annotations": {"readOnlyHint": True}},
    {"name": "scheduled_get", "description": "Read a schedule by opaque identifier.",
     "inputSchema": {"type": "object", "properties": {"schedule_id": {"type": "string"}},
                     "required": ["schedule_id"], "additionalProperties": False}},
    {"name": "schedule_cancel", "description": "Cancel an unclaimed schedule; requires gway:execute.",
     "inputSchema": {"type": "object", "properties": {"schedule_id": {"type": "string"}},
                     "required": ["schedule_id"], "additionalProperties": False}},
    {"name": "recurring_create", "description": "Define a PAUSED recurring policy; requires gway:execute.", 
     "inputSchema": {"type": "object", "properties": {
         "ref": {"type": "string"}, "every": {"type": "string"},
         "title_prefix": {"type": "string"}, "title_regex": {"type": "string"},
         "max_runs": {"type": "integer"}, "no_progress_limit": {"type": "integer"}},
         "required": ["ref", "every"], "additionalProperties": False}},
    {"name": "recurring_list", "description": "Read recurring state. Set section to page definitions, issues or audit; pass next_cursor with that section to continue.",
     "inputSchema": {"type": "object", "properties": {**PAGE_PROPERTIES, "section": {"type": "string", "enum": list(RECURRING_SECTIONS)}}, "additionalProperties": False},
     "annotations": {"readOnlyHint": True}},
    {"name": "recurring_get", "description": "Read recurring definition.",
     "inputSchema": {"type": "object", "properties": {"definition_id": {"type": "string"}},
                     "required": ["definition_id"], "additionalProperties": False}},
    {"name": "recurring_pause", "description": "Pause a recurring policy; requires gway:execute.",
     "inputSchema": {"type": "object", "properties": {"definition_id": {"type": "string"}},
                     "required": ["definition_id"], "additionalProperties": False}},
    {"name": "recurring_resume", "description": "Activate a recurring policy; requires gway:execute.",
     "inputSchema": {"type": "object", "properties": {"definition_id": {"type": "string"}},
                     "required": ["definition_id"], "additionalProperties": False}},
    {"name": "recurring_cancel", "description": "Permanently cancel a recurring policy; requires gway:execute.",
     "inputSchema": {"type": "object", "properties": {"definition_id": {"type": "string"}},
                     "required": ["definition_id"], "additionalProperties": False}},
    {"name": "report", "description": "Recover validated delivered findings for a frozen issue invocation; GitHub read-only.",
     "inputSchema": {"type": "object", "properties": {"ref": {"type": "string"},
                     "at": {"type": "string"}}, "required": ["ref", "at"],
                     "additionalProperties": False}},
    {"name": "observe", "description": "Observe an existing frozen issue invocation. Use summary_only=true for state and delivery without the report.",
     "inputSchema": {"type": "object", "properties": {"ref": {"type": "string"},
                     "at": {"type": "string"}, "summary_only": {"type": "boolean", "default": False}},
                     "required": ["ref", "at"],
                     "additionalProperties": False}},
)
TOOLS = tuple({**tool, "annotations": {"readOnlyHint": tool["name"] not in (
    "submit", "reservation_cancel", "schedule", "schedule_cancel", "recurring_create",
    "recurring_pause", "recurring_resume", "recurring_cancel")}} for tool in TOOLS)
TOOLS += tuple({"name": "daily_health_"+op,
    "description": "Daily health "+op+("; requires gway:execute" if op != "status" else "; read-only"),
    "inputSchema": {"type":"object","properties":{},"additionalProperties":False},
    "annotations":{"readOnlyHint":op == "status"}} for op in ("create","status","pause","resume","cancel"))
# Existing trusted federation enforces execute scope; owner overrides may restrict it.
TOOLS += (
    {"name": "task_start", "description": "Queue an approved typed background task; compute uses a recipe ID as source and approval digest as sha256. Requires gway:execute.",
     "inputSchema": {"type": "object", "properties": {
         "operation": {"type": "string", "enum": ["download", "extract", "compute"]},
         "source": {"type": "string"}, "target": {"type": "string"},
         "task_id": {"type": "string"}, "policy": {"type": "object"},
         "sha256": {"type": "string"}, "extract": {"type": "boolean"}},
         "required": ["operation", "source", "target", "task_id"], "additionalProperties": False},
     "annotations": {"readOnlyHint": False}},
    {"name": "task_status", "description": "Read a background task receipt.",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}},
         "required": ["task_id"], "additionalProperties": False}, "annotations": {"readOnlyHint": True}},
    {"name": "task_list", "description": (
        "List recent background task receipts. Supply a limit for a page and pass back next_cursor."
     ), "inputSchema": {"type": "object", "properties": {
         "limit": {"type": "integer", "minimum": 1, "maximum": TASK_LIST_MAX},
         "cursor": {"type": "string", "pattern": f"^{TASK_LIST_CURSOR}$"}},
         "additionalProperties": False}, "annotations": {"readOnlyHint": True}},
    {"name": "task_cancel", "description": "Request background task cancellation; requires gway:execute.",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}},
         "required": ["task_id"], "additionalProperties": False}, "annotations": {"readOnlyHint": False}},
)
# Session identifiers are correlation IDs, not additional credentials.
TOOLS += tuple({
    "name": "workspace_session_"+op,
    "description": "Persistent repository session "+op+"; requires gway:execute for changes.",
    "inputSchema": {"type":"object","properties":{
        "session_id":{"type":"string","pattern":"^[0-9a-f]{32}$"},
        **({"repository":{"type":"string"}} if op=="open" else {}),
        **({"ttl":{"type":"integer","minimum":1,"maximum":86400}} if op in ("open","renew") else {})},
        "required":["session_id"]+(["repository"] if op=="open" else []),
        "additionalProperties":False},
    "annotations":{"readOnlyHint":op=="status"}
} for op in ("open","status","renew","close"))
MODE_TOOLS = frozenset({"submit", "schedule", "recurring_create", "preview"})
TOOLS = tuple(
    {**tool, "inputSchema": {**tool["inputSchema"],
        "properties": {**tool["inputSchema"]["properties"],
                       "execution_mode": EXECUTION_MODE_SCHEMA},
        "required": [*tool["inputSchema"].get("required", ()), "execution_mode"]}}
    if tool["name"] in MODE_TOOLS else tool for tool in TOOLS)
SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}


def _incoming_at(at):
    """Only a new public submission can replace a pre-cut request time."""
    from .dispatch import DEFAULT_STATE, timestamp
    from .restore_issue import predates_cut
    if type(at) is not str:
        raise ValueError("invalid_timestamp")
    return timestamp() if predates_cut(DEFAULT_STATE, at) else at


def call_tool(name, args, *, trace_id=None):
    if trace_id is not None and (type(trace_id) is not str or not re.fullmatch(r"[0-9a-f]{32}", trace_id)):
        raise ValueError("invalid_arguments")
    schema = SCHEMAS.get(name)
    if schema is None or type(args) is not dict:
        raise ValueError("invalid_tool")
    if not set(args).issubset(schema.get("properties", {})):
        raise ValueError("invalid_arguments")
    if name in MODE_TOOLS:
        require_execution_mode(args.get("execution_mode"))
    if not set(schema.get("required", ())).issubset(args):
        raise ValueError("invalid_arguments")
    if "ref" in args and (type(args["ref"]) is not str or not REF.fullmatch(args["ref"])):
        raise ValueError("invalid_issue_ref")
    if name.startswith("workspace_session_"):
        from . import workspace_sessions as sessions
        op=name.removeprefix("workspace_session_")
        if op=="open":
            return sessions.open_session(args["session_id"],args["repository"],ttl=args.get("ttl",1800))
        if op=="renew":
            return sessions.renew(args["session_id"],ttl=args.get("ttl",1800))
        return (sessions.status if op=="status" else sessions.close)(args["session_id"])
    if name.startswith("task_"):
        from . import background
        from pathlib import Path
        if name in ("task_start", "task_cancel"):
            background.require_remote_enabled()
        if name == "task_start":
            if (type(args["task_id"]) is not str or not background.ID.fullmatch(args["task_id"])
                    or type(args["target"]) is not str or not Path(args["target"]).is_absolute()
                    or (args["operation"] == "extract" and
                        (type(args["source"]) is not str or not Path(args["source"]).is_absolute()))):
                raise ValueError("invalid_arguments")
            return background.start(**args)
        if name == "task_list":
            if ("limit" in args and args["limit"] is None) or ("cursor" in args and args["cursor"] is None):
                raise ValueError("invalid_arguments")
            return background.list_tasks(**args)
        if name == "task_status":
            return background.status(args["task_id"])
        return background.cancel(args["task_id"])
    if name == "issues":
        return {"issues": list_issues()}
    if name == "assignment_candidates":
        limit = args.get("limit", ASSIGNMENT_LIMIT)
        cursor = args.get("cursor")
        if (type(limit) is not int or not 1 <= limit <= MAX_ASSIGNMENT_LIMIT
                or ("cursor" in args and (type(cursor) is not str or not CURSOR_FORM.fullmatch(cursor)))):
            raise ValueError("invalid_arguments")
        return list_issue_page(limit=limit, cursor=cursor)
    if name == "status":
        admission = admission_status(display_snapshot=True)
        data = status_data(active=not admission["available"], **read_budgets())
        data["admission"] = admission
        from .pickup_activation import status as pickup_status
        data["pickup"] = pickup_status()
        from .coordination import coordination_status
        data["coordination"] = coordination_status()
        return data
    if name == "preview":
        return {**issue_preview(args["ref"]), "execution_mode": args["execution_mode"]}
    if name == "submit":
        return issue_submit(args["ref"], _incoming_at(args["at"]),
                            source="remote-api", trigger="mcp-submit",
                            execution_mode=args["execution_mode"],
                            **({"trace_id": trace_id} if trace_id else {}))
    if name == "reservation_cancel":
        if type(args["at"]) is not str:
            raise ValueError("invalid_timestamp")
        return issue_release(args["ref"], args["at"], pending_only=True)
    if name in ("scheduled_list", "recurring_list") and any(value is None for value in args.values()):
        raise ValueError("invalid_arguments")
    if name in ("schedule", "scheduled_list", "scheduled_get", "schedule_cancel"):
        from . import scheduler
        if name == "schedule":
            if type(args["run_at"]) is not str:
                raise ValueError("invalid_run_at")
            return scheduler.create(args["ref"], args["run_at"], request_at=_incoming_at(args["at"]) if "at" in args else None,
                                    execution_mode=args["execution_mode"],
                                    **({"trace_id": trace_id} if trace_id else {}))
        if name == "scheduled_list":
            return scheduler.list_schedule_page(**args) if args else {"schedules": scheduler.list_schedules()}
        if name == "scheduled_get":
            return scheduler.inspect(args["schedule_id"])
        return scheduler.cancel(args["schedule_id"])
    if name.startswith("daily_health_"):
        import socket
        from . import daily_health_store as daily
        op = name.removeprefix("daily_health_")
        if op != "status" and socket.gethostname() != "gway-001":
            raise ValueError("wrong_node")
        return daily.inspect() if op == "status" else daily.create() if op == "create" else daily.transition(op)
    if name.startswith("recurring_"):
        from . import recurring_store
        if name == "recurring_create":
            return recurring_store.define(args["ref"], args["every"],
                title_prefix=args.get("title_prefix"), title_regex=args.get("title_regex"),
                max_runs=args.get("max_runs", 100),
                no_progress_limit=args.get("no_progress_limit", 3),
                execution_mode=args["execution_mode"])
        if name == "recurring_list":
            if args:
                if "section" not in args:
                    raise ValueError("invalid_arguments")
                return recurring_store.list_page(**args)
            return recurring_store.snapshot(path=recurring_store.default_ledger_path())
        if name == "recurring_get":
            return recurring_store.get(args["definition_id"])
        return recurring_store.transition(args["definition_id"],
            name.removeprefix("recurring_"))
    if name == "report":
        if type(args["at"]) is not str:
            raise ValueError("invalid_timestamp")
        return recover_report(args["ref"], args["at"])
    if name == "observe":
        if type(args["at"]) is not str:
            raise ValueError("invalid_timestamp")
        summary_only = args.get("summary_only", False)
        if type(summary_only) is not bool:
            raise ValueError("invalid_arguments")
        return (observe_summary if summary_only else observe)(args["ref"], args["at"])
    raise ValueError("invalid_tool")


_SAFE_CODES = frozenset({
    "repository_allowlist_missing", "invalid_repository_allowlist",
    "repository_not_allowed", "github_unavailable", "issue_not_open",
    "not_an_issue", "creator_not_allowed", "target_label_missing",
    "invalid_issue_ref", "invalid_arguments", "invalid_tool",
    "invalid_timestamp", "invalid_github_response", "invalid_issue",
    "invalid_issue_labels", "repository_mismatch", "issue_mismatch",
    "agent_cli_not_found", "agent_workspace_not_configured",
    "agent_workspace_unavailable", "agent_workspace_unsafe",
    "agent_systemd_run_unavailable", "agent_user_bus_unavailable",
    "reservation_already_accepted", "request_not_found", "execution_active",
    "unit_stop_unconfirmed", "unit_inactive_unconfirmed",
    "invalid_run_at", "timezone_required", "run_at_out_of_range",
    "invalid_list_cursor", "list_page_too_large", "list_page_key_unavailable",
    "invalid_schedule_id", "schedule_not_found", "schedule_not_cancellable",
    "coordination_unavailable",
    "invalid_recurring_target", "invalid_recurring_interval",
    "recurring_interval_out_of_range", "unsafe_title_regex",
    "selector_required", "selector_conflict", "title_prefix_required",
    "workspace_session_invalid", "workspace_session_not_enabled", "workspace_session_not_active",
    "workspace_session_request_changed", "workspace_session_retired", "workspace_session_ttl_invalid",
    "workspace_session_identity_conflict", "workspace_session_history_full",
    "invalid_execution_mode", "invalid_definition_id", "definition_not_found", "invalid_max_runs",
    "invalid_no_progress_limit", "recurring_cancelled", "recurring_identity_conflict",
})


_ASSIGNMENT_ERRORS = frozenset({"invalid_issue_cursor", "issue_search_incomplete", "issue_receipts_unavailable"})


def _safe_error(exc, *, tool=None):
    """Stable machine-readable error without exception text or credentials."""
    code = getattr(exc, "code", None)
    from .background import TaskError
    if type(exc) is TaskError:
        code = str(exc)
        # TaskError is raised only with fixed internal codes, not remote text.
        return {"content": [{"type": "text", "text": json.dumps({"error": code})}], "isError": True}
    if code is None and type(exc) is ValueError:
        code = str(exc)
    if code not in _SAFE_CODES and not (tool == "assignment_candidates" and code in _ASSIGNMENT_ERRORS):
        code = "provider_unavailable"
    return {"content": [{"type": "text", "text": json.dumps({"error": code})}],
            "isError": True}


def _installed_revision():
    """Identify the immutable environment containing this running provider."""
    prefix = Path(sys.prefix).resolve()
    if (prefix.parent.name == "releases" and re.fullmatch(r"[a-f0-9]{40}", prefix.name)
            and Path(__file__).resolve().is_relative_to(prefix)):
        return prefix.name
    return None


def handle(request):
    if type(request) is not dict or request.get("jsonrpc") != "2.0":
        raise ValueError("invalid_request")
    method = request.get("method")
    if method == "notifications/initialized":
        return None
    if "id" not in request:
        raise ValueError("invalid_request")
    if method == "initialize":
        result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "gway-agent-ops", "version": "1"}}
        if revision := _installed_revision():
            result["serverInfo"]["releaseSha"] = revision
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": list(TOOLS)}
    elif method == "tools/call":
        params = request.get("params")
        if type(params) is not dict or type(params.get("name")) is not str:
            raise ValueError("invalid_arguments")
        try:
            rid = request["id"]
            trace_id = rid if type(rid) is str and re.fullmatch(r"[0-9a-f]{32}", rid) else None
            data = call_tool(params["name"], params.get("arguments", {}),
                             **({"trace_id": trace_id} if trace_id else {}))
            if trace_id and isinstance(data, dict):
                data = {**data, "mcp_trace_id": trace_id}
            result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]}
        except (ValueError, RuntimeError, OSError) as exc:
            result = _safe_error(exc, tool=params["name"])
    else:
        raise ValueError("method_not_found")
    return {"jsonrpc": "2.0", "id": request["id"], "result": result}


def main():
    # stdio protocol: stdout is exclusively JSON-RPC, never diagnostics.
    for raw in sys.stdin.buffer:
        if len(raw) > MAX_MESSAGE:
            continue
        try:
            request = json.loads(raw)
            reply = handle(request)
        except (ValueError, TypeError, UnicodeError):
            reply = {"jsonrpc": "2.0", "id": None,
                     "error": {"code": -32600, "message": "Invalid request"}}
        if reply is not None:
            encoded = json.dumps(reply, ensure_ascii=False, separators=(",", ":"))
            if len(encoded.encode("utf-8")) > MAX_MESSAGE:
                encoded = json.dumps({"jsonrpc": "2.0", "id": reply.get("id"),
                                      "error": {"code": -32603, "message": "Response too large"}})
            sys.stdout.write(encoded + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
