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


def test_linear_expected_is_same_observation_not_prediction(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    b = snapshot("plus")
    result = pacing(b, now=NOW + timedelta(seconds=60))
    assert result["five_hour"] == {"actual_used_percent": 35, "linear_expected_used_percent": 40, "working_linear_expected_used_percent": None, "working_linear_expected_used_percent": None}
    assert result["weekly"] == {"actual_used_percent": 25, "linear_expected_used_percent": 50, "working_linear_expected_used_percent": None, "working_linear_expected_used_percent": None}
    for name in ("pro", "prolite"):
        b = snapshot(name)
        result = pacing(b, now=NOW)
        assert result["five_hour"] == {"actual_used_percent": None, "linear_expected_used_percent": None, "working_linear_expected_used_percent": None}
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


def test_working_hours(monkeypatch, tmp_path):
    import json
    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / ".config/gway-agent-ops/working-hours.json"
    config.parent.mkdir(parents=True)
    key = "working_linear_expected_used_percent"

    def configure(*windows, zone="America/Monterrey"):
        config.write_text(json.dumps(dict(timezone=zone, windows=windows)))

    def weekly(hours):
        observed = start + timedelta(hours=hours)
        return snapshot("prolite", observed, 168-hours)

    start = datetime(2026, 12, 20, 14, tzinfo=timezone.utc)
    configure("08:00-23:00")
    doc = weekly(2)
    result = pacing(doc, now=start + timedelta(hours=2, minutes=9))
    assert result["weekly"][key] == 1.90
    assert result["weekly"]["linear_expected_used_percent"] == 1.19
    assert result["five_hour"][key] is None
    for hours in (15, 20, 24):
        row = pacing(weekly(hours), now=start + timedelta(hours=hours))["weekly"]
        assert row[key] == 14.29
        assert row["actual_used_percent"] == 25
    assert pacing(doc, now=start + timedelta(hours=3))["weekly"][key] is None
    doc["weekly"]["source"] = "codex_session_rate_limits"
    assert pacing(doc, now=start + timedelta(hours=2))["weekly"][key] is None
    for window in ("bad", "08:00-08:00", "25:00-12:00"):
        configure(window)
        assert pacing(weekly(0), now=start)["weekly"][key] is None
    configure("08:00-22:00", zone="Invalid/Zone")
    assert pacing(weekly(0), now=start)["weekly"][key] is None


def test_working_intersections(monkeypatch, tmp_path):
    from gway_agent_ops.working_hours import expected, schedule
    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / ".config/gway-agent-ops/working-hours.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"timezone":"America/New_York","windows":["22:00-03:00","01:00-03:00"]}')
    for date, value in [("2026-03-08T08:00:00Z", 50), ("2026-11-01T08:00:00Z", 40)]:
        reset = datetime.fromisoformat(date)
        assert expected(schedule(), reset-timedelta(hours=3), reset, 18000) == value
        assert expected(schedule(), reset, reset, 18000) == 100
    reset = NOW.replace(hour=20)
    assert expected(schedule(), reset, reset, 18000) is None
    reset = NOW.replace(hour=6, second=30)
    assert expected(schedule(), reset-timedelta(seconds=30), reset, 18000) == 99.72


def test_shared_status_midday_rollover(monkeypatch, tmp_path):
    from gway_agent_ops import quota_pacing
    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / ".config/gway-agent-ops/working-hours.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"timezone":"UTC","windows":["08:00-12:00","12:00-23:00"]}')
    key = "working_linear_expected_used_percent"
    with patch.object(quota_pacing, "datetime", wraps=datetime) as clock:
        clock.now.return_value = NOW
        for hours, expected in [(166, 1.90), (168, 0)]:
            b = snapshot("plus", weekly_hours=hours)
            status = status_data(**b)
            assert status["budget"] == b
            assert status["budget_pacing"]["weekly"][key] == expected
            assert status["budget_pacing"]["five_hour"][key] == 40


def test_schedule_loaded_once_only_for_fresh_live_windows():
    with patch("gway_agent_ops.working_hours.schedule", return_value=None) as load:
        pacing(snapshot("plus"), now=NOW + timedelta(minutes=16))
        session = snapshot("prolite")
        session["weekly"]["source"] = "codex_session_rate_limits"
        pacing(session, now=NOW)
        load.assert_not_called()
        pacing(snapshot("plus"), now=NOW)
        load.assert_called_once_with()


def test_hour_batches_match_minute_reference_across_dst():
    from zoneinfo import ZoneInfo
    from gway_agent_ops import working_hours as hours

    active = bytearray(int(i < 163 or i >= 1325) for i in range(1440))
    for zone, end in [("Australia/Lord_Howe", "2026-04-08T12:03:12Z"),
                      ("America/New_York", "2026-03-10T12:03:12Z"),
                      ("Asia/Kathmandu", "2026-02-01T12:03:12Z")]:
        tz = ZoneInfo(zone)
        reset = datetime.fromisoformat(end)
        observed = reset - timedelta(hours=99, seconds=37.5)
        cursor = reset.timestamp() - 604800
        elapsed = total = 0
        while cursor < reset.timestamp():
            limit = min(reset.timestamp(), (cursor // 60 + 1) * 60)
            local = datetime.fromtimestamp(cursor, tz)
            if active[local.hour * 60 + local.minute]:
                total += limit - cursor
                elapsed += max(0, min(observed.timestamp(), limit) - cursor)
            cursor = limit
        with patch.object(hours, "datetime", wraps=datetime) as clock:
            assert hours.expected((tz, active), observed, reset, 604800) == round(100 * elapsed / total, 2)
            assert clock.fromtimestamp.call_count < 700
