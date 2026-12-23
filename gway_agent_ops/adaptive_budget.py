"""Private quota observations and a shadow-only adaptive weekly forecast.

All usage is account-wide. We cannot exclude other clients or attribute quota
changes to a single task, so task endpoints are marked unverified and are not
used to learn task costs. No credentials or conversation content are stored.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import stat
from zoneinfo import ZoneInfo

from .pickup_policy import _instant, budget_decision
from .scheduler import ledger_path
from .task_ledger import TaskLedger

ZONE = ZoneInfo("America/Monterrey")
RETENTION = timedelta(days=35)
SAMPLE_INTERVAL = timedelta(minutes=55)
FAILURE_BACKOFF = timedelta(minutes=10)


def context_id(runtime=None):
    """Hash only the stable account identifier; never persist credentials or raw IDs."""
    from .runtime import runtime_context
    context = (runtime or runtime_context)()
    path = Path(context["codex_home"]) / "auth.json"
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
            or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_size > 65536):
        raise ValueError("auth_context_unavailable")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        current = os.fstat(fd)
        if ((current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
                or not stat.S_ISREG(current.st_mode) or current.st_mode & 0o077
                or current.st_uid != os.getuid() or current.st_nlink != 1 or current.st_size > 65536):
            raise ValueError("auth_context_changed")
        with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError("auth_context_unavailable")
        auth = json.loads(raw)
        tokens = auth.get("tokens") if isinstance(auth, dict) else None
        if not isinstance(tokens, dict):
            raise ValueError("account_identity_unavailable")
        account = tokens.get("account_id")
        if not isinstance(account, str) or not 1 <= len(account) <= 256:
            raise ValueError("account_identity_unavailable")
        return hashlib.sha256(("gway-agentops-quota-account-v1:" + account).encode()).hexdigest()
    finally:
        os.close(fd)


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS adaptive_quota_samples_v2 (
        observed_at TEXT NOT NULL, context TEXT NOT NULL, kind TEXT NOT NULL,
        task_id TEXT, short_remaining REAL, short_reset TEXT,
        weekly_remaining REAL NOT NULL, weekly_reset TEXT NOT NULL, duration_seconds REAL,
        PRIMARY KEY(observed_at,context,kind))""")
    db.execute("""CREATE TABLE IF NOT EXISTS adaptive_quota_attempts (
        context TEXT PRIMARY KEY, attempted_at TEXT NOT NULL)""")


def reserve_hourly(context, *, path=None, now=None):
    """Atomically limit concurrent reads and failed-read retry frequency."""
    now = now or datetime.now(timezone.utc)
    if (not isinstance(context, str) or len(context) != 64 or any(c not in "0123456789abcdef" for c in context)
            or not isinstance(now, datetime)
            or now.tzinfo is None or now.utcoffset() is None):
        raise ValueError("invalid_context")
    now = now.astimezone(timezone.utc)
    with TaskLedger(ledger_path(path)) as ledger:
        db = ledger.db
        schema(db)
        db.execute("BEGIN IMMEDIATE")
        try:
            row = db.execute("SELECT attempted_at FROM adaptive_quota_attempts WHERE context=?", (context,)).fetchone()
            if row and now - _instant(row[0]) < FAILURE_BACKOFF:
                db.execute("COMMIT")
                return False
            db.execute("INSERT OR REPLACE INTO adaptive_quota_attempts VALUES (?,?)", (context, now.isoformat()))
            db.execute("DELETE FROM adaptive_quota_attempts WHERE attempted_at < ?", ((now - RETENTION).isoformat(),))
            db.execute("COMMIT")
            return True
        except BaseException:
            db.execute("ROLLBACK")
            raise


