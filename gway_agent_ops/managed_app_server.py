"""Opt-in headless app-server runner for already admitted managed turns.

The legacy inspected 0.173/0.174 paths remain unchanged; scoped 0.177.3/0.177.4
acceptance is gated independently. No approval RPC is answered
by this runner, no permission settings are overridden, and no uncertain turn
is retried using the legacy CLI. Managed execution never bridges native questions. The low-level protocol
fixture retains explicit opt-in for historical compatibility tests.
"""
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import threading
import time
import uuid

from . import background, continuation, codex_native_questions as native
from .app_server_events import lifecycle_event
from . import native_wait, interrupt_wake
from .app_server_transport import (Unconfirmed, Wire, _rpc, initialize,
                                   MAX_LINE,
                                   MAX_TOTAL, MAX_START_EVENTS)

FLAG = Path.home() / ".config/gway-agent-ops/managed-app-server.enabled"
MAX_QUESTIONS = 128
MAX_FINAL = 256 * 1024
INTERRUPT_RPC_ID = 4
INTERRUPT_POLL_SECONDS = 0.25


def enabled():
    try:
        background._private_file(FLAG)
        return (native.enabled() and FLAG.stat().st_size <= 16
                and FLAG.read_text(encoding="ascii").strip() == "enabled")
    except (OSError, ValueError, UnicodeError):
        return False


def check_scoped_version(executable, environment):
    """Exact scoped protocol gate; do not modify the ordinary runtime."""
    result = subprocess.run([executable, "--version"], env=environment,
                            capture_output=True, text=True, timeout=5)
    if result.returncode or result.stdout.strip() not in ("codex-cli 0.177.3", "codex-cli 0.177.4"):
        raise Unconfirmed("scoped_codex_version_unreviewed")


def _thread_id(value):
    if type(value) is not str or not continuation.THREAD.fullmatch(value):
        raise Unconfirmed("app_server_invalid_identity")
    return value


def _owned_thread(result, cwd, prior):
    thread = result.get("thread")
    if type(thread) is not dict:
        raise Unconfirmed("app_server_thread_missing")
    identity = _thread_id(thread.get("id"))
    if prior is not None and identity != prior:
        raise Unconfirmed("app_server_wrong_thread")
    if (thread.get("ephemeral") is not False or type(result.get("cwd")) is not str
            or not Path(result["cwd"]).is_absolute()
            or Path(result["cwd"]).resolve() != Path(cwd).resolve()
            or thread.get("status") != {"type": "idle"}):
        raise Unconfirmed("app_server_thread_not_idle_or_workspace_changed")
    return identity


def _terminal_output(thread, final, status):
    events = [{"type": "thread.started", "thread_id": thread}]
    if final:
        events.append({"type": "item.completed", "item": {"type": "agent_message", "text": final}})
    events.append({"type": "turn.completed"})
    return subprocess.CompletedProcess(["codex", "app-server"], 0 if status == "completed" else 1,
                                       "\n".join(json.dumps(event, ensure_ascii=True) for event in events), "")


