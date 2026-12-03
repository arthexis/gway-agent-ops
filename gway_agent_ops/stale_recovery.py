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
                      runner=subprocess.run) -> dict:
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
            outcome = release(ref, at, state_dir=root, runner=runner)
        except (ValueError, OSError, subprocess.TimeoutExpired):
            unresolved_pending.append(ref)
            continue
        if outcome["state"] in ("released", "already_terminal"):
            retired.append(ref)
    return {"recovered": retired, "unresolved": unresolved_pending}
