from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch, call
import pytest

from gway_agent_ops import app_server_recovery as r
from gway_agent_ops.app_server_journal import Journal
from test_background_continuation import REF, AT, THREAD
from test_managed_app_server import TURN, OTHER


def journal(tmp_path, phase="acknowledged"):
    j = Journal(REF, AT, root=tmp_path).create(workspace=tmp_path, codex_home=tmp_path,
        policy="a"*64, account="b"*64)
    if phase != "prepared":
        j.transition("launch_pending", thread_id=THREAD)
    if phase in ("acknowledged", "terminal_observed", "process_reaped"):
        j.transition("acknowledged", thread_id=THREAD, turn_id=TURN)
    if phase in ("terminal_observed", "process_reaped"):
        j.transition("terminal_observed", thread_id=THREAD, turn_id=TURN, status="failed",
                     error_code="usageLimitExceeded")
    if phase == "process_reaped":
        j.transition("process_reaped")
    return j


def history(tmp_path):
    return {"thread": {"id": THREAD, "cwd": str(tmp_path), "ephemeral": False,
        "status": {"type": "notLoaded"}, "turns": [
        {"id": OTHER, "status": "completed", "items": []},
        {"id": TURN, "status": "failed", "items": [],
         "error": {"message": "PRIVATE", "codexErrorInfo": "usageLimitExceeded"}}]}}


def context(tmp_path):
    return {"authentication_available": True, "codex_home": str(tmp_path), "environment": {}}


def test_exact_turn_terminal_evidence_is_not_release(tmp_path):
    j = journal(tmp_path)
    before = j.path.read_bytes()
    with patch.object(r, "context_id", return_value="b"*64):
        data = r.inspect(REF, AT, root=tmp_path, runtime=lambda: context(tmp_path),
            reader=lambda row, ctx: r.project(row, history(tmp_path)))
    assert data["state"] == "terminal_evidence" and data["terminal_status"] == "failed"
    assert data["error_code"] == "usageLimitExceeded"
    assert not data["release_authorized"] and not data["original_process_reaped"]
    assert "PRIVATE" not in str(data) and str(tmp_path) not in str(data)
    assert j.path.read_bytes() == before


def test_missing_journal_does_not_create_directory(tmp_path):
    assert r.inspect(REF, AT, root=tmp_path)["state"] == "journal_unavailable"
    assert not (tmp_path / "app-server").exists()


def test_pending_launch_does_not_search_or_guess(tmp_path):
    journal(tmp_path, "launch_pending")
    reader = Mock(side_effect=AssertionError("must not read"))
    data = r.inspect(REF, AT, root=tmp_path, reader=reader)
    assert data["state"] == "launch_unconfirmed"
    reader.assert_not_called()


def test_account_change_refuses_history(tmp_path):
    journal(tmp_path)
    reader = Mock()
    with patch.object(r, "context_id", return_value="c"*64):
        data = r.inspect(REF, AT, root=tmp_path, runtime=lambda: context(tmp_path), reader=reader)
    assert data["state"] == "binding_mismatch"
    reader.assert_not_called()


def test_exact_identity_and_conflicting_terminal(tmp_path):
    j = journal(tmp_path, "terminal_observed")
    row = j.read()
    h = history(tmp_path)
    h["thread"]["turns"].append(deepcopy(h["thread"]["turns"][-1]))
    assert r.project(row, h)["state"] == "turn_missing_or_ambiguous"
    h = history(tmp_path)
    h["thread"]["cwd"] = "/"
    assert r.project(row, h)["state"] == "workspace_mismatch"
    h = history(tmp_path)
    h["thread"]["turns"][-1]["status"] = "completed"
    assert r.project(row, h)["state"] == "terminal_conflict"


def test_racing_transition_is_not_authoritative(tmp_path):
    j = journal(tmp_path)
    def reader(row, ctx):
        j.transition("terminal_observed", thread_id=THREAD, turn_id=TURN, status="failed")
        return r.project(row, history(tmp_path))
    with patch.object(r, "context_id", return_value="b"*64):
        data = r.inspect(REF, AT, root=tmp_path, runtime=lambda: context(tmp_path), reader=reader)
    assert data["state"] == "journal_changed"