def run_turn(wire, *, cwd, prompt, prior=None, worker=native.run_batch, guard=lambda: True,
             on_wait=lambda waiting: None, on_identity=lambda *a, **kw: None,
             claim_interrupt=lambda *a: False, acknowledge_interrupt=lambda *a: None,
             before_turn=lambda wire, thread: None, on_question=lambda phase,batch: None,
             allow_questions=True, scope_guard=None, interrupt_path=None):
    """Return legacy JSONL evidence only after the exact turn is terminal.

    A native server request is not a continuation marker. It is handled on
    the same connection by an isolated deterministic worker. Unsupported or
    privileged RPCs stop the turn, never receive an affirmative response.
    """
    initialize(wire, experimental=True)
    params = {"cwd": str(cwd)}
    method = "thread/start"
    if prior is not None:
        params.update(threadId=_thread_id(prior), excludeTurns=True)
        method = "thread/resume"
    thread_result = _rpc(wire, 2, method, params)
    thread = _owned_thread(thread_result, cwd, prior)
    if not allow_questions and thread_result.get("approvalPolicy") != "never":
        raise Unconfirmed("managed_noninteractive_thread_policy_required")
    if not guard():
        raise Unconfirmed("app_server_authorization_changed")
    before_turn(wire, thread)
    # Persist exact identity and ambiguous-launch boundary before sending a
    # potentially side-effecting request. Failure here must not send it.
    on_identity("launch_pending", thread_id=thread)
    early = []
    start = _rpc(wire, 3, "turn/start", {"threadId": thread,
        "input": [{"type": "text", "text": prompt, "text_elements": []}]}, buffer=early)
    turn_obj = start.get("turn")
    if type(turn_obj) is not dict:
        raise Unconfirmed("app_server_turn_missing")
    turn = _thread_id(turn_obj.get("id"))
    if turn_obj.get("status") not in ("inProgress", "completed", "failed", "interrupted"):
        raise Unconfirmed("app_server_unknown_turn_status")
    on_identity("acknowledged", thread_id=thread, turn_id=turn)
    active = None
    running = None
    results = queue.Queue(maxsize=1)
    handled = set()
    session = uuid.uuid4().hex
    final = ""
    final_seen = False
    pending_reply = None
    last_reply = None
    interrupt_sent = False
    interrupt_acked = False
    next_interrupt_poll = 0.0
    next_scope_poll = 0.0

    def stop_wait(*, abandoned=True):
        nonlocal active
        if active is not None:
            batch,stop=active
            stop.set()
            active = None
            try:
                if abandoned:
                    on_question("abandoned",batch)
            finally:
                on_wait(False)

    wake_fd = interrupt_wake.arm(interrupt_path)
    try:
        while True:
            # Consume notifications before a queued answer. Never use an
            # answer after observed completion/resolution or disconnection.
            if early:
                message = early.pop(0)
            elif wake_fd is not None and not allow_questions and next_interrupt_poll:
                interval = max(0, next_interrupt_poll - time.monotonic())
                if scope_guard is not None:
                    interval = min(interval, max(0, next_scope_poll - time.monotonic()))
                message = wire.receive(max(0.001, interval), wake_fd=wake_fd)
            else:
                message = wire.receive()
            # An already-received matching terminal always wins the race.
            params = message.get("params") if message is not None else None
            terminal = (message is not None and message.get("method") == "turn/completed"
                        and type(params) is dict and params.get("threadId") == thread
                        and type(params.get("turn")) is dict and params["turn"].get("id") == turn)
            now = time.monotonic()
            if scope_guard is not None and not terminal and now >= next_scope_poll:
                next_scope_poll = now + 2
                if not scope_guard():
                    raise Unconfirmed("scoped_continuation_authorization_changed")
            if not interrupt_sent and not terminal and (
                    now >= next_interrupt_poll or interrupt_wake.changed(wake_fd)):
                # Watch before reading to cover a racing atomic replacement.
                if interrupt_wake.changed(wake_fd):
                    os.close(wake_fd)
                    wake_fd = None
                    wake_fd = interrupt_wake.arm(interrupt_path)
                next_interrupt_poll = now + (2.0 if wake_fd is not None else INTERRUPT_POLL_SECONDS)
                if claim_interrupt(thread, turn):
                    interrupt_sent = True
                    if wake_fd is not None:
                        os.close(wake_fd)
                        wake_fd = None
                    pending_reply = None
                    stop_wait()
                    wire.send({"id": INTERRUPT_RPC_ID, "method": "turn/interrupt",
                               "params": {"threadId": thread, "turnId": turn}})
            if message is None:
                if interrupt_sent:
                    continue
                if pending_reply is None:
                    try:
                        batch, answer = results.get_nowait()
                    except queue.Empty:
                        continue
                    if active is None or active[0] is not batch or active[1].is_set():
                        continue
                    if (not guard() or type(answer) is not dict or "error" in answer
                            or native.rpc_key(answer.get("id")) != native.rpc_key(batch.rpc_id)
                            or type(answer.get("result")) is not dict):
                        raise Unconfirmed("app_server_operator_response_unconfirmed")
                    native_wait.validate_answer(batch,answer)
                    if native_wait.expired(batch):
                        raise Unconfirmed("app_server_operator_response_expired")
                    # The fresh policy check may have taken time. Return to
                    # the wire and drain queued lifecycle events before sending.
                    pending_reply = (batch, answer)
                    continue
                batch, answer = pending_reply
                pending_reply = None
                if active is None or active[0] is not batch or active[1].is_set():
                    continue
                if native_wait.expired(batch):
                    raise Unconfirmed("app_server_operator_response_expired")
                on_question("reply_pending",batch)
                try:
                    wire.send(answer)
                    on_question("reply_sent",batch)
                    last_reply=batch
                finally:
                    # A failed send or receipt write must preserve uncertainty.
                    stop_wait(abandoned=False)
                continue
            method = message.get("method")
            p = message.get("params")
            if "id" in message:
                if method is None and interrupt_sent and type(message.get("id")) is int and message["id"] == INTERRUPT_RPC_ID:
                    if interrupt_acked or "error" in message or type(message.get("result")) is not dict:
                        raise Unconfirmed("app_server_interrupt_unconfirmed")
                    acknowledge_interrupt(thread, turn)
                    interrupt_acked = True
                    continue
                if not allow_questions or method != native.METHOD:
                    raise Unconfirmed("app_server_local_approval_or_unsupported_rpc")
                batch = native.parse(message, session=session)
                if interrupt_sent:
                    if batch is None or batch.thread != thread or batch.turn != turn:
                        raise Unconfirmed("app_server_unsupported_question")
                    # Never answer a question after requesting interruption.
                    continue
                if (batch is None or batch.thread != thread or batch.turn != turn
                        or active is not None or (running is not None and running.is_alive())
                        or len(handled) >= MAX_QUESTIONS or not guard()):
                    raise Unconfirmed("app_server_unsupported_question")
                key = native.rpc_key(batch.rpc_id)
                if key in handled:
                    raise Unconfirmed("app_server_duplicate_request")
                handled.add(key)
                stop = threading.Event()
                on_question("waiting",batch)
                active = (batch, stop)
                last_reply=None
                on_wait(True)

                def answer_worker(batch=batch, stop=stop):
                    try:
                        response = worker(batch, stop)
                    except Exception:
                        response = None
                    results.put((batch, response))

                running = threading.Thread(target=answer_worker, daemon=True,
                                           name="managed-codex-question")
                running.start()
                continue
            if type(p) is not dict or p.get("threadId") != thread:
                continue
            if method == "thread/closed":
                raise Unconfirmed("app_server_thread_closed")
            if method == "serverRequest/resolved" and active is not None:
                if native.rpc_key(p.get("requestId")) == native.rpc_key(active[0].rpc_id):
                    raise Unconfirmed("app_server_question_resolved_elsewhere")
            if method == "serverRequest/resolved" and last_reply is not None:
                if native.rpc_key(p.get("requestId")) == native.rpc_key(last_reply.rpc_id):
                    on_question("resolved",last_reply)
                    last_reply=None
            if method == "item/completed" and p.get("turnId") == turn:
                item = p.get("item")
                if type(item) is dict and item.get("type") == "agentMessage":
                    # 0.174 permits async messages/questions and moderation.
                    # None of these is an authoritative synchronous final result.
                    moderation = item.get("moderation")
                    if (item.get("delivery") is not None or item.get("questions") not in (None, [])
                            or (moderation is not None and (type(moderation) is not dict
                                or moderation.get("moderated") is not False
                                or moderation.get("display") is not None))):
                        raise Unconfirmed("app_server_unsupported_agent_message")
                    phase = item.get("phase")
                    if phase not in (None, "commentary", "partial_answer", "final_answer"):
                        raise Unconfirmed("app_server_unsupported_message_phase")
                    if phase == "final_answer" or (phase is None and not final_seen):
                        value = item.get("text")
                        if type(value) is not str or len(value.encode("utf-8")) > MAX_FINAL:
                            raise Unconfirmed("app_server_final_output_limit")
                        final = value
                        final_seen = phase == "final_answer"
            if method == "turn/completed":
                completed = p.get("turn")
                if type(completed) is not dict or completed.get("id") != turn:
                    continue
                status = completed.get("status")
                if active is not None or status not in ("completed", "failed", "interrupted"):
                    raise Unconfirmed("app_server_terminal_unconfirmed")
                event = lifecycle_event(message)
                on_identity("terminal_observed", thread_id=thread, turn_id=turn,
                            status=status, error_code=event.error_code if event else None)
                return _terminal_output(thread, final, status)
    finally:
        if wake_fd is not None:
            os.close(wake_fd)
        stop_wait()
        if running is not None:
            running.join(timeout=1)