def record(snapshot, context, *, kind="hourly", task_id=None, duration_seconds=None, path=None, now=None):
    now = now or datetime.now(timezone.utc)
    if (kind not in ("hourly", "task_start", "task_end") or not isinstance(context, str)
            or len(context) != 64 or any(c not in "0123456789abcdef" for c in context)):
        raise ValueError("invalid_sample")
    if kind != "hourly" and (not isinstance(task_id, str) or len(task_id) > 64):
        raise ValueError("invalid_task_identity")
    if duration_seconds is not None and (type(duration_seconds) not in (int, float)
            or not math.isfinite(duration_seconds) or not 0 <= duration_seconds <= 86400
            or kind != "task_end"):
        raise ValueError("invalid_duration")
    if budget_decision(snapshot, now=now) not in ("eligible", "budget_exhausted"):
        return False
    short, weekly = snapshot["five_hour"], snapshot["weekly"]
    observed = _instant(weekly["observed_at"])
    if short["available"]:
        observed = max(observed, _instant(short["observed_at"]))
    if short["available"] and abs((_instant(short["observed_at"]) - _instant(weekly["observed_at"])).total_seconds()) > 5:
        return False
    with TaskLedger(ledger_path(path)) as ledger:
        db = ledger.db
        schema(db)
        db.execute("BEGIN IMMEDIATE")
        try:
            if kind == "hourly":
                last = db.execute("SELECT observed_at FROM adaptive_quota_samples_v2 WHERE kind='hourly' AND context=? ORDER BY observed_at DESC LIMIT 1", (context,)).fetchone()
                if last and observed - _instant(last[0]) < SAMPLE_INTERVAL:
                    db.execute("COMMIT")
                    return False
            db.execute("INSERT OR IGNORE INTO adaptive_quota_samples_v2 VALUES (?,?,?,?,?,?,?,?,?)",
                (observed.isoformat(), context, kind, task_id, short["remaining_percent"],
                 short["resets_at"], weekly["remaining_percent"], weekly["resets_at"], duration_seconds))
            db.execute("DELETE FROM adaptive_quota_samples_v2 WHERE observed_at < ?", ((now - RETENTION).isoformat(),))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
    return True


