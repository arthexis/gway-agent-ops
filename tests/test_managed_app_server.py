"""Synthetic app-server protocol and admitted executor tests."""
from collections import deque
import json
import subprocess
import time

import pytest

from gway_agent_ops import managed_app_server as m, executor, observation
from gway_agent_ops import background as b, continuation as c, reporting
from gway_agent_ops.app_server_journal import Journal
from gway_agent_ops.admission_status import status
from test_background_continuation import fixture, REF, AT, THREAD, events, budgets
from test_codex_native_bridge import request

TURN = "12345678-1234-1234-1234-123456789abd"
OTHER = "12345678-1234-1234-1234-123456789abe"


def notice(method, **params):
    return {"method": method, "params": params}


class FakeWire:
    def __init__(self, cwd, *, thread=THREAD, early=(), turn_status="completed", question=True,
                 extra=(), auto_finish=True):
        self.cwd = cwd
        self.thread = thread
        self.early = early
        self.turn_status = turn_status
        self.question = question
        self.extra = extra
        self.auto_finish = auto_finish
        self.inbox = deque()
        self.sent = []
        self.deadline = time.monotonic() + 3

    def send(self, msg):
        self.sent.append(msg)
        if msg.get("method") == "initialize":
            self.inbox.append({"id": 1, "result": {}})
        elif msg.get("method") in ("thread/start", "thread/resume"):
            self.inbox.append({"id": 2, "result": {"thread": {"id": self.thread,
                "ephemeral": False, "status": {"type": "idle"}}, "cwd": str(self.cwd), "approvalPolicy": "never"}})
        elif msg.get("method") == "turn/start":
            self.inbox.extend(self.early)
            self.inbox.append({"id": 3, "result": {"turn": {"id": TURN, "status": "inProgress"}}})
            self.inbox.extend(self.extra)
            if self.question:
                q = request()
                q["params"].update(threadId=THREAD, turnId=TURN)
                self.inbox.append(q)
            elif self.auto_finish:
                self.finish()
        elif msg.get("id") == 7 and self.auto_finish:
            self.finish()

    def finish(self):
        self.inbox.append(notice("item/completed", threadId=THREAD, turnId=OTHER,
            item={"type": "agentMessage", "phase": "final_answer", "text": "wrong turn"}))
        self.inbox.append(notice("item/completed", threadId=THREAD, turnId=TURN,
            item={"type": "agentMessage", "phase": "final_answer", "text": "Final answer"}))
        self.inbox.append(notice("item/completed", threadId=THREAD, turnId=TURN,
            item={"type": "agentMessage", "phase": "commentary", "text": "not final"}))
        self.inbox.append(notice("turn/completed", threadId=THREAD,
            turn={"id": TURN, "status": self.turn_status}))

    def receive(self):
        if time.monotonic() > self.deadline:
            raise m.Unconfirmed("fixture timeout")
        if self.inbox:
            return self.inbox.popleft()
        time.sleep(0.005)
        return None


def answer(batch, stop):
    return {"id": batch.rpc_id, "result": {"answers": {"target": {"answers": ["Hold"]},
                                                        "comment": {"answers": ["None"]}}}}


def test_managed_native_answer_exact_turn(tmp_path):
    wire = FakeWire(tmp_path)
    changes = []
    result = m.run_turn(wire, cwd=tmp_path, prompt="work", worker=answer, on_wait=changes.append)
    assert result.returncode == 0
    assert c.parse_events(result.stdout) == (THREAD, "Final answer")
    assert changes == [True, False]
    assert wire.sent[2] == {"id": 2, "method": "thread/start", "params": {"cwd": str(tmp_path)}}
    assert wire.sent[3]["params"] == {"threadId": THREAD, "input": [
        {"type": "text", "text": "work", "text_elements": []}]}
    assert wire.sent[-1]["result"]["answers"]["target"] == {"answers": ["Hold"]}


