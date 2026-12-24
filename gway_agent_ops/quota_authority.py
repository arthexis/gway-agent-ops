"""Interpret the pinned App Server quota authority without exposing account IDs.

This is a conservative ordinary-included-usage admission gate, not a credit
purchase/spend authorization. Session snapshots remain observational only.
"""
import hashlib
import hmac

WEEKLY_ONLY_PLANS = ("pro", "prolite")
SUPPORTED_PLANS = ("plus", *WEEKLY_ONLY_PLANS)


def account_matches(reply, context):
    """Compare the backend account to the existing private account partition."""
    from .adaptive_budget import context_id
    aid = reply.get("accountId") if isinstance(reply, dict) else None
    if type(aid) is not str or not 1 <= len(aid) <= 256:
        return None
    try:
        active = context_id(runtime=lambda: context)
        digest = hashlib.sha256(("gway-agentops-quota-account-v1:" + aid).encode()).hexdigest()
        return hmac.compare_digest(active, digest)
    except (OSError, ValueError, TypeError, KeyError, UnicodeError):
        return None


def select_codex_bucket(reply):
    """Use the explicit Codex bucket, never an unrelated or ambiguous bucket."""
    if type(reply) is not dict:
        return None, "quota_bucket_unavailable"
    default = reply.get("rateLimits")
    by_id = reply.get("rateLimitsByLimitId")
    if by_id is not None:
        if type(by_id) is not dict:
            return None, "quota_bucket_unavailable"
        selected = by_id.get("codex")
        if type(selected) is not dict or selected.get("limitId") != "codex":
            return None, "quota_bucket_unavailable"
        # The backward-compatible mirror must agree when it claims the same
        # bucket; never combine windows from different observations.
        if type(default) is dict and default.get("limitId") == "codex":
            fields = ("planType", "primary", "secondary", "spendControlReached", "rateLimitReachedType")
            if any(default.get(k) != selected.get(k) for k in fields):
                return None, "quota_bucket_conflict"
        return selected, None
    if type(default) is dict and default.get("limitId") == "codex":
        return default, None
    return None, "quota_bucket_unavailable"


def assess(reply, *, account_match):
    """Return selected snapshot, fixed diagnostic reason, sanitized authority.

    Never treat a missing permission, unknown account, spending restriction
    or a reported reached limit as proof of ordinary usage availability.
    """
    reply = reply if type(reply) is dict else {}
    allowed = reply.get("ordinaryUsageAllowed")
    allowed = allowed if type(allowed) is bool else None
    match = account_match if type(account_match) is bool else None
    selected, reason = select_codex_bucket(reply)
    spend = selected.get("spendControlReached") if selected is not None else None
    reached = selected.get("rateLimitReachedType") if selected is not None else None
    plan = selected.get("planType") if selected and match is True else None
    if plan not in SUPPORTED_PLANS or reply.get("planType", plan) != plan:
        plan = None
    durations = []
    if selected and match is True:
        for key in ("primary", "secondary"):
            raw = selected.get(key)
            minutes = raw.get("windowDurationMins") if isinstance(raw, dict) else None
            if type(minutes) is int and 0 < minutes <= 525600:
                durations.append(minutes)
    authority = {
        "observed_window_minutes": sorted(durations),
        "plan": plan,
        "applicable_windows": (["weekly"] if plan in WEEKLY_ONLY_PLANS else
                               ["five_hour", "weekly"] if plan == "plus" else None),
        "ordinary_usage_allowed": allowed,
        "account_match": match,
        "bucket": "codex" if selected is not None else None,
        "spend_control_reached": spend if type(spend) is bool else None,
        "rate_limit_reached": (reached is not None) if selected is not None else None,
    }
    if match is not True:
        return None, "account_mismatch" if match is False else "account_unverified", authority
    if reason:
        return None, reason, authority
    if allowed is not True:
        return selected, "ordinary_usage_denied" if allowed is False else "ordinary_usage_unavailable", authority
    if spend is not None and spend is not False:
        return selected, "spend_control_reached", authority
    if reached is not None:
        return selected, "rate_limit_reached", authority
    if plan is None:
        return None, "plan_unverified", authority
    return selected, None, authority
