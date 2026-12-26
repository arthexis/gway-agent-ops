"""Conservative recovery of stale systemd submissions and stopped workers.

No process is stopped automatically. A stale timestamp by itself grants no
authority. Only an absent, inactive, job-free systemd transient unit may be
retired using the existing idempotent release journal. Accepted work with a
bound request marker can be marked interrupted, never successfully completed;
externally managed administrative effects are never inferred complete.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import subprocess

from .capacity import unresolved
from .dispatch import DEFAULT_STATE
from .runtime import systemd_user_environment
from .restore_issue import recovered

PENDING_GRACE = timedelta(minutes=5)
ACCEPTED_GRACE = timedelta(minutes=65)


def _absent_unit(ref: str, at: str, *, runner) -> bool:
    digest = hashlib.sha256((ref + "\n" + at).encode()).hexdigest()
    unit = "gway-agent-" + digest[:32] + ".service"
    keys = ("LoadState", "ActiveState", "Job", "MainPID",
            "ControlPID", "TasksCurrent", "ControlGroup")
    result = runner(
        ["systemctl", "--user", "show", unit,
         *("--property=" + key for key in keys)],
        capture_output=True, text=True, check=False, timeout=10,
        env=systemd_user_environment())
    if result.returncode != 0 or not isinstance(result.stdout, str):
        return False
    props = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if not sep or key not in keys or key in props:
            return False
        props[key] = value
    return (props.get("LoadState") == "not-found"
            and props.get("ActiveState") == "inactive"
            and props.get("Job") in ("0", "")
            and props.get("MainPID") == "0"
            and props.get("ControlPID") == "0"
            and props.get("TasksCurrent") in ("0", "[not set]")
            and props.get("ControlGroup") == "")


def reconcile_pending(*, state_dir: Path | None = None,
                      now: datetime | None = None,
                      runner=subprocess.run, max_candidates=None) -> dict:
    """Retire stale systemd requests only after proven supervisor absence.

    Unfinished accepted jobs require a matching request marker and a longer
    runtime grace; they produce an interruption receipt, never a success.
    No retry is ever performed. Direct/legacy jobs stay untouched.
    """
    root = Path(state_dir or DEFAULT_STATE)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ValueError("recovery requires timezone-aware UTC clock")
    retired = []
    unresolved_pending = []
    for ref, at, state in unresolved(root):
        if recovered(root, ref, at):
            continue
        if max_candidates is not None and len(retired) + len(unresolved_pending) >= max_candidates:
            break
        if state not in ("requested", "launch_unconfirmed", "provisioning", "accepted"):
            continue
        from .reporting import _key
        marker = root / "requests" / (_key(ref, at) + ".json")
        if marker.is_symlink():
            raise ValueError("unsafe request journal")
        # A delayed MCP grant may arrive long after the frozen identity.
        # Recovery grace starts when the supervisor was actually attempted,
        # not when the operator originally froze the identity.
        recover_at = at
        try:
            request = json.loads(marker.read_text(encoding="utf-8"))
        except FileNotFoundError:
            if state == "accepted":
                # Direct CLI has separately attested direct recovery.
                continue
        else:
            if (request.get("issue"), request.get("at")) != (ref, at):
                raise ValueError("invalid request journal")
            recover_at = request.get("launch_attempted_at", at)
            if not isinstance(recover_at, str):
                raise ValueError("invalid launch timestamp")
        try:
            since = datetime.fromisoformat(recover_at.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("invalid pending request timestamp") from None
        if since.tzinfo is None:
            raise ValueError("naive pending request timestamp")
        grace = ACCEPTED_GRACE if state == "accepted" else PENDING_GRACE
        if current - since < grace:
            continue
        try:
            absent = _absent_unit(ref, at, runner=runner)
        except (ValueError, OSError, subprocess.TimeoutExpired):
            absent = False
        if not absent:
            unresolved_pending.append(ref)
            continue
        # release() acquires the normal submission gate, independently
        # revalidates non-running state and fsyncs the durable release record.
        # If a race makes the unit active, release fails closed.
        from .nonblocking import release
        try:
            outcome = release(ref, at, state_dir=root, runner=runner,
                              pending_only=state != "accepted", automatic_absent=True)
        except (ValueError, OSError, subprocess.TimeoutExpired):
            unresolved_pending.append(ref)
            continue
        if outcome["state"] in ("released", "already_terminal"):
            retired.append(ref)
    return {"recovered": retired, "unresolved": unresolved_pending}



# Require both an old frozen identity and repeated orphan observations.
# The first observation is local and durable, because a grant may have
# arrived much later than the original request timestamp.
ORPHAN_GRACE = timedelta(hours=24)
ORPHAN_OBSERVATION_GRACE = timedelta(minutes=15)
MAX_ORPHAN_BATCH = 8


def reconcile_orphan_grants(*, state_dir=None, now=None, exclude=None):
    from .coordination import configured, reconcile_terminal
    from .observation import observe
    from .capacity import locked, task_lock
    from .continuation import incoming
    from .dispatch import timestamp
    import sqlite3
    root = Path(state_dir or DEFAULT_STATE)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("timezone_required")
    result = {"recovered": [], "unresolved": []}
    from .coordination import DB
    if not (root / DB).is_file() or (root / DB).is_symlink():
        return result
    box = configured(root)
    if box is None:
        return result
    cutoff = timestamp((current - ORPHAN_GRACE).isoformat())
    observed = timestamp(current.isoformat())
    mature = timestamp((current - ORPHAN_OBSERVATION_GRACE).isoformat())
    # Persist first observation of an old reserved identity. Never infer
    # grant age from the frozen request timestamp alone.
    with box.tx() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS orphan_observations (
            identity TEXT PRIMARY KEY, first_seen TEXT NOT NULL,
            last_checked TEXT NOT NULL)""")
        db.execute("""DELETE FROM orphan_observations WHERE identity NOT IN
                      (SELECT identity FROM intents WHERE state='reserved')""")
        candidates = [dict(row) for row in db.execute(
            """SELECT i.identity,i.ref,i.at,o.first_seen
               FROM intents i LEFT JOIN orphan_observations o USING(identity)
               WHERE i.state='reserved' AND i.at<=?
               ORDER BY COALESCE(o.last_checked,''),i.at,i.identity LIMIT ?""",
            (cutoff, MAX_ORPHAN_BATCH))]
        for item in candidates:
            db.execute("""INSERT INTO orphan_observations VALUES (?,?,?)
                ON CONFLICT(identity) DO UPDATE SET last_checked=excluded.last_checked""",
                (item["identity"], observed, observed))
    for item in candidates:
        ref, at = item["ref"], item["at"]
        try:
            if recovered(root, ref, at):
                continue
            # A caller actively retrying the same frozen identity gets its
            # grant, even if an earlier observer considered it abandoned.
            if (exclude is not None and (ref.casefold(), at) == (exclude[0].casefold(), exclude[1])) or (observe(ref, at, state_dir=root)["state"] != "unknown"
                    or incoming(ref, at, root) is not None):
                with box.tx() as db:
                    db.execute("DELETE FROM orphan_observations WHERE identity=?", (item["identity"],))
                continue
            if locked(root / "execution.lock") or locked(task_lock(root, ref)):
                with box.tx() as db:
                    db.execute("DELETE FROM orphan_observations WHERE identity=?", (item["identity"],))
                result["unresolved"].append(ref)
                continue
            if item["first_seen"] is None or item["first_seen"] > mature:
                continue
            reconcile_terminal(ref, at, root=root, orphan_only=True,
                               orphan_first_seen=item["first_seen"])
            result["recovered"].append(ref)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
            result["unresolved"].append(ref)
    return result