def test_resume_exact_thread_and_terminal_failure(tmp_path):
    wire = FakeWire(tmp_path, question=False, turn_status="failed")
    result = m.run_turn(wire, cwd=tmp_path, prompt="resume", prior=THREAD)
    assert result.returncode == 1
    assert wire.sent[2]["params"] == {"cwd": str(tmp_path), "threadId": THREAD, "excludeTurns": True}
    with pytest.raises(m.Unconfirmed, match="wrong_thread"):
        m.run_turn(FakeWire(tmp_path, thread=OTHER), cwd=tmp_path, prompt="resume", prior=THREAD)


@pytest.mark.parametrize("method", ["item/commandExecution/requestApproval",
    "item/fileChange/requestApproval", "item/permissions/requestApproval", "mcpServer/elicitation/request"])
def test_privileged_rpc_never_answered(tmp_path, method):
    wire = FakeWire(tmp_path, extra=[{"id": 19, "method": method, "params": {}}])
    with pytest.raises(m.Unconfirmed, match="local_approval"):
        m.run_turn(wire, cwd=tmp_path, prompt="work", worker=answer)
    assert not any(msg.get("id") == 19 for msg in wire.sent)


def test_early_question_and_changed_policy(tmp_path):
    q = request()
    q["params"].update(threadId=THREAD, turnId=TURN)
    wire = FakeWire(tmp_path, early=[q], question=False, auto_finish=False)
    checks = iter([True, True, False])
    with pytest.raises(m.Unconfirmed, match="response_unconfirmed"):
        m.run_turn(wire, cwd=tmp_path, prompt="work", worker=answer, guard=lambda: next(checks))
    assert not any(msg.get("id") == 7 for msg in wire.sent)


def test_resolved_or_wrong_turn_never_answers(tmp_path):
    q = request()
    q["params"].update(threadId=THREAD, turnId=TURN)
    wire = FakeWire(tmp_path, question=False, auto_finish=False, extra=[q,
        notice("serverRequest/resolved", threadId=THREAD, requestId=7)])
    with pytest.raises(m.Unconfirmed, match="resolved_elsewhere"):
        m.run_turn(wire, cwd=tmp_path, prompt="work", worker=answer)
    assert not any(msg.get("id") == 7 for msg in wire.sent)
    q["params"]["turnId"] = OTHER
    wire = FakeWire(tmp_path, question=False, extra=[q])
    with pytest.raises(m.Unconfirmed, match="unsupported_question"):
        m.run_turn(wire, cwd=tmp_path, prompt="work", worker=answer)


def settle(kw, status="completed"):
    record = kw["on_identity"]
    record("launch_pending", thread_id=THREAD)
    record("acknowledged", thread_id=THREAD, turn_id=TURN)
    record("terminal_observed", thread_id=THREAD, turn_id=TURN, status=status)
    record("process_reaped")


def test_executor_uses_existing_admission_and_report(fixture, monkeypatch):
    state, _, issue, runtime = fixture
    monkeypatch.setattr(m, "enabled", lambda: True)
    monkeypatch.setattr("gway_agent_ops.adaptive_budget.context_id", lambda **kw: "a" * 64)
    def run(executable, **kw):
        assert executable == "/verified/codex"
        assert status(state_dir=state)["active_count"] == 1
        assert kw["guard"]()
        kw["on_wait"](True)
        assert observation.observe(REF, AT, state_dir=state)["progress"]["phase"] == "waiting_for_operator"
        kw["on_wait"](False)
        settle(kw)
        return subprocess.CompletedProcess([], 0, events("Normal final result"), "")
    monkeypatch.setattr(m, "run", run)
    result = executor.execute(REF, at=AT, workspace_root=state, state_dir=state,
        runtime=runtime, resolver=lambda *a, **kw: issue,
        runner=lambda *a, **kw: pytest.fail("legacy execution must not run"))
    assert result["status"] == "finished"
    assert Journal(REF, AT, root=state).read()["phase"] == "process_reaped"
    assert status(state_dir=state)["active_count"] == 0


