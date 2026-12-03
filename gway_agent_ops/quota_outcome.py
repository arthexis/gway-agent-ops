"""P3.1: pure classification of recorded managed turn outcomes.

This does not authorize recovery, reserve quota, release capacity, schedule
a task or read provider text. Only later stages may suspend/recover a task.
"""
from .app_server_events import ERROR_CODES

CATEGORIES = {
    "usageLimitExceeded": "included_usage_exhausted",
    "rateLimitExceeded": "rate_limited",
    "sessionBudgetExceeded": "session_budget_exhausted",
    "contextWindowExceeded": "context_exhausted",
    "apiKeySpendLimitExceeded": "spend_limit",
    "projectSpendLimitExceeded": "spend_limit",
    "organizationSpendLimitExceeded": "spend_limit",
    "flexUnavailable": "service_capacity",
    "serverOverloaded": "service_capacity",
    "policyCapacityUnavailable": "policy_block",
    "cyberPolicy": "policy_block",
    "bioPolicy": "policy_block",
    "misalignmentPolicyViolation": "policy_block",
    "tooManyDenials": "policy_block",
    "inferenceHookDenied": "policy_block",
    "unauthorized": "authentication",
    "modelNotFound": "configuration",
    "badRequest": "configuration",
    "sandboxError": "sandbox",
    "internalServerError": "service_error",
    "threadRollbackFailed": "execution_conflict",
    "activeTurnNotSteerable": "execution_conflict",
    "httpConnectionFailed": "transport_error",
    "responseStreamConnectionFailed": "transport_error",
    "responseStreamDisconnected": "transport_error",
    "responseTooManyFailedAttempts": "transport_error",
    "other": "unknown_failure",
}


def terminal_category(status, error_code):
    """The terminal state, not an earlier error notification, determines outcome."""
    if status == "completed":
        return "completed"
    if status == "interrupted":
        return "interrupted"
    if status != "failed":
        return "unconfirmed"
    return CATEGORIES.get(error_code, "unknown_failure") if type(error_code) is str else "unknown_failure"


def classify_record(row):
    """Derive a sanitized, fail-closed classification from validated journal data.

    Only a confirmed failed, reaped, non-interrupted turn is a candidate.
    Even then, this is evidence only: no quota reset or continuation authority.
    """
    if type(row) is not dict:
        row = {}
    phase = row.get("phase")
    terminal = phase in ("terminal_observed", "process_reaped")
    code = row.get("error_code")
    code = code if type(code) is str and code in ERROR_CODES else None
    status = row.get("terminal_status") if terminal else None
    category = terminal_category(status, code)
    return {
        "category": category,
        "error_code": code if terminal else None,
        "terminal_observed": terminal and status in ("completed", "failed", "interrupted"),
        "process_reaped": phase == "process_reaped",
        "quota_recovery_candidate": (
            phase == "process_reaped" and status == "failed"
            and code == "usageLimitExceeded" and row.get("interrupt") is None),
    }
