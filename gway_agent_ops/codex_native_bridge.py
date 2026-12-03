"""Local stdio app-server proxy. Remote only supported ordinary questions.

Other server RPCs (including permission, command and file approvals) are
forwarded unchanged to the local client. No listener, policy override, or
automatic authorization. A live request cannot be resumed on a new pipe.
"""
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import uuid

from . import codex_native_questions as native
from .runtime import resolve_codex_binary, runtime_context

MAX_LINE = 1024 * 1024
MAX_INTERCEPTED = 128
SUPPORTED_VERSION = "codex-cli 0.173.0"


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_rpc_key")
        result[key] = value
    return result


def _decode(raw):
    if len(raw) > MAX_LINE or not raw.endswith(b"\n"):
        raise ValueError("invalid_rpc_frame")
    message = json.loads(raw, object_pairs_hook=_unique)
    if type(message) is not dict:
        raise ValueError("invalid_rpc_message")
    return message


class Bridge:
    def __init__(self, to_client, to_server, *, worker=native.run_batch, emit=None, session=None):
        self.to_client = to_client
        self.to_server = to_server
        self.worker = worker
        self.emit = emit
        self.session = session or uuid.uuid4().hex
        self.active = None
        self.handled = set()
        self.workers = []

    def _stop(self):
        if self.active is not None:
            self.active[1].set()
            self.active = None

    def close(self):
        self._stop()

    def _resolved(self, message, batch):
        params = message.get("params")
        if type(params) is not dict or params.get("threadId") != batch.thread:
            return False
        method = message.get("method")
        if method == "serverRequest/resolved":
            try:
                return native.rpc_key(params.get("requestId")) == native.rpc_key(batch.rpc_id)
            except ValueError:
                return False
        if method == "thread/closed":
            return True
        if method == "turn/completed":
            turn = params.get("turn")
            return type(turn) is dict and turn.get("id") == batch.turn
        return False

    def server(self, raw):
        message = _decode(raw)
        if self.active and self._resolved(message, self.active[0]):
            self._stop()
        if self.active and "method" in message and "id" in message:
            if (native.rpc_key(message["id"]) == native.rpc_key(self.active[0].rpc_id)
                    and message["method"] != native.METHOD):
                raise ValueError("conflicting_server_rpc_id")
        if message.get("method") == native.METHOD and "id" in message:
            try:
                key = native.rpc_key(message["id"])
            except ValueError:
                key = None
            if key is not None and key in self.handled:
                # IDs are connection-local. Never submit a repeated native RPC.
                return
            # At most one live remote batch and one worker at a time.
            self.workers = [worker for worker in self.workers if worker.is_alive()]
            if (self.active is None and not self.workers and len(self.handled) < MAX_INTERCEPTED
                    and native.enabled()):
                batch = native.parse(message, session=self.session)
                if batch is not None:
                    stop = threading.Event()
                    self.active = (batch, stop)
                    self.handled.add(native.rpc_key(batch.rpc_id))

                    def run():
                        result = self.worker(batch, stop)
                        if self.emit is not None:
                            self.emit(("answer", (batch, result)))

                    worker = threading.Thread(target=run, daemon=True, name="codex-operator-question")
                    self.workers.append(worker)
                    worker.start()
                    return
        self.to_client(raw)

    def client(self, raw):
        message = _decode(raw)
        if "id" in message and "method" not in message:
            try:
                key = native.rpc_key(message["id"])
            except ValueError:
                key = None
            if self.active and key == native.rpc_key(self.active[0].rpc_id):
                # The intercepted question is not offered to the local client.
                # A stale or forged local reply must not win the remote race.
                return
        self.to_server(raw)

    def answer(self, batch, result):
        if self.active is None or self.active[0] is not batch or self.active[1].is_set():
            return
        self.active = None
        if result is None or not native.enabled():
            result = native.error(batch)
        if type(result) is not dict or native.rpc_key(result.get("id")) != native.rpc_key(batch.rpc_id):
            result = native.error(batch)
        self.to_server(json.dumps(result, ensure_ascii=True, separators=(",", ":")).encode() + b"\n")


def bridge_streams(source, target, server_source, server_target, *, worker=native.run_batch):
    events = queue.Queue(maxsize=128)
    stop = threading.Event()

    def enqueue(value):
        while not stop.is_set():
            try:
                events.put(value, timeout=0.2)
                return
            except queue.Full:
                continue

    def read(stream, side):
        try:
            while not stop.is_set():
                raw = stream.readline(MAX_LINE + 1)
                if not raw:
                    enqueue(("eof", side))
                    return
                enqueue((side, raw))
                if len(raw) > MAX_LINE or not raw.endswith(b"\n"):
                    return
        except (OSError, ValueError):
            enqueue(("eof", side))

    def write(stream, raw):
        stream.write(raw)
        stream.flush()

    bridge = Bridge(lambda raw: write(target, raw), lambda raw: write(server_target, raw),
                    worker=worker, emit=enqueue)
    for stream, side in ((source, "client"), (server_source, "server")):
        threading.Thread(target=read, args=(stream, side), daemon=True, name="codex-rpc-" + side).start()
    try:
        while True:
            side, value = events.get()
            if side == "eof":
                return 0
            if side == "client":
                bridge.client(value)
            elif side == "server":
                bridge.server(value)
            else:
                bridge.answer(*value)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return 1
    finally:
        stop.set()
        bridge.close()
        # A disconnected native RPC is never replayed into another server.
        # Allow a short cleanup attempt; remaining requests expire server-side.
        for running in bridge.workers:
            running.join(timeout=1)


def _stop_process(process):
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
            process.wait(timeout=2)
            return
        except ProcessLookupError:
            return
        except subprocess.TimeoutExpired:
            continue


def main():
    process = None
    try:
        if not native.enabled():
            raise ValueError("native_operator_requests_disabled")
        context = runtime_context()
        if not context["authentication_available"]:
            raise ValueError("codex_auth_unavailable")
        executable = resolve_codex_binary(environment=context["environment"])
        version = subprocess.run([executable, "--version"], env=context["environment"],
                                 capture_output=True, text=True, check=True, timeout=5).stdout.strip()
        if version != SUPPORTED_VERSION:
            raise ValueError("unsupported_codex_native_protocol")
        process = subprocess.Popen([executable, "app-server", "--listen", "stdio://"],
            env=context["environment"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True)
        return bridge_streams(sys.stdin.buffer, sys.stdout.buffer, process.stdout, process.stdin)
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError):
        print("agent: native Codex question bridge unavailable or disabled", file=sys.stderr)
        return 1
    finally:
        if process is not None:
            _stop_process(process)
