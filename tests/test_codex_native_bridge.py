"""Synthetic 0.173 app-server fixtures; no live model or credential access."""
from copy import deepcopy
import json
import queue
import threading
import pytest

from gway_agent_ops import codex_native_questions as n
from gway_agent_ops.codex_native_bridge import Bridge, bridge_streams


def request(rpc_id=7):
    return {"id": rpc_id, "method": n.METHOD, "params": {
        "threadId": "thread-1", "turnId": "turn-2", "itemId": "item-3",
        "isBlocking": True, "autoResolutionMs": None,
        "questions": [{"id": "target", "header": "Deployment", "question": "Where?",
                       "isSecret": False, "isOther": True,
                       "options": [{"label": "Canary", "description": "Use 001"},
                                   {"label": "Hold", "description": "Do not deploy"}]},
                      {"id": "comment", "header": "Instructions", "question": "Additional checks?",
                       "isSecret": False, "isOther": False, "options": None}]}}


def raw(message):
    return json.dumps(message).encode() + b"\n"


def service(batch, *, terminal=None, mismatch=False):
    records = {}
    calls = []
    def call(*args):
        calls.append(args)
        if args[0] == "create":
            rid = args[args.index("--id")+1]
            q = next(q for q in batch.questions if q.request_id == rid)
            records[rid] = {"request": {"id": rid, "task_id": batch.binding, "title": q.title,
                "question": q.message, "choices": q.choices(), "multiple": False,
                "allow_text": q.allow_text, "expires_at": batch.expires},
                "state": "pending", "answer": None}
            if mismatch:
                records[rid]["request"]["question"] = "changed"
            return records[rid]
        rid = args[1]
        if args[0] == "cancel":
            records[rid].update(state="cancelled")
            return records[rid]
        q = next(q for q in batch.questions if q.request_id == rid)
        if terminal:
            records[rid].update(state=terminal)
        else:
            records[rid].update(state="answered", answer={"id": "a"*32,
                "selected": ["option-1"] if q.options else [], "text": "Verify tests"})
        return records[rid]
    return call, calls


def test_native_batch_exact_label_and_text():
    batch = n.parse(request(), session="a"*32)
    assert len(batch.questions) == 2
    assert batch.questions[0].choices()[0]["label"] == "Canary — Use 001"
    assert batch.questions[0].request_id != batch.questions[1].request_id
    assert n.parse(request(), session="b"*32).questions[0].request_id != batch.questions[0].request_id
    call, calls = service(batch)
    result = n.run_batch(batch, threading.Event(), call=call, interval=0, journal=False,
                         is_enabled=lambda: True)
    assert result == {"id": 7, "result": {"answers": {
        "target": {"answers": ["Canary", "Verify tests"]},
        "comment": {"answers": ["Verify tests"]}}}}
    assert [c[0] for c in calls] == ["create", "create", "get", "get"]


@pytest.mark.parametrize("field,value", [("isSecret", True), ("question", "unsafe\ntext"),
                                           ("isOther", 1), ("id", "target")])
def test_unsupported_question_batch_stays_local(field, value):
    msg = request()
    msg["params"]["questions"][1][field] = value
    assert n.parse(msg, session="a"*32) is None


def test_nonblocking_and_approval_are_never_questions():
    msg = request()
    msg["params"]["isBlocking"] = False
    assert n.parse(msg, session="a"*32) is None
    msg = request()
    msg["method"] = "item/commandExecution/requestApproval"
    assert n.parse(msg, session="a"*32) is None


@pytest.mark.parametrize("terminal", ["cancelled", "expired"])
def test_partial_batch_never_returns_an_answer(terminal):
    batch = n.parse(request(), session="a"*32)
    call, calls = service(batch, terminal=terminal)
    result = n.run_batch(batch, threading.Event(), call=call, interval=0, journal=False,
                         is_enabled=lambda: True)
    assert "error" in result and "result" not in result
    assert any(c[0] == "cancel" for c in calls)


def test_receipt_mismatch_fails_closed():
    batch = n.parse(request(), session="a"*32)
    call, calls = service(batch, mismatch=True)
    result = n.run_batch(batch, threading.Event(), call=call, interval=0, journal=False,
                         is_enabled=lambda: True)
    assert "error" in result
    assert [c[0] for c in calls] == ["create", "cancel"]


def test_secret_and_approval_passthrough_and_exact_native_reply(monkeypatch):
    monkeypatch.setattr(n, "enabled", lambda: True)
    to_client, to_server = [], []
    result_queue = queue.Queue()
    def worker(batch, stop):
        return {"id": batch.rpc_id, "result": {"answers": {"target": {"answers": ["Hold"]},
                                                           "comment": {"answers": ["None"]}}}}
    bridge = Bridge(to_client.append, to_server.append, worker=worker, emit=result_queue.put)
    secret = request(8)
    secret["params"]["questions"][0]["isSecret"] = True
    approval = {"id": 9, "method": "item/permissions/requestApproval", "params": {}}
    for m in (secret, approval):
        bridge.server(raw(m))
    assert to_client == [raw(secret), raw(approval)]
    bridge.client(raw({"id": 9, "result": {"decision": "decline"}}))
    bridge.server(raw(request()))
    bridge.server(raw(request()))
    assert len(to_client) == 2
    bridge.client(raw({"id": 7, "result": {"answers": {}}}))
    assert len(to_server) == 1
    _, pair = result_queue.get(timeout=2)
    bridge.answer(*pair)
    bridge.answer(*pair)
    assert len(to_server) == 2
    assert json.loads(to_server[-1])["id"] == 7
    bridge.close()


def test_native_resolution_discards_late_result(monkeypatch):
    monkeypatch.setattr(n, "enabled", lambda: True)
    client, server, results = [], [], queue.Queue()
    stopped = threading.Event()
    def worker(batch, stop):
        assert stop.wait(2)
        stopped.set()
        return {"id": batch.rpc_id, "result": {"answers": {}}}
    bridge = Bridge(client.append, server.append, worker=worker, emit=results.put)
    bridge.server(raw(request()))
    bridge.server(raw({"method": "serverRequest/resolved",
                       "params": {"threadId": "thread-1", "requestId": 7}}))
    assert stopped.wait(2)
    _, pair = results.get(timeout=2)
    bridge.answer(*pair)
    assert not server
    bridge.close()


def test_invalid_rpc_frames_stop_bridge(monkeypatch):
    monkeypatch.setattr(n, "enabled", lambda: True)
    bridge = Bridge(lambda _: None, lambda _: None)
    with pytest.raises(ValueError):
        bridge.server(b'{"id":1,"id":2}\n')