def test_executor_uncertain_never_falls_back(fixture, monkeypatch):
    state, _, issue, runtime = fixture
    monkeypatch.setattr(m, "enabled", lambda: True)
    monkeypatch.setattr("gway_agent_ops.adaptive_budget.context_id", lambda **kw: "a" * 64)
    def run(*a, **kw):
        kw["on_identity"]("launch_pending", thread_id=THREAD)
        raise m.Unconfirmed("synthetic_disconnect")
    monkeypatch.setattr(m, "run", run)
    with pytest.raises(executor.ExecutionError, match="codex_app_server_unconfirmed"):
        executor.execute(REF, at=AT, workspace_root=state, state_dir=state,
            runtime=runtime, resolver=lambda *a, **kw: issue,
            runner=lambda *a, **kw: pytest.fail("must not retry"))
    observed = observation.observe(REF, AT, state_dir=state)
    assert observed["state"] == "accepted"
    assert observed["progress"]["phase"] == "uncertain"
    assert Journal(REF, AT, root=state).read()["phase"] == "launch_pending"
    assert not (state / "outbox" / (reporting._key(REF, AT) + ".json")).exists()


def test_managed_runner_preserves_explicit_p3_yield(fixture, monkeypatch):
    state, task, issue, runtime = fixture
    monkeypatch.setattr(m, "enabled", lambda: True)
    monkeypatch.setattr("gway_agent_ops.adaptive_budget.context_id", lambda **kw: "a" * 64)
    def run(executable, **kw):
        monkeypatch.setenv("GWAY_AGENT_YIELD_CONTEXT", kw["environment"]["GWAY_AGENT_YIELD_CONTEXT"])
        marker = c.yield_marker(task["task_id"])
        settle(kw)
        return subprocess.CompletedProcess([], 0, events(marker), "")
    monkeypatch.setattr(m, "run", run)
    result = executor.execute(REF, at=AT, workspace_root=state, state_dir=state,
        runtime=runtime, resolver=lambda *a, **kw: issue)
    assert result["status"] == "yielded"
    assert status(state_dir=state)["active_count"] == 0


def test_resolution_during_policy_check_discards_answer(tmp_path):
    wire = FakeWire(tmp_path)
    calls = []
    def guard():
        calls.append(True)
        if len(calls) == 3:
            wire.inbox.append(notice("serverRequest/resolved", threadId=THREAD, requestId=7))
        return True
    with pytest.raises(m.Unconfirmed, match="resolved_elsewhere"):
        m.run_turn(wire, cwd=tmp_path, prompt="work", worker=answer, guard=guard)
    assert not any(msg.get("id") == 7 for msg in wire.sent)


def test_journal_failure_before_turn_start_never_sends_turn(tmp_path):
    wire = FakeWire(tmp_path, question=False)
    def fail(phase, **kw):
        assert phase == "launch_pending"
        raise m.Unconfirmed("disk_failure")
    with pytest.raises(m.Unconfirmed, match="disk_failure"):
        m.run_turn(wire, cwd=tmp_path, prompt="work", on_identity=fail)
    assert not any(msg.get("method") == "turn/start" for msg in wire.sent)


def test_matching_terminal_is_journaled_without_raw_error(tmp_path):
    wire = FakeWire(tmp_path, question=False, auto_finish=False, extra=[
        notice("turn/completed", threadId=THREAD, turn={"id": TURN, "status": "failed",
            "error": {"message": "PRIVATE", "codexErrorInfo": "usageLimitExceeded"}})])
    stages = []
    result = m.run_turn(wire, cwd=tmp_path, prompt="work",
        on_identity=lambda phase, **kw: stages.append((phase, kw)))
    assert result.returncode == 1
    assert [phase for phase, _ in stages] == ["launch_pending", "acknowledged", "terminal_observed"]
    assert stages[-1][1]["error_code"] == "usageLimitExceeded"
    assert "PRIVATE" not in str(stages)


