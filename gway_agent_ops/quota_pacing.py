"""Informational straight-line budget benchmark; never admission authority."""
from datetime import datetime, timezone
import math

from . import working_hours

DURATION_MINUTES = {"five_hour": 300, "weekly": 10080}
MAX_AGE_SECONDS = 900


def _instant(value):
    value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return value


def pacing(budgets, *, now=None):
    """Expected used percent at the same observation as the actual used percent.

    Not a prediction of availability, rate of future usage, or reset evidence.
    """
    now = now or datetime.now(timezone.utc)
    schedule = None
    loaded = False
    result = {}
    for name, minutes in DURATION_MINUTES.items():
        row = {"actual_used_percent": None, "linear_expected_used_percent": None,
               "working_linear_expected_used_percent": None}
        result[name] = row
        try:
            window = budgets[name]
            if window.get("applicable") is False or window.get("available") is not True:
                continue
            remaining = window["remaining_percent"]
            observed = _instant(window["observed_at"])
            reset = _instant(window["resets_at"])
            duration = minutes * 60
            to_reset = (reset - observed).total_seconds()
            age = (now - observed).total_seconds()
            if (type(remaining) not in (int, float) or not math.isfinite(remaining)
                    or not 0 <= remaining <= 100 or not 0 <= age <= MAX_AGE_SECONDS
                    or now >= reset or not 0 < to_reset <= duration):
                continue
            row.update(actual_used_percent=round(100 - remaining, 2),
                       linear_expected_used_percent=round(100 * (duration - to_reset) / duration, 2))
            if (window.get("source") == "codex_app_server_rate_limits"
                    and window.get("applicable") is True):
                if not loaded:
                    schedule = working_hours.schedule()
                    loaded = True
                if not schedule:
                    continue
                row["working_linear_expected_used_percent"] = working_hours.expected(
                    schedule, observed, reset, duration)
        except (OSError, KeyError, AttributeError, TypeError, OverflowError, ValueError):
            continue
    return result
