"""Opt-in headless app-server runner for already admitted managed turns.

Only the inspected 0.173 protocol is supported. No approval RPC is answered
by this runner, no permission settings are overridden, and no uncertain turn
is retried using the legacy CLI. Native questions retain the execution slot.
"""
import json
import os
from pathlib import Path
import queue
import select
import signal
import subprocess
import threading
import time
import uuid

from . import background, continuation, codex_native_questions as native
from .codex_native_bridge import _decode, MAX_LINE, SUPPORTED_VERSION

FLAG = Path.home() / ".config/gway-agent-ops/managed-app-server.enabled"
MAX_TOTAL = 32 * 1024 * 1024
MAX_START_EVENTS = 128
MAX_QUESTIONS = 128
MAX_FINAL = 256 * 1024


class Unconfirmed(RuntimeError):
    """No authoritative terminal result; retain existing recovery semantics."""


def enabled():
    try:
        background._private_file(FLAG)
        return (native.enabled() and FLAG.stat().st_size <= 16
                and FLAG.read_text(encoding="ascii").strip() == "enabled")
    except (OSError, ValueError, UnicodeError):
        return False


def verify_version(executable, environment):
    try:
        result = subprocess.run([executable, "--version"], env=environment, capture_output=True,
                                text=True, timeout=5, check=True)
        if result.stdout.strip() != SUPPORTED_VERSION:
            raise ValueError("unsupported_codex_native_protocol")
    except (OSError, subprocess.SubprocessError):
        raise ValueError("codex_native_protocol_unavailable") from None


