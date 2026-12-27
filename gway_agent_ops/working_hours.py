"""Optional display-only recurring local working windows."""
from datetime import datetime
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo


def _minute(value):
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError("invalid local time")
    return int(value[:2]) * 60 + int(value[3:])


def schedule():
    try:
        path = Path.home() / ".config/gway-agent-ops/working-hours.json"
        if not path.is_file() or path.stat().st_size > 4096:
            return None
        config = json.loads(path.read_text(encoding="utf-8"))
        if set(config) != {"timezone", "windows"} or type(config["windows"]) is not list:
            return None
        zone = ZoneInfo(config["timezone"])
        active = bytearray(1440)
        for span in config["windows"]:
            start, end = map(_minute, span.split("-"))
            if start == end:
                return None
            for minute in range(start, end if start < end else end + 1440):
                active[minute % 1440] = 1
        return zone, active
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError):
        return None


def expected(schedule, observed, reset, duration):
    """Intersect real UTC minutes with the local schedule, clipping both ends."""
    zone, active = schedule
    end = reset.timestamp()
    stop = observed.timestamp()
    cursor = end - duration
    total = elapsed = 0
    repeated = active + active
    # At most 10081 segments. Folds contribute twice and skipped minutes
    # never appear. Keep fractional seconds at observation and reset.
    while cursor < end:
        limit = min(end, (cursor // 60 + 1) * 60)
        local = datetime.fromtimestamp(cursor, zone)
        minute = local.hour * 60 + local.minute
        # Count whole UTC hours in C. Split at observation, partial minutes
        # and offset transitions (including half-hour DST changes).
        if (cursor % 60 == 0 and cursor + 3600 <= end
                and not cursor < stop < cursor + 3600
                and local.utcoffset() == datetime.fromtimestamp(cursor + 3540, zone).utcoffset()):
            seconds = repeated.count(1, minute, minute + 60) * 60
            total += seconds
            if cursor < stop:
                elapsed += seconds
            cursor += 3600
            continue
        if active[minute]:
            total += limit - cursor
            elapsed += max(0, min(stop, limit) - cursor)
        cursor = limit
    return round(100 * elapsed / total, 2) if total else None
