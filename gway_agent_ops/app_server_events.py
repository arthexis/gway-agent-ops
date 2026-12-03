"""Sanitized lifecycle projections for the pinned 0.173.0 protocol.

Classification only: no side effects, retry, authorization or scheduling.
An error notification alone is never a terminal outcome.
"""
from dataclasses import dataclass
import re

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
# Exact known variants from Codex 0.173.0's generated CodexErrorInfo.
# The schema also permits future strings/objects; never expose those verbatim.
STRING_CODES = frozenset({
    "contextWindowExceeded", "sessionBudgetExceeded", "usageLimitExceeded",
    "apiKeySpendLimitExceeded", "projectSpendLimitExceeded",
    "organizationSpendLimitExceeded", "rateLimitExceeded", "flexUnavailable",
    "serverOverloaded", "modelNotFound", "policyCapacityUnavailable",
    "cyberPolicy", "bioPolicy", "misalignmentPolicyViolation", "tooManyDenials",
    "internalServerError", "unauthorized", "badRequest", "threadRollbackFailed",
    "sandboxError", "other", "inferenceHookDenied",
})
HTTP_CODES = frozenset({
    "httpConnectionFailed", "responseStreamConnectionFailed",
    "responseStreamDisconnected", "responseTooManyFailedAttempts",
})
ERROR_CODES = STRING_CODES | HTTP_CODES | {"activeTurnNotSteerable"}


@dataclass(frozen=True)
class LifecycleEvent:
    kind: str
    thread_id: str
    turn_id: str
    status: str | None = None
    error_code: str | None = None
    will_retry: bool | None = None

    @property
    def quota_terminal(self):
        return (self.kind == "terminal" and self.status == "failed"
                and self.error_code == "usageLimitExceeded")


def _identity(value):
    return type(value) is str and UUID.fullmatch(value) is not None


def _error(value):
    if type(value) is not dict or type(value.get("message")) is not str:
        return None
    code = value.get("codexErrorInfo")
    if type(code) is str:
        return code if code in STRING_CODES else None
    if type(code) is not dict or len(code) != 1:
        return None
    name, detail = next(iter(code.items()))
    if type(detail) is not dict:
        return None
    if name in HTTP_CODES:
        status = detail.get("httpStatusCode")
        # Discard upstream status and all other provider fields; 429 alone
        # does not mean the included account quota was exhausted.
        if status is None or (type(status) is int and 0 <= status <= 65535):
            return name
    if name == "activeTurnNotSteerable" and type(detail.get("turnKind")) is str:
        return name
    return None


def lifecycle_event(message):
    """Project only valid, exact-thread/turn lifecycle notifications."""
    if type(message) is not dict or "id" in message:
        return None
    method, p = message.get("method"), message.get("params")
    if type(p) is not dict or not _identity(p.get("threadId")):
        return None
    if method == "error":
        if (not _identity(p.get("turnId")) or type(p.get("willRetry")) is not bool
                or type(p.get("error")) is not dict
                or type(p["error"].get("message")) is not str):
            return None
        return LifecycleEvent("error", p["threadId"], p["turnId"],
                              error_code=_error(p["error"]), will_retry=p["willRetry"])
    if method == "turn/completed":
        turn = p.get("turn")
        if (type(turn) is not dict or not _identity(turn.get("id"))
                or turn.get("status") not in ("completed", "failed", "interrupted")):
            return None
        return LifecycleEvent("terminal", p["threadId"], turn["id"],
                              status=turn["status"], error_code=_error(turn.get("error")))
    return None
