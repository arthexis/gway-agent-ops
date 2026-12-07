"""Exercise both pagers through the real MCP surface on a private fixture."""
import json
import os
import sqlite3
import subprocess
import sys

import pytest

from gway_agent_ops import mcp_stdio, recurring_store, scheduler
from gway_agent_ops.task_ledger import TaskLedger

DUE = "2026-12-07T12:00:00.000000Z"


def hex_id(n):
    return f"{n:064x}"


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "state" / "ledger.sqlite3"
    monkeypatch.setenv("GWAY_AGENT_LEDGER_PATH", str(path))
    with TaskLedger(path) as ledger:
        scheduler._ensure(ledger.db)
        recurring_store._schema(ledger.db)
    return path


def schedule(db, n):
    db.execute("""INSERT INTO schedules
        (schedule_id,issue,run_at,dispatch_at,actor,approval_event_id,state,created_at,updated_at)
        VALUES (?,?,?,?,?,1,'claimed',?,?)""",
        (hex_id(n), f"example/repo#{n}", DUE, DUE, "operator", DUE, DUE))


def recurring(db, n):
    ref = f"example/repo#{n}"
    db.execute("""INSERT INTO recurring_definitions
        (id,repository,issue,every_seconds,created_at,updated_at)
        VALUES (?,'example/repo',?,900,?,?)""", (hex_id(n), ref, DUE, DUE))
    db.execute("""INSERT INTO recurring_issue_state
        (definition_id,issue,next_due,state,updated_at)
        VALUES (?,?,?,'pending',?)""", (hex_id(n), ref, DUE, DUE))
    db.execute("""INSERT INTO recurring_audit
        (id,definition_id,issue,action,at)
        VALUES (?,?,?,'created',?)""", (n, hex_id(n), ref, DUE))


def req(name, args):
    return {"jsonrpc": "2.0", "id": "a" * 32, "method": "tools/call",
            "params": {"name": name, "arguments": args}}


def call(name, **args):
    result = mcp_stdio.handle(req(name, args))["result"]
    data = json.loads(result["content"][0]["text"])
    data.pop("mcp_trace_id", None)
    return data


def test_schedule_ties_and_observer_only_reads_page(ledger, monkeypatch):
    with TaskLedger(ledger) as state:
        for n in (4, 2, 3):
            schedule(state.db, n)
        plan = state.db.execute("""EXPLAIN QUERY PLAN SELECT * FROM schedules
            WHERE (run_at,schedule_id)>(?,?) ORDER BY run_at,schedule_id LIMIT 2""",
            (DUE, hex_id(2))).fetchall()
        assert any("SEARCH" in row[3] and "schedules_page" in row[3] for row in plan)
    seen = []

    def observe(issue, at):
        seen.append(issue)
        return {"issue": issue, "at": at, "state": "accepted"}

    monkeypatch.setattr("gway_agent_ops.observation.observe", observe)
    first = call("scheduled_list", limit=1)
    assert seen == ["example/repo#2"]
    with TaskLedger(ledger) as state:
        schedule(state.db, 1)  # Before the cursor: don't re-read earlier keys.
    tail = call("scheduled_list", limit=2, cursor=first["next_cursor"])
    assert [r["schedule_id"] for r in tail["schedules"]] == [hex_id(3), hex_id(4)]
    assert tail["next_cursor"] is None
    assert seen == [f"example/repo#{i}" for i in (2, 3, 4)]
    assert first["schedules"][0]["execution_state"] == "accepted"
    assert set(call("scheduled_list")) == {"schedules"}


@pytest.mark.parametrize("section", ["definitions", "issues", "audit"])
def test_recurring_sections_roundtrip_and_legacy(ledger, section):
    with TaskLedger(ledger) as state:
        for n in (1, 2, 3):
            recurring(state.db, n)
    legacy = call("recurring_list")
    assert set(legacy) == {"definitions", "issues", "audit"}
    first = call("recurring_list", section=section, limit=1)
    assert set(first) == {section, "next_cursor"}
    assert first[section] == legacy[section][:1]
    again = call("recurring_list", section=section, limit=2, cursor=first["next_cursor"])
    assert again == {section: legacy[section][1:], "next_cursor": None}
    other = "audit" if section != "audit" else "issues"
    assert call("recurring_list", section=other, cursor=first["next_cursor"]) == {
        "error": "invalid_list_cursor"}


def test_section_does_not_query_the_other_tables(ledger, monkeypatch):
    from contextlib import contextmanager
    readonly = recurring_store._readonly
    statements = []

    @contextmanager
    def traced(path):
        with readonly(path) as db:
            db.set_trace_callback(statements.append)
            yield db

    monkeypatch.setattr(recurring_store, "_readonly", traced)
    assert call("recurring_list", section="audit") == {"audit": [], "next_cursor": None}
    selects = [s for s in statements if "SELECT *" in s]
    assert len(selects) == 1 and "FROM recurring_audit" in selects[0]


@pytest.mark.parametrize("args", [{"limit": True}, {"limit": 0}, {"limit": 51},
                                 {"cursor": None}, {"limit": None}, {"offset": 5}])
def test_schedule_rejects_invalid_args(ledger, args):
    assert call("scheduled_list", **args) == {"error": "invalid_arguments"}


def test_missing_path_and_permission_policy(tmp_path, monkeypatch):
    path = tmp_path / "missing" / "ledger"
    monkeypatch.setenv("GWAY_AGENT_LEDGER_PATH", str(path))
    assert call("scheduled_list", limit=2) == {"schedules": [], "next_cursor": None}
    assert call("recurring_list", section="definitions") == {"definitions": [], "next_cursor": None}
    assert not path.parent.exists()
    assert call("recurring_list", limit=2) == {"error": "invalid_arguments"}
    assert call("scheduled_list", cursor="x" * 769) == {"error": "invalid_list_cursor"}
    with TaskLedger(path) as state:
        scheduler._ensure(state.db)
    path.chmod(0o644)
    assert call("scheduled_list", limit=2) == {"error": "provider_unavailable"}


def test_stdio_size_limit_and_retry_smaller_page(ledger):
    with TaskLedger(ledger) as state:
        for n in (1, 2):
            recurring(state.db, n)
        state.db.execute("UPDATE recurring_audit SET detail=?", ('"é' * 8500,))
    inputs = [req("recurring_list", {"section": "audit", "limit": n}) for n in (2, 1)]
    run = subprocess.run([sys.executable, "-m", "gway_agent_ops.mcp_stdio"],
        input="".join(json.dumps(q) + "\n" for q in inputs), capture_output=True,
        text=True, check=True, env=os.environ, timeout=15)
    replies = [json.loads(line)["result"] for line in run.stdout.splitlines()]
    assert replies[0]["isError"]
    assert json.loads(replies[0]["content"][0]["text"]) == {"error": "list_page_too_large"}
    smaller = json.loads(replies[1]["content"][0]["text"])
    assert smaller["audit"][0]["id"] == 1
    assert smaller["next_cursor"]
    assert call("recurring_list", section="audit", limit=1, cursor=smaller["next_cursor"])["audit"][0]["id"] == 2
