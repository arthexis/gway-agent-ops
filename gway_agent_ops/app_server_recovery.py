"""Read-only reconciliation of exact managed App Server dispatch evidence.

A fresh local server can read persisted history, not prove the original worker
or its descendants are dead. Never resume, interrupt, replay, settle a report,
or release a reservation based on this read.
"""
from pathlib import Path
import subprocess
import time

from .adaptive_budget import context_id
from .app_server_journal import Journal, TERMINAL
from .app_server_events import lifecycle_event
from .app_server_transport import Wire, _rpc, initialize, verify_version
from .managed_app_server import _stop
from .runtime import runtime_context, resolve_codex_binary

MAX_HISTORY_BYTES = 4 * 1024 * 1024
TIMEOUT_SECONDS = 15


def project(row, reply):
    """Return a fixed, redacted outcome for the exact persisted turn only."""
    thread = reply.get("thread") if type(reply) is dict else None
    if type(thread) is not dict or thread.get("id") != row["thread_id"] or thread.get("ephemeral") is not False:
        return {"state": "thread_mismatch"}
    try:
        cwd = Path(thread["cwd"])
        if not cwd.is_absolute() or str(cwd.resolve(strict=True)) != row["workspace"]:
            return {"state": "workspace_mismatch"}
    except (OSError, ValueError, TypeError, KeyError):
        return {"state": "workspace_mismatch"}
    turns = thread.get("turns")
    if type(turns) is not list or any(type(t) is not dict for t in turns):
        return {"state": "turn_history_unavailable"}
    matches = [t for t in turns if t.get("id") == row["turn_id"]]
    if len(matches) != 1:
        return {"state": "turn_missing_or_ambiguous"}
    turn = matches[0]
    status = turn.get("status")
    if status == "inProgress":
        return {"state": "terminal_conflict" if row.get("terminal_status") else "turn_nonterminal"}
    if status not in TERMINAL:
        return {"state": "turn_history_unavailable"}
    event = lifecycle_event({"method": "turn/completed", "params": {
        "threadId": row["thread_id"], "turn": turn}})
    if event is None:
        return {"state": "turn_history_unavailable"}
    if row.get("terminal_status") and (row["terminal_status"] != status
            or row.get("error_code") != event.error_code):
        return {"state": "terminal_conflict"}
    return {"state": "terminal_evidence", "terminal_status": status,
            "error_code": event.error_code}


def _read_history(row, context):
    executable = resolve_codex_binary(environment=context["environment"])
    verify_version(executable, context["environment"])
    child = subprocess.Popen([executable, "app-server", "--listen", "stdio://"],
        cwd=row["workspace"], env=context["environment"], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        wire = Wire(child, time.monotonic() + TIMEOUT_SECONDS, max_total=MAX_HISTORY_BYTES)
        initialize(wire)
        return project(row, _rpc(wire, 2, "thread/read", {
            "threadId": row["thread_id"], "includeTurns": True}))
    finally:
        try:
            _stop(child)
        finally:
            child.stdout.close()


def inspect(ref, at, *, root=None, runtime=runtime_context, reader=_read_history):
    """Evidence only. Unknown launch identities are never guessed from history."""
    result = {"state": "journal_unavailable", "journal_phase": None,
              "original_process_reaped": False, "release_authorized": False}
    try:
        journal = Journal(ref, at, root=root)
        row = journal.read()
        result["journal_phase"] = row["phase"]
        result["original_process_reaped"] = row["phase"] == "process_reaped"
        if row["phase"] == "prepared":
            result["state"] = "turn_not_requested"
            return result
        if row["phase"] == "launch_pending":
            result["state"] = "launch_unconfirmed"
            return result
        result["state"] = "binding_unavailable"
        context = runtime()
        if (not context["authentication_available"]
                or str(Path(context["codex_home"]).resolve(strict=True)) != row["codex_home"]
                or context_id(runtime=lambda: context) != row["account"]):
            result["state"] = "binding_mismatch"
            return result
        result["state"] = "history_unavailable"
        evidence = reader(row, context)
        # Neither a changed account nor a racing journal transition is a
        # reliable snapshot of the originally requested execution.
        if context_id(runtime=lambda: context) != row["account"]:
            result["state"] = "binding_mismatch"
            return result
        if journal.read() != row:
            result["state"] = "journal_changed"
            return result
        result.update(evidence)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, RecursionError, subprocess.SubprocessError):
        pass
    return result