def test_executor_refuses_unjournaled_success(fixture, monkeypatch):
    state, _, issue, runtime = fixture
    monkeypatch.setattr(m, "enabled", lambda: True)
    monkeypatch.setattr("gway_agent_ops.adaptive_budget.context_id", lambda **kw: "a" * 64)
    monkeypatch.setattr(m, "run", lambda *a, **kw:
        subprocess.CompletedProcess([], 0, events("unverified"), ""))
    with pytest.raises(executor.ExecutionError, match="codex_app_server_unconfirmed"):
        executor.execute(REF, at=AT, workspace_root=state, state_dir=state,
            runtime=runtime, resolver=lambda *a, **kw: issue)
    assert observation.observe(REF, AT, state_dir=state)["state"] == "accepted"



def test_interrupt_on_original_connection_waits_for_exact_terminal(tmp_path):
    class InterruptWire(FakeWire):
        def send(self, msg):
            super().send(msg)
            if msg.get("method") == "turn/interrupt":
                self.inbox.append({"id": 4, "result": {}})
                self.inbox.append(notice("turn/completed", threadId=THREAD,
                    turn={"id": OTHER, "status": "completed"}))
                self.inbox.append(notice("turn/completed", threadId=THREAD,
                    turn={"id": TURN, "status": "interrupted"}))
    wire = InterruptWire(tmp_path, question=False, auto_finish=False)
    ack = []
    stages = []
    result = m.run_turn(wire, cwd=tmp_path, prompt="work",
        claim_interrupt=lambda thread, turn: (thread, turn) == (THREAD, TURN),
        acknowledge_interrupt=lambda *ids: ack.append(ids),
        on_identity=lambda phase, **kw: stages.append((phase, kw)))
    assert result.returncode == 1 and ack == [(THREAD, TURN)]
    assert [x for x in wire.sent if x.get("method") == "turn/interrupt"] == [
        {"id": 4, "method": "turn/interrupt", "params": {"threadId": THREAD, "turnId": TURN}}]
    assert stages[-1][1]["status"] == "interrupted"


def test_interrupt_ack_alone_is_not_terminal(tmp_path):
    class AckWire(FakeWire):
        def send(self, msg):
            super().send(msg)
            if msg.get("method") == "turn/interrupt":
                self.inbox.append({"id": 4, "result": {}})
                self.deadline = time.monotonic() + .05
    wire = AckWire(tmp_path, question=False, auto_finish=False)
    stages = []
    with pytest.raises(m.Unconfirmed, match="fixture timeout"):
        m.run_turn(wire, cwd=tmp_path, prompt="work", claim_interrupt=lambda *ids: True,
                   on_identity=lambda phase, **kw: stages.append(phase))
    assert stages == ["launch_pending", "acknowledged"]


def test_interrupt_never_answers_pending_question(tmp_path):
    class CancelWire(FakeWire):
        def send(self, msg):
            super().send(msg)
            if msg.get("method") == "turn/interrupt":
                self.inbox.append(notice("turn/completed", threadId=THREAD,
                    turn={"id": TURN, "status": "interrupted"}))
    wire = CancelWire(tmp_path, auto_finish=False)
    result = m.run_turn(wire, cwd=tmp_path, prompt="work", worker=answer,
                       claim_interrupt=lambda *ids: True)
    assert result.returncode == 1
    assert not any(msg.get("id") == 7 for msg in wire.sent)


@pytest.mark.parametrize("notice_thread,notice_turn,will_retry", [
    (THREAD, TURN, True), (THREAD, TURN, False),
    (OTHER, TURN, False), (THREAD, OTHER, False),
])
def test_error_notification_does_not_override_terminal_outcome(tmp_path, notice_thread, notice_turn, will_retry):
    wire = FakeWire(tmp_path, question=False, auto_finish=False, extra=[
        notice("error", threadId=notice_thread, turnId=notice_turn, willRetry=will_retry,
               error={"message": "usage limit", "codexErrorInfo": "usageLimitExceeded"}),
        notice("turn/completed", threadId=THREAD, turn={"id": TURN, "status": "failed",
            "error": {"message": "different cause", "codexErrorInfo": "serverOverloaded"}})])
    stages = []
    result = m.run_turn(wire, cwd=tmp_path, prompt="work",
        on_identity=lambda phase, **kw: stages.append((phase, kw)))
    assert result.returncode == 1
    assert stages[-1][1]["error_code"] == "serverOverloaded"