class Wire:
    """Deadline-bound stdio, including writes; no raw RPC logging."""
    def __init__(self, process, deadline):
        self.process = process
        self.deadline = deadline
        self.pending = b""
        self.total = 0
        self.read_fd = process.stdout.fileno()
        self.write_fd = process.stdin.fileno()
        os.set_blocking(self.read_fd, False)
        os.set_blocking(self.write_fd, False)

    def remaining(self):
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise Unconfirmed("app_server_deadline")
        return seconds

    def send(self, message):
        raw = json.dumps(message, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode() + b"\n"
        if len(raw) > MAX_LINE:
            raise Unconfirmed("app_server_input_limit")
        while raw:
            if not select.select([], [self.write_fd], [], self.remaining())[1]:
                raise Unconfirmed("app_server_write_timeout")
            try:
                n = os.write(self.write_fd, raw)
            except BlockingIOError:
                continue
            if n <= 0:
                raise Unconfirmed("app_server_write_failed")
            raw = raw[n:]

    def receive(self, interval=0.25):
        end = time.monotonic() + min(interval, self.remaining())
        while True:
            self.remaining()
            if b"\n" in self.pending:
                raw, self.pending = self.pending.split(b"\n", 1)
                return _decode(raw + b"\n")
            if len(self.pending) >= MAX_LINE:
                raise Unconfirmed("app_server_frame_limit")
            remaining = end - time.monotonic()
            if remaining <= 0:
                return None
            if not select.select([self.read_fd], [], [], remaining)[0]:
                return None
            try:
                chunk = os.read(self.read_fd, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                raise Unconfirmed("app_server_disconnected")
            self.total += len(chunk)
            if self.total > MAX_TOTAL:
                raise Unconfirmed("app_server_output_limit")
            self.pending += chunk


def _rpc(wire, rpc_id, method, params, *, buffer=None):
    wire.send({"id": rpc_id, "method": method, "params": params})
    while True:
        message = wire.receive()
        if message is None:
            continue
        if "method" not in message:
            if (type(message.get("id")) is not int or message["id"] != rpc_id
                    or "error" in message or type(message.get("result")) is not dict):
                raise Unconfirmed("app_server_rpc_unconfirmed")
            return message["result"]
        if "id" in message and buffer is None:
            raise Unconfirmed("app_server_unexpected_request")
        if buffer is not None:
            if len(buffer) >= MAX_START_EVENTS:
                raise Unconfirmed("app_server_start_event_limit")
            buffer.append(message)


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
             on_wait=lambda waiting: None):
    """Return legacy JSONL evidence only after the exact turn is terminal.

    A native server request is not a continuation marker. It is handled on
    the same connection by an isolated deterministic worker. Unsupported or
    privileged RPCs stop the turn, never receive an affirmative response.
    """
    _rpc(wire, 1, "initialize", {"clientInfo": {"name": "gway_agent_ops", "title": "GWay AgentOps",
         "version": "1"}, "capabilities": {"experimentalApi": True, "requestAttestation": False}})
    wire.send({"method": "initialized"})
    params = {"cwd": str(cwd)}
    method = "thread/start"
    if prior is not None:
        params.update(threadId=_thread_id(prior), excludeTurns=True)
        method = "thread/resume"
    thread = _owned_thread(_rpc(wire, 2, method, params), cwd, prior)
    if not guard():
        raise Unconfirmed("app_server_authorization_changed")
    early = []
    start = _rpc(wire, 3, "turn/start", {"threadId": thread,
        "input": [{"type": "text", "text": prompt, "text_elements": []}]}, buffer=early)
    turn_obj = start.get("turn")
    if type(turn_obj) is not dict:
        raise Unconfirmed("app_server_turn_missing")
    turn = _thread_id(turn_obj.get("id"))
    if turn_obj.get("status") not in ("inProgress", "completed", "failed", "interrupted"):
        raise Unconfirmed("app_server_unknown_turn_status")
    active = None
    running = None
    results = queue.Queue(maxsize=1)
    handled = set()
    session = uuid.uuid4().hex
    final = ""
    final_seen = False
    pending_reply = None

    def stop_wait():
        nonlocal active
        if active is not None:
            active[1].set()
            active = None
            on_wait(False)

    try:
        while True:
            # Consume notifications before a queued answer. Never use an
            # answer after observed completion/resolution or disconnection.
            message = early.pop(0) if early else wire.receive()
            if message is None:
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
                    # The fresh policy check may have taken time. Return to
                    # the wire and drain queued lifecycle events before sending.
                    pending_reply = (batch, answer)
                    continue
                batch, answer = pending_reply
                pending_reply = None
                if active is None or active[0] is not batch or active[1].is_set():
                    continue
                wire.send(answer)
                stop_wait()
                continue
            method = message.get("method")
            p = message.get("params")
            if "id" in message:
                if method != native.METHOD:
                    raise Unconfirmed("app_server_local_approval_or_unsupported_rpc")
                batch = native.parse(message, session=session)
                if (batch is None or batch.thread != thread or batch.turn != turn
                        or active is not None or (running is not None and running.is_alive())
                        or len(handled) >= MAX_QUESTIONS or not guard()):
                    raise Unconfirmed("app_server_unsupported_question")
                key = native.rpc_key(batch.rpc_id)
                if key in handled:
                    raise Unconfirmed("app_server_duplicate_request")
                handled.add(key)
                stop = threading.Event()
                active = (batch, stop)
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
            if method == "item/completed" and p.get("turnId") == turn:
                item = p.get("item")
                if type(item) is dict and item.get("type") == "agentMessage":
                    phase = item.get("phase")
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
                return _terminal_output(thread, final, status)
    finally:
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
        on_wait=lambda waiting: None):
    if not guard():
        raise Unconfirmed("app_server_disabled")
    deadline = time.monotonic() + timeout
    process = subprocess.Popen([executable, "app-server", "--listen", "stdio://"],
        cwd=cwd, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        return run_turn(Wire(process, deadline), cwd=cwd, prompt=prompt, prior=prior,
                        guard=guard, on_wait=on_wait)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, subprocess.SubprocessError):
        raise Unconfirmed("app_server_transport_unconfirmed") from None
    finally:
        _stop(process)
        process.stdout.close()
