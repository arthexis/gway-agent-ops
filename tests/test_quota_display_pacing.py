from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from gway_agent_ops import quota_display, pickup_budget
from gway_agent_ops.contracts import status_data, budget_window
from gway_agent_ops.quota_pacing import pacing

NOW = datetime(2026, 12, 25, 12, tzinfo=timezone.utc)


def snapshot(plan, observed=NOW, weekly_hours=84):
    raw = {"planType": plan, "primary": {"windowDurationMins": 10080,
           "usedPercent": 25, "resetsAt": (observed + timedelta(hours=weekly_hours)).timestamp()},
           "secondary": None}
    if plan == "plus":
        raw["secondary"] = {"windowDurationMins": 300, "usedPercent": 35,
                            "resetsAt": (observed + timedelta(hours=3)).timestamp()}
    return pickup_budget.parse_limits({"rateLimits": raw}, observed=observed)


def test_linear_expected_is_same_observation_not_prediction():
    b = snapshot("plus")
    result = pacing(b, now=NOW + timedelta(seconds=60))
    assert result["five_hour"] == {"actual_used_percent": 35, "linear_expected_used_percent": 40}
    assert result["weekly"] == {"actual_used_percent": 25, "linear_expected_used_percent": 50}
    for name in ("pro", "prolite"):
        b = snapshot(name)
        result = pacing(b, now=NOW)
        assert result["five_hour"] == {"actual_used_percent": None, "linear_expected_used_percent": None}
        assert result["weekly"]["linear_expected_used_percent"] == 50


def test_invalid_observations_do_not_produce_pacing():
    for hours in (-1, 0, 169):
        assert pacing(snapshot("pro", weekly_hours=hours), now=NOW)["weekly"]["linear_expected_used_percent"] is None
    assert pacing(snapshot("pro"), now=NOW + timedelta(minutes=16))["weekly"]["linear_expected_used_percent"] is None
    assert pacing(snapshot("pro", observed=NOW + timedelta(seconds=1)), now=NOW)["weekly"]["linear_expected_used_percent"] is None


def test_display_cache_private_and_bound_to_account(tmp_path):
    b = snapshot("prolite")
    with patch.object(quota_display, "_directory", return_value=tmp_path):
        assert quota_display.publish("account-hash", b, now=NOW)
        assert (tmp_path / quota_display.NAME).stat().st_mode & 0o777 == 0o600
        assert quota_display.read("account-hash", now=NOW) == b
        assert quota_display.read("other-account", now=NOW) is None
        assert quota_display.read("account-hash", now=NOW + timedelta(minutes=16)) is None
    with patch.object(quota_display, "_directory", side_effect=FileNotFoundError):
        assert not quota_display.publish("account-hash", b, now=NOW)
        assert quota_display.read("account-hash", now=NOW) is None


def test_status_plan_only_from_coherent_live_windows():
    b = snapshot("prolite")
    status = status_data(**b)
    assert status["quota"]["plan"] == "prolite"
    assert status["quota"]["applicable_windows"] == ["weekly"]
    assert status["budget"]["five_hour"]["applicable"] is False
    legacy = budget_window(remaining_percent=90, source="codex_session_rate_limits", observed_at=NOW.isoformat())
    assert status_data(weekly=legacy)["quota"]["plan"] is None