def _stop(process):
    """Require a reaped process; uncertainty is never reported as success."""
    try:
        process.stdin.close()
    except OSError:
        pass
    try:
        process.wait(timeout=2)
        return
    except subprocess.TimeoutExpired:
        pass
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=2)
            return
        except subprocess.TimeoutExpired:
            continue
    raise Unconfirmed("app_server_process_unreaped")


def run(executable, *, prompt, cwd, environment, timeout, prior=None, guard=enabled,
        on_wait=lambda waiting: None, on_identity=lambda *a, **kw: None,
        claim_interrupt=lambda *a: False, acknowledge_interrupt=lambda *a: None,
        before_turn=lambda wire, thread: None, before_reaped=lambda result: None,
        on_question=lambda phase,batch: None, allow_questions=False, scope_guard=None, interrupt_path=None):
    if allow_questions:
        raise ValueError("managed_operator_question_denied")
    if not guard():
        raise Unconfirmed("app_server_disabled")
    deadline = time.monotonic() + timeout
    process = subprocess.Popen([executable, "app-server", "--listen", "stdio://"],
        cwd=cwd, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        result = run_turn(Wire(process, deadline), cwd=cwd, prompt=prompt, prior=prior,
                          guard=guard, on_wait=on_wait, on_identity=on_identity, interrupt_path=interrupt_path,
                          claim_interrupt=claim_interrupt, acknowledge_interrupt=acknowledge_interrupt,
                          before_turn=before_turn,on_question=on_question,allow_questions=allow_questions,scope_guard=scope_guard)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, subprocess.SubprocessError):
        raise Unconfirmed("app_server_transport_unconfirmed") from None
    finally:
        _stop(process)
        process.stdout.close()
    before_reaped(result)
    on_identity("process_reaped")
    return result
