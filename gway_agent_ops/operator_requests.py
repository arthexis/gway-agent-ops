"""Private operator-question bridge to GWay Remote P1.

No new network client, token, shell evaluation or model polling. The fixed
GWay Remote CLI owns authentication and the authoritative request ledger.
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from . import background
from .dispatch import _private_directory

CLI = "/usr/local/bin/gway-remote"
ENABLE = Path.home() / ".config/gway-agent-ops/operator-requests.enabled"
MAX_RECEIPT = 32768


def enabled():
    try:
        background._private_file(ENABLE)
        return ENABLE.stat().st_size <= 16 and ENABLE.read_text(encoding="ascii").strip() == "enabled"
    except (OSError, ValueError, UnicodeError):
        return False


def task_binding(token):
    if not background.ID.fullmatch(token or ""):
        raise ValueError("invalid_yield_context")
    return "agentops-" + hashlib.sha256(token.encode("ascii")).hexdigest()


def _dir():
    directory = background.STATE.parent / "operator-requests"
    _private_directory(directory)
    return directory


def _intent_path(request_id, token):
    if not background.ID.fullmatch(request_id or ""):
        raise ValueError("invalid_request_id")
    return _dir() / (request_id + "-" + task_binding(token) + ".json")


def call(*args, runner=subprocess.run):
    result = runner([CLI, "request", *args], check=False, capture_output=True, text=True,
                    timeout=12, stdin=subprocess.DEVNULL)
    if result.returncode != 0 or len(result.stdout.encode("utf-8")) > MAX_RECEIPT:
        raise ValueError("operator_request_unavailable")
    record = json.loads(result.stdout)
    if type(record) is not dict:
        raise ValueError("invalid_operator_receipt")
    return record


def _checked(record, request_id, binding):
    request = record.get("request")
    if (type(request) is not dict or request.get("id") != request_id
            or request.get("task_id") != binding
            or record.get("state") not in ("pending", "answered", "expired", "cancelled")):
        raise ValueError("operator_request_binding_mismatch")
    if record["state"] == "answered":
        answer = record.get("answer")
        if (type(answer) is not dict or set(answer) != {"id", "selected", "text"}
                or not background.ID.fullmatch(answer.get("id") or "")
                or type(answer["selected"]) is not list or len(answer["selected"]) > 8
                or any(type(x) is not str or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", x)
                       for x in answer["selected"])
                or len(set(answer["selected"])) != len(answer["selected"])
                or (answer["text"] is not None and (type(answer["text"]) is not str
                    or len(answer["text"]) > 2048 or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in answer["text"])))
                or (not answer["selected"] and not answer["text"])):
            raise ValueError("invalid_operator_answer")
    elif record.get("answer") is not None:
        raise ValueError("unexpected_operator_answer")
    return record


def ask(*, request_id, expires_at, title, message, choices, multiple=False, allow_text=False):
    from .continuation import require_yield_context
    if not enabled():
        raise ValueError("operator_requests_disabled")
    token = require_yield_context()
    binding = task_binding(token)
    path = _intent_path(request_id, token)
    # Only one question may be outstanding in a managed turn. Persist the
    # immutable intent before any network side effect; retry the same ID.
    expires = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    if expires.tzinfo is None or not 0 < (expires - datetime.now(timezone.utc)).total_seconds() <= 7*86400:
        raise ValueError("invalid_request_expiry")
    args = ["create", "--id", request_id, "--expires-at", expires_at,
            "--task-id", binding, "--message=" + message]
    for choice in choices:
        args.append("--choice=" + choice)
    if multiple:
        args.append("--multiple")
    if allow_text:
        args.append("--allow-text")
    args.extend(["--", title])
    intent = {"request_id": request_id, "binding": binding,
              "digest": hashlib.sha256(json.dumps(args, ensure_ascii=True).encode()).hexdigest()}
    with background._lock(_dir() / "intent.lock"):
        others = list(_dir().glob("*-" + binding + ".json"))
        if any(other != path for other in others):
            raise ValueError("operator_request_already_pending")
        if path.exists():
            if background._read(path) != intent:
                raise ValueError("operator_request_intent_changed")
        else:
            background._atomic(path, intent)
        record = _checked(call(*args), request_id, binding)
    if record["state"] not in ("pending", "answered"):
        raise ValueError("operator_request_closed")
    return "AGENT_OPS_ASK: " + request_id


def verify_intent(request_id, token):
    if not enabled():
        raise ValueError("operator_requests_disabled")
    intent = background._read(_intent_path(request_id, token))
    binding = task_binding(token)
    if intent.get("request_id") != request_id or intent.get("binding") != binding:
        raise ValueError("operator_request_intent_missing")
    record = status(request_id, binding)
    if record["state"] not in ("pending", "answered"):
        raise ValueError("operator_request_closed")
    return binding


def status(request_id, binding):
    if not enabled() or not background.ID.fullmatch(request_id or ""):
        raise ValueError("operator_requests_disabled_or_invalid")
    return _checked(call("get", request_id), request_id, binding)


def digest(answer):
    return hashlib.sha256(json.dumps(answer, sort_keys=True, ensure_ascii=True,
                                      separators=(",", ":")).encode()).hexdigest()
