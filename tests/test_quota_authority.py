"""Pinned 0.173 ordinary-usage and metered-bucket admission regressions."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from unittest.mock import Mock, patch

import pytest

from gway_agent_ops import pickup_budget as probe
from gway_agent_ops.quota_authority import assess, account_matches
from gway_agent_ops.pickup_policy import budget_decision


def reply():
    now = datetime.now(timezone.utc).timestamp()
    bucket = {"limitId": "codex", "primary": {"usedPercent": 0,
              "windowDurationMins": 300, "resetsAt": int(now + 300)},
              "secondary": {"usedPercent": 2, "windowDurationMins": 10080,
              "resetsAt": int(now + 3600)}, "spendControlReached": False}
    return {"accountId": "synthetic-private-account", "ordinaryUsageAllowed": True,
            "rateLimits": deepcopy(bucket), "rateLimitsByLimitId": {"codex": bucket}}


def test_explicit_codex_bucket_and_permission():
    data = reply()
    bucket, reason, authority = assess(data, account_match=True)
    assert bucket == data["rateLimitsByLimitId"]["codex"]
    assert reason is None and authority["ordinary_usage_allowed"] is True
    assert data["accountId"] not in json.dumps(authority)


@pytest.mark.parametrize("allowed,reason", [(False,"ordinary_usage_denied"),
    (None,"ordinary_usage_unavailable"), (1,"ordinary_usage_unavailable"),
    ("true","ordinary_usage_unavailable")])
def test_percentage_is_not_permission(allowed, reason):
    data = reply()
    data["ordinaryUsageAllowed"] = allowed
    assert assess(data, account_match=True)[1] == reason


@pytest.mark.parametrize("match,reason", [(False,"account_mismatch"),(None,"account_unverified")])
def test_unknown_or_wrong_account_does_not_expose_snapshot(match, reason):
    selected, actual, _ = assess(reply(), account_match=match)
    assert selected is None and actual == reason


def test_bucket_conflict_and_unrelated_bucket_are_not_admissible():
    data = reply()
    data["rateLimits"]["primary"]["usedPercent"] = 25
    assert assess(data, account_match=True)[1] == "quota_bucket_conflict"
    data = reply()
    data["rateLimitsByLimitId"] = {"other": data["rateLimits"]}
    assert assess(data, account_match=True)[1] == "quota_bucket_unavailable"
    del data["rateLimitsByLimitId"]
    assert assess(data, account_match=True)[1] is None
    data["rateLimits"]["limitId"] = "other"
    assert assess(data, account_match=True)[1] == "quota_bucket_unavailable"


@pytest.mark.parametrize("key,value,reason", [("spendControlReached",True,"spend_control_reached"),
    ("rateLimitReachedType","synthetic","rate_limit_reached")])
def test_reached_limits_block_ordinary_admission(key, value, reason):
    data = reply()
    data["rateLimits"][key] = value
    data["rateLimitsByLimitId"]["codex"][key] = value
    assert assess(data, account_match=True)[1] == reason


def test_binding_reuses_private_account_partition():
    data = reply()
    digest = hashlib.sha256(("gway-agentops-quota-account-v1:" + data["accountId"]).encode()).hexdigest()
    with patch("gway_agent_ops.adaptive_budget.context_id", return_value=digest):
        assert account_matches(data, {}) is True
        data["accountId"] = "different"
        assert account_matches(data, {}) is False
        del data["accountId"]
        assert account_matches(data, {}) is None


@pytest.mark.parametrize("permission", [True, False, None])
def test_live_probe_separates_observation_from_admission(permission):
    data = reply()
    data["ordinaryUsageAllowed"] = permission
    child = Mock()
    with patch.object(probe, "runtime_context", return_value={"environment": {}}), \
         patch.object(probe, "resolve_codex_binary", return_value="codex"), \
         patch.object(probe, "verify_version"), \
         patch.object(probe.subprocess, "Popen", return_value=child), \
         patch.object(probe, "Wire"), patch.object(probe, "initialize"), \
         patch.object(probe, "_rpc", return_value=data), \
         patch.object(probe, "account_matches", return_value=True):
        diagnostic = probe.read_live_budgets_diagnostic()
        budgets = probe.read_live_budgets()
    assert diagnostic["observed_budgets"]["five_hour"]["remaining_percent"] == 100
    assert diagnostic["stage"] == ("ok" if permission is True else "quota_authority")
    assert budget_decision(budgets, now=datetime.now(timezone.utc)) == (
        "eligible" if permission is True else "budget_unknown")
    assert data["accountId"] not in json.dumps(diagnostic)