def metadata(tmp_path, updated=100):
    h = history(tmp_path)
    h["thread"].update(turns=[], updatedAt=updated)
    return h


def page(tmp_path, indices=(0, 1), cursor=None):
    turns = history(tmp_path)["thread"]["turns"]
    return {"data": [{**turns[i], "itemsView": "notLoaded"} for i in indices],
            "nextCursor": cursor}


def test_only_read_rpc_and_bounded_cleanup(tmp_path):
    row = journal(tmp_path).read()
    child = Mock()
    wire = Mock()
    with patch.object(r, "resolve_codex_binary", return_value="codex"), \
         patch.object(r, "verify_version"), patch.object(r.subprocess, "Popen", return_value=child), \
         patch.object(r, "Wire", return_value=wire), patch.object(r, "initialize"), \
         patch.object(r, "_rpc", side_effect=[metadata(tmp_path),
             page(tmp_path, (0,), "next"), page(tmp_path, (1,)), metadata(tmp_path)]) as rpc, \
         patch.object(r, "_stop") as stop:
        data = r._read_history(row, context(tmp_path))
    assert data["state"] == "terminal_evidence"
    read = {"threadId": THREAD, "includeTurns": False}
    params = {"threadId": THREAD, "limit": r.PAGE_SIZE,
              "sortDirection": "desc", "itemsView": "notLoaded"}
    assert rpc.call_args_list == [
        call(wire, 2, "thread/read", read),
        call(wire, 3, "thread/turns/list", params),
        call(wire, 4, "thread/turns/list", {**params, "cursor": "next"}),
        call(wire, 3 + r.MAX_PAGES, "thread/read", read)]
    stop.assert_called_once_with(child)


def test_duplicate_target_across_pages_is_rejected(tmp_path):
    row = journal(tmp_path).read()
    with patch.object(r, "_rpc", side_effect=[metadata(tmp_path),
            page(tmp_path, (1,), "next"), page(tmp_path, (1,))]):
        assert r._paged_history(Mock(), row)["state"] == "turn_missing_or_ambiguous"


def test_cursor_loop_and_page_limit_even_if_target_found(tmp_path, monkeypatch):
    row = journal(tmp_path).read()
    with patch.object(r, "_rpc", side_effect=[metadata(tmp_path),
            page(tmp_path, (1,), "next"), page(tmp_path, (0,), "next")]):
        assert r._paged_history(Mock(), row)["state"] == "pagination_invalid"
    monkeypatch.setattr(r, "MAX_PAGES", 1)
    with patch.object(r, "_rpc", side_effect=[metadata(tmp_path),
            page(tmp_path, (1,), "next")]):
        assert r._paged_history(Mock(), row)["state"] == "pagination_limit"


def test_metadata_change_after_pagination_is_rejected(tmp_path):
    row = journal(tmp_path).read()
    with patch.object(r, "_rpc", side_effect=[metadata(tmp_path),
            page(tmp_path), metadata(tmp_path, updated=101)]):
        assert r._paged_history(Mock(), row)["state"] == "history_changed"


@pytest.mark.parametrize("mutation", [
    {"items": [{"type": "agentMessage", "text": "PRIVATE"}]},
    {"itemsView": "full"}, {"id": "not-a-uuid"},
])
def test_unexpected_history_payload_is_rejected(tmp_path, mutation):
    row = journal(tmp_path).read()
    data = page(tmp_path, (1,))
    data["data"][0].update(mutation)
    with patch.object(r, "_rpc", side_effect=[metadata(tmp_path), data]):
        assert r._paged_history(Mock(), row)["state"] == "turn_history_unavailable"


def test_inspection_does_not_hydrate_items_or_guess_missing_turn(tmp_path):
    row = journal(tmp_path).read()
    with patch.object(r, "_rpc", side_effect=[metadata(tmp_path),
            page(tmp_path, (0,)), metadata(tmp_path)]):
        assert r._paged_history(Mock(), row)["state"] == "turn_missing_or_ambiguous"