@pytest.mark.parametrize("fields", [
    {"delivery":"async"}, {"questions":[{"title":"Unanswered"}]},
    {"moderation":{"moderated":True}}, {"moderation":{"moderated":False,"display":{}}},
    {"moderation":{}}, {"phase":"future_phase"},
])
def test_174_unsupported_final_message_never_becomes_terminal_receipt(tmp_path, fields):
    wire=FakeWire(tmp_path,question=False,extra=[notice("item/completed",threadId=THREAD,
        turnId=TURN,item={"type":"agentMessage","phase":"final_answer",
        "text":"AGENT_OPS_AWAIT: "+"a"*32,**fields})])
    transitions=[]
    with pytest.raises(m.Unconfirmed,match="unsupported_"):
        m.run_turn(wire,cwd=tmp_path,prompt="work",on_identity=lambda phase,**kw:transitions.append(phase))
    assert transitions==["launch_pending","acknowledged"]


def test_174_partial_answer_does_not_authorize_await(tmp_path):
    wire=FakeWire(tmp_path,question=False,extra=[notice("item/completed",threadId=THREAD,
        turnId=TURN,item={"type":"agentMessage","phase":"partial_answer",
        "text":"AGENT_OPS_AWAIT: "+"a"*32,"delivery":None,"questions":None,
        "moderation":{"moderated":False}})])
    result=m.run_turn(wire,cwd=tmp_path,prompt="work")
    assert c.parse_events(result.stdout)==(THREAD,"Final answer")


def test_active_turn_progress_from_exact_ack(fixture, monkeypatch):
    from gway_agent_ops import progress
    from datetime import datetime, timezone
    state, _, issue, runtime = fixture
    monkeypatch.setattr(m, "enabled", lambda: True)
    monkeypatch.setattr("gway_agent_ops.adaptive_budget.context_id", lambda **kw: "a" * 64)
    monkeypatch.setattr(progress, "_utc_now", lambda: datetime(2026, 10, 15, tzinfo=timezone.utc))
    reads, writes = [], []
    read, write = observation.read_progress, progress._write

    def tracked_read(*args, **kwargs):
        reads.append(args)
        return read(*args, **kwargs)

    def tracked_write(path, record):
        writes.append(record["phase"])
        write(path, record)

    monkeypatch.setattr(observation, "read_progress", tracked_read)
    monkeypatch.setattr(progress, "_write", tracked_write)

    def run(executable, **kw):
        record = kw["on_identity"]
        record("launch_pending", thread_id=THREAD)
        assert observation.observe(REF, AT, state_dir=state)["progress"]["functional_phase"] == "unknown"
        record("acknowledged", thread_id=THREAD, turn_id=TURN)
        live = observation.observe(REF, AT, state_dir=state)
        reads.clear()
        for _ in range(8):
            row, = status(state_dir=state)["reservations"]
            assert (row["issue"], row["at"]) == (live["issue"], live["at"])
            assert row["progress"] == live["progress"]
        assert len(reads) == 8
        assert writes == ["preparing", "turn_acknowledged"]
        info = live["progress"]
        assert info["functional_phase_source"] == "app_server.turn/start"
        assert info["functional_phase"] == "turn_acknowledged"
        assert info["phase"] == "executing" and info["freshness"] == "fresh"
        assert info["heartbeat_at"] == info["functional_phase_at"]
        assert info["elapsed_seconds"] == 0
        assert TURN not in json.dumps(info)
        record("terminal_observed", thread_id=THREAD, turn_id=TURN, status="completed")
        record("process_reaped")
        return subprocess.CompletedProcess([], 0, events("Normal final result"), "")

    monkeypatch.setattr(m, "run", run)
    result = executor.execute(REF, at=AT, workspace_root=state, state_dir=state,
        runtime=runtime, resolver=lambda *a, **kw: issue,
        runner=lambda *a, **kw: pytest.fail("unexpected legacy execution"))
    assert result["status"] == "finished"
    assert "progress" not in observation.observe(REF, AT, state_dir=state)
