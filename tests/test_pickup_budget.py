from datetime import datetime, timezone
import subprocess
from unittest.mock import Mock, patch

from gway_agent_ops.pickup_budget import parse_limits, _stop_child, read_live_budgets
from gway_agent_ops.pickup_policy import budget_decision


NOW = datetime(2026, 11, 27, 8, 0, tzinfo=timezone.utc)


def response():
    return {"rateLimits": {
        "primary": {"usedPercent": 100, "windowDurationMins": 300,
                    "resetsAt": NOW.timestamp() + 60},
        "secondary": {"usedPercent": 32, "windowDurationMins": 10080,
                      "resetsAt": NOW.timestamp() + 86400}}}


def test_live_budget_normalization_and_replenishment():
    data = response()
    limits = parse_limits(data, observed=NOW)
    assert limits["five_hour"]["remaining_percent"] == 0
    assert limits["weekly"]["remaining_percent"] == 68
    assert budget_decision(limits, now=NOW) == "budget_exhausted"
    data["rateLimits"]["primary"]["usedPercent"] = 0
    assert budget_decision(parse_limits(data, observed=NOW), now=NOW) == "eligible"


def test_wrong_window_and_missing_data_fail_closed():
    data = response()
    data["rateLimits"]["secondary"]["windowDurationMins"] = 60
    assert budget_decision(parse_limits(data, observed=NOW), now=NOW) == "budget_unknown"
    assert budget_decision(parse_limits({}, observed=NOW), now=NOW) == "budget_unknown"


def test_quota_reader_cleanup_is_bounded_even_if_killed_child_cannot_be_reaped():
    process = Mock()
    process.wait.side_effect = [subprocess.TimeoutExpired("codex", 3), subprocess.TimeoutExpired("codex", 3)]
    assert not _stop_child(process)
    process.terminate.assert_called_once()
    process.kill.assert_called_once()
    assert process.wait.call_count == 2


def test_unreaped_reader_returns_unavailable_without_raising():
    process = Mock()
    process.stdin.write.side_effect = OSError("closed")
    process.wait.side_effect = [subprocess.TimeoutExpired("codex", 3), subprocess.TimeoutExpired("codex", 3)]
    with patch("gway_agent_ops.pickup_budget.runtime_context", return_value={"environment": {}}), \
         patch("gway_agent_ops.pickup_budget.resolve_codex_binary", return_value="/test/codex"), \
         patch("gway_agent_ops.pickup_budget.verify_version"), \
         patch("gway_agent_ops.pickup_budget.Wire", side_effect=OSError("closed")), \
         patch("gway_agent_ops.pickup_budget.subprocess.Popen", return_value=process):
        result = read_live_budgets()
    assert not result["five_hour"]["available"] and not result["weekly"]["available"]
    process.kill.assert_called_once()
