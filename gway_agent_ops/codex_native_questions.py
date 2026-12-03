"""Opt-in native Codex request_user_input adapter (app-server 0.173 protocol).

This is a live RPC bridge, not a P3 durable continuation. It has no authority
over approval RPCs, secret questions, or other app-server methods.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import time

from . import background, operator_requests

METHOD = "item/tool/requestUserInput"
FLAG = Path.home() / ".config/gway-agent-ops/native-operator-requests.enabled"
MAX_QUESTIONS = 4
WAIT_SECONDS = 600
POLL_SECONDS = 5


def enabled():
    try:
        background._private_file(FLAG)
        return (operator_requests.enabled() and FLAG.stat().st_size <= 16
                and FLAG.read_text(encoding="ascii").strip() == "enabled")
    except (OSError, ValueError, UnicodeError):
        return False


def _text(value, limit, *, empty=False):
    if (type(value) is not str or len(value) > limit
            or (not empty and not value.strip())
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        raise ValueError("unsupported_native_question")
    return value


def rpc_key(value):
    if type(value) is int and -(2**53) < value < 2**53:
        return ("number", value)
    if type(value) is str and 0 < len(value) <= 128:
        return ("string", value)
    raise ValueError("unsupported_rpc_id")


@dataclass(frozen=True)
class Question:
    native_id: str
    request_id: str
    title: str
    message: str
    options: tuple
    allow_text: bool

    def choices(self):
        return [{"id": "option-" + str(i + 1), "label": display}
                for i, (_, display) in enumerate(self.options)]

    def create_args(self, binding, expires):
        args = ["create", "--id", self.request_id, "--expires-at", expires,
                "--task-id", binding, "--message=" + self.message]
        args += ["--choice=" + c["id"] + ":" + c["label"] for c in self.choices()]
        if self.allow_text:
            args.append("--allow-text")
        return args + ["--", self.title]

    def convert(self, answer):
        selected = answer["selected"]
        text = answer["text"]
        labels = {c["id"]: option[0] for c, option in zip(self.choices(), self.options)}
        if (len(selected) > 1 or any(key not in labels for key in selected)
                or (text is not None and not self.allow_text)):
            raise ValueError("invalid_native_answer")
        # The native schema is an array of strings. Return original option
        # labels, not display descriptions or GWay synthetic identifiers.
        values = [labels[key] for key in selected]
        if text is not None:
            values.append(text)
        if not values:
            raise ValueError("empty_native_answer")
        return {"answers": values}


@dataclass(frozen=True)
class Batch:
    rpc_id: object
    thread: str
    turn: str
    item: str
    binding: str
    expires: str
    questions: tuple


def parse(message, *, session, now=None):
    """Only known, blocking, nonsecret question requests are remote eligible.

    Validate the whole batch before creating anything; otherwise leave the
    original RPC untouched for the local client.
    """
    if type(message) is not dict or message.get("method") != METHOD or "id" not in message:
        return None
    try:
        key = rpc_key(message["id"])
        p = message["params"]
        if type(p) is not dict or p.get("isBlocking") is not True:
            return None
        if set(p) - {"threadId", "turnId", "itemId", "questions", "isBlocking", "autoResolutionMs"}:
            return None
        if p.get("autoResolutionMs") is not None:
            return None
        thread, turn, item = [_text(p[k], 128) for k in ("threadId", "turnId", "itemId")]
        raw = p["questions"]
        if type(raw) is not list or not 1 <= len(raw) <= MAX_QUESTIONS:
            return None
        identity = json.dumps([session, key, thread, turn, item], ensure_ascii=True, separators=(",", ":"))
        binding = "codex-native-" + hashlib.sha256(identity.encode()).hexdigest()
        questions = []
        seen = set()
        for q in raw:
            if (type(q) is not dict or set(q) != {"id", "header", "question", "isOther", "isSecret", "options"}
                    or q["isSecret"] is not False or type(q["isOther"]) is not bool):
                return None
            native_id = _text(q["id"], 128)
            if native_id in seen:
                return None
            seen.add(native_id)
            title = _text(q["header"], 160)
            message_text = _text(q["question"], 2048)
            opts = q["options"]
            if opts is None:
                opts = []
            if type(opts) is not list or len(opts) > 8:
                return None
            options = []
            for opt in opts:
                if type(opt) is not dict or set(opt) != {"label", "description"}:
                    return None
                label = _text(opt["label"], 160)
                description = _text(opt["description"], 160, empty=True)
                display = _text(label + (" — " + description if description else ""), 160)
                options.append((label, display))
            if len({label for label, _ in options}) != len(options):
                return None
            rid = hashlib.sha256((identity + "\n" + native_id).encode()).hexdigest()[:32]
            questions.append(Question(native_id, rid, title, message_text, tuple(options),
                                      q["isOther"] or not options))
        expires = ((now or datetime.now(timezone.utc)) + timedelta(seconds=WAIT_SECONDS)).isoformat(
            timespec="microseconds").replace("+00:00", "Z")
        return Batch(message["id"], thread, turn, item, binding, expires, tuple(questions))
    except (ValueError, TypeError, KeyError, UnicodeError):
        return None


def error(batch):
    return {"id": batch.rpc_id, "error": {"code": -32001, "message": "Operator response unavailable"}}


def _receipt(record, batch, question):
    record = operator_requests._checked(record, question.request_id, batch.binding)
    expected = {"id": question.request_id, "task_id": batch.binding, "title": question.title,
                "question": question.message, "choices": question.choices(),
                "multiple": False, "allow_text": question.allow_text, "expires_at": batch.expires}
    if record["request"] != expected:
        raise ValueError("native_question_receipt_mismatch")
    return record


def run_batch(batch, stop, *, call=None, clock=time.monotonic, interval=POLL_SECONDS, journal=True, is_enabled=enabled):
    """Submit immutable individual cards; only answer the live RPC when all
    cards are answered. Never use a partial answer or retry an uncertain POST
    with a different identity. Stop/cancel is best effort; server expiry wins.
    """
    call = call or operator_requests.call
    deadline = clock() + WAIT_SECONDS
    pending = {}
    answers = {}
    try:
        if journal:
            directory = operator_requests._dir() / "native"
            background._private_directory(directory)
            # Retain only IDs and a question digest, not raw text or answers.
            for question in batch.questions:
                path = directory / (question.request_id + ".json")
                row = {"request_id": question.request_id, "binding": batch.binding,
                       "expires_at": batch.expires,
                       "digest": hashlib.sha256(json.dumps(question.create_args(batch.binding, batch.expires),
                                                           ensure_ascii=True).encode()).hexdigest()}
                with background._lock(directory / "intent.lock"):
                    if path.exists() and background._read(path) != row:
                        raise ValueError("native_question_intent_conflict")
                    if not path.exists():
                        background._atomic(path, row)
        for question in batch.questions:
            if stop.is_set() or clock() >= deadline or not is_enabled():
                return None if stop.is_set() else error(batch)
            # Track uncertain submissions too, so a lost create response can
            # still be cancelled by exact ID during cleanup.
            pending[question.request_id] = question
            receipt = _receipt(call(*question.create_args(batch.binding, batch.expires)), batch, question)
            if receipt["state"] == "answered":
                answers[question.native_id] = question.convert(receipt["answer"])
                pending.pop(question.request_id)
            elif receipt["state"] != "pending":
                return error(batch)
        while pending:
            if stop.is_set():
                return None
            if not is_enabled() or clock() >= deadline or stop.wait(min(interval, max(0, deadline - clock()))):
                return None if stop.is_set() else error(batch)
            for rid, question in list(pending.items()):
                if stop.is_set() or clock() >= deadline or not is_enabled():
                    return None if stop.is_set() else error(batch)
                receipt = _receipt(call("get", rid), batch, question)
                if receipt["state"] == "answered":
                    answers[question.native_id] = question.convert(receipt["answer"])
                    pending.pop(rid)
                elif receipt["state"] != "pending":
                    return error(batch)
        if stop.is_set() or clock() >= deadline or not is_enabled():
            return None if stop.is_set() else error(batch)
        return {"id": batch.rpc_id, "result": {"answers": answers}}
    except (OSError, ValueError, TypeError, RuntimeError, KeyError, __import__("subprocess").SubprocessError):
        return None if stop.is_set() else error(batch)
    finally:
        for rid in pending:
            try:
                call("cancel", rid)
            except (OSError, ValueError, RuntimeError, TypeError, KeyError, __import__("subprocess").SubprocessError):
                pass