def samples(*, path=None, context=None):
    """Read only bounded, sanitized samples; callers keep context private."""
    import sqlite3
    from contextlib import closing
    from urllib.parse import quote
    target = ledger_path(path)
    if not target.exists():
        return []
    # The active task store verifies ledger ownership and mode before the read.
    from .self_select_store import inspect
    inspect(path=path)
    with closing(sqlite3.connect("file:" + quote(str(target.absolute()), safe="/") + "?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='adaptive_quota_samples_v2'").fetchone():
            return []
        rows = db.execute("SELECT * FROM adaptive_quota_samples_v2 WHERE context=? ORDER BY observed_at DESC LIMIT 1200", (context,)).fetchall()
        return [dict(row) for row in reversed(rows)]


def _bucket(instant):
    local = instant.astimezone(ZONE)
    return (local.weekday() >= 5, local.hour // 4)


def _same_window(start, end, first_reset, second_reset):
    """Allow small reset-timestamp jitter, never an observed reset crossing."""
    a, b = _instant(first_reset), _instant(second_reset)
    return abs((a-b).total_seconds()) <= 60 and end < min(a, b) and start <= end


def summary(history):
    hourly = [r for r in history if r.get("kind") == "hourly"]
    starts = {r.get("task_id") for r in history if r.get("kind") == "task_start"}
    ends = {r.get("task_id") for r in history if r.get("kind") == "task_end"}
    pairs = (starts & ends) - {None}
    latest = None
    if pairs:
        end = next(r for r in reversed(history) if r.get("kind") == "task_end" and r.get("task_id") in pairs)
        start = next(r for r in history if r.get("kind") == "task_start" and r.get("task_id") == end["task_id"])
        def delta(name):
            if (start["short_reset"] is None) != (end["short_reset"] is None):
                return None
            if not start[name + "_reset"] or not end[name + "_reset"]:
                return None
            if not _same_window(_instant(start["observed_at"]), _instant(end["observed_at"]),
                                start[name + "_reset"], end[name + "_reset"]):
                return None
            value = start[name + "_remaining"] - end[name + "_remaining"]
            return value if value >= 0 else None
        latest = {"attribution": "unverified_account_wide", "duration_seconds": end.get("duration_seconds"),
                  "weekly_delta_percent": delta("weekly"), "five_hour_delta_percent": delta("short")}
    return {"hourly_samples": len(hourly),
            "first_observation": hourly[0]["observed_at"] if hourly else None,
            "last_observation": hourly[-1]["observed_at"] if hourly else None,
            "task_endpoint_pairs_unverified": len(pairs), "latest_task_sample": latest,
            "task_cost_source": "fixed_unverified_attribution", "mode": "shadow"}


def shadow(snapshot, history, *, now, calibration):
    """Forecast account-wide usage by local time of week, without dispatch.

    Samples must cover 48 complete hours across three dates. Hourly bucket
    rates use a recency-weighted upper quartile; the fixed baseline's weight
    decreases gradually over two weeks. Recent heavy use raises the first six
    forecast hours immediately. Costs
    and duration stay fixed because task-only attribution is unverified.
    """
    from .spare_budget import estimate
    fixed = estimate(snapshot, now=now, **calibration)
    result = {"mode": "shadow", "history": "insufficient", "valid_intervals": 0,
              "adaptive": None, "task_cost_source": "fixed_unverified_attribution"}
    if budget_decision(snapshot, now=now) != "eligible":
        result["history"] = "budget_unavailable"
        return result
    # Only the Codex bucket is admitted. A nullable short window distinguishes
    # weekly-only samples from two-window samples in this account partition.
    has_short = snapshot["five_hour"]["available"]
    hourly = []
    for row in history:
        if ("short_remaining" in row and (row["short_remaining"] is not None) != has_short):
            hourly.clear()
        elif row.get("kind") == "hourly":
            hourly.append(row)
    hourly.sort(key=lambda row: row["observed_at"])
    buckets = {}
    intervals = []
    for previous, current in zip(hourly, hourly[1:]):
        try:
            a, b = _instant(previous["observed_at"]), _instant(current["observed_at"])
            hours = (b-a).total_seconds()/3600
            if (a < now - timedelta(days=28) or b > now or not .5 <= hours <= 1.5
                    or previous["context"] != current["context"]
                    or not _same_window(a, b, previous["weekly_reset"], current["weekly_reset"])):
                continue
            before, after = float(previous["weekly_remaining"]), float(current["weekly_remaining"])
            if not (math.isfinite(before) and math.isfinite(after) and 0 <= before <= 100 and 0 <= after <= 100):
                continue
            delta = before - after
            if delta < 0:
                continue
            rate = delta / hours
            midpoint = a + (b-a)/2
            age_days = max(0.0, (now-midpoint).total_seconds()/86400)
            buckets.setdefault(_bucket(midpoint), []).append((rate, 2 ** (-age_days / 7)))
            intervals.append((a, b, rate))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    recent_intervals = [(a, b, r) for a, b, r in intervals if b >= now - timedelta(days=7)]
    dates = {a.astimezone(ZONE).date() for a, _, _ in recent_intervals}
    result["valid_intervals"] = len(intervals)
    result["recent_intervals"] = len(recent_intervals)
    result["covered_dates"] = len(dates)
    if (len(recent_intervals) < 48 or len(dates) < 3
            or not recent_intervals or max(b for _, b, _ in recent_intervals) < now - timedelta(hours=3)):
        return result
    baseline = calibration["normal_weekly_per_hour"]
    span_days = (max(b for _, b, _ in intervals) - min(a for a, _, _ in intervals)).total_seconds()/86400
    baseline_weight = max(.25, 1 - .75 * min(span_days/14, 1))
    reset = _instant(snapshot["weekly"]["resets_at"])
    hours_left = (reset-now).total_seconds()/3600
    if not 0 < hours_left <= 168:
        result["history"] = "invalid_reset_horizon"
        return result
    recent = [r for a, b, r in intervals if b >= now - timedelta(hours=6)]
    recent_rate = sum(recent)/len(recent) if len(recent) >= 2 else None
    prediction = 0.0
    step = 0.0
    bucket_covered = 0
    while step < hours_left:
        width = min(1.0, hours_left-step)
        values = buckets.get(_bucket(now + timedelta(hours=step+width/2)), [])
        rate = baseline
        if len(values) >= 3:
            ordered = sorted(values)
            threshold = .75 * sum(weight for _, weight in ordered)
            cumulative = 0.0
            upper = ordered[-1][0]
            for value, weight in ordered:
                cumulative += weight
                if cumulative >= threshold:
                    upper = value
                    break
            rate = baseline_weight * baseline + (1-baseline_weight) * upper
            if upper > baseline:
                rate = max(rate, upper)
            bucket_covered += 1
        if step < 6 and recent_rate is not None:
            rate = max(rate, recent_rate)
        prediction += rate * width
        step += width
    adaptive_profile = {**calibration, "normal_weekly_per_hour": prediction/hours_left}
    result.update(history="sufficient", forecast_normal_weekly_percent=prediction,
                  forecast_bucket_hours=bucket_covered, recent_rate=recent_rate,
                  baseline_weight=baseline_weight,
                  adaptive=estimate(snapshot, now=now, **adaptive_profile),
                  fixed_spare=fixed["spare"], fixed_reason=fixed["reason"])
    return result
