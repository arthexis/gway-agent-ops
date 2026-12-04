"""Bounded local Codex 0.173/0.174 JSON-RPC primitives; no payload logging.

Callers own process lifecycle, policy, and server-request handling. No implicit
reconnect or turn replay. A new connection requires explicit reconciliation.
"""
import json
import math
import os
import select
import subprocess
import time

MAX_LINE = 1024 * 1024
MAX_TOTAL = 32 * 1024 * 1024
MAX_START_EVENTS = 128
SUPPORTED_VERSION = "codex-cli 0.173.0"  # historical fixture baseline
SUPPORTED_VERSIONS = frozenset({SUPPORTED_VERSION, "codex-cli 0.174.0"})


class Unconfirmed(RuntimeError):
    """No authoritative RPC result; callers must not assume execution failed."""


# Allowlisted diagnostic reasons only; never expose exception/provider text.
DIAGNOSTIC_REASONS = frozenset({
    "app_server_deadline", "app_server_input_limit", "app_server_write_timeout",
    "app_server_write_failed", "app_server_frame_limit", "app_server_disconnected",
    "app_server_output_limit", "app_server_rpc_unconfirmed",
    "app_server_unexpected_request", "app_server_start_event_limit",
    "unsupported_codex_native_protocol", "codex_native_protocol_unavailable",
    "duplicate_rpc_key", "invalid_rpc_constant", "invalid_rpc_frame", "invalid_rpc_message",
    "app_server_rpc_error",
})


def diagnostic_reason(exc):
    if type(exc) in (Unconfirmed, ValueError) and len(exc.args) == 1:
        value = exc.args[0]
        if type(value) is str and value in DIAGNOSTIC_REASONS:
            return value
    return "unavailable"


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_rpc_key")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError("invalid_rpc_constant")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("invalid_rpc_constant")
    return number


def _decode(raw):
    if len(raw) > MAX_LINE or not raw.endswith(b"\n"):
        raise ValueError("invalid_rpc_frame")
    message = json.loads(raw, object_pairs_hook=_unique,
                         parse_constant=_invalid_constant, parse_float=_finite_float)
    if type(message) is not dict:
        raise ValueError("invalid_rpc_message")
    return message


def verify_version(executable, environment):
    try:
        result = subprocess.run([executable, "--version"], env=environment, capture_output=True,
                                text=True, timeout=5, check=True)
        if result.stdout.strip() not in SUPPORTED_VERSIONS:
            raise ValueError("unsupported_codex_native_protocol")
    except (OSError, subprocess.SubprocessError):
        raise ValueError("codex_native_protocol_unavailable") from None


class Wire:
    """Deadline-bound stdio, including writes; no raw RPC logging."""
    def __init__(self, process, deadline, *, max_total=MAX_TOTAL):
        self.process = process
        self.deadline = deadline
        self.pending = b""
        self.total = 0
        self.max_total = max_total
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
            if self.total > self.max_total:
                raise Unconfirmed("app_server_output_limit")
            self.pending += chunk


def _rpc(wire, rpc_id, method, params=None, *, buffer=None):
    request = {"id": rpc_id, "method": method}
    if params is not None:
        request["params"] = params
    wire.send(request)
    while True:
        message = wire.receive()
        if message is None:
            continue
        if "method" not in message:
            if (type(message.get("id")) is not int or message["id"] != rpc_id
                    or ("error" not in message and type(message.get("result")) is not dict)):
                raise Unconfirmed("app_server_rpc_unconfirmed")
            if "error" in message:
                raise Unconfirmed("app_server_rpc_error")
            return message["result"]
        if "id" in message and buffer is None:
            raise Unconfirmed("app_server_unexpected_request")
        if buffer is not None:
            if len(buffer) >= MAX_START_EVENTS:
                raise Unconfirmed("app_server_start_event_limit")
            buffer.append(message)


def initialize(wire, *, version="1", experimental=False):
    params = {"clientInfo": {"name": "gway_agent_ops", "title": "GWay AgentOps",
                             "version": version}}
    if experimental:
        params["capabilities"] = {"experimentalApi": True, "requestAttestation": False}
    result = _rpc(wire, 1, "initialize", params)
    wire.send({"method": "initialized"})
    return result
