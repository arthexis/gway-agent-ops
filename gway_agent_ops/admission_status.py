"""Read-only view of bounded AgentOps reservations and live work."""
from __future__ import annotations

import json
from pathlib import Path

from .dispatch import DEFAULT_STATE
from .capacity import capacity, locked, repo_lock, task_lock, unresolved
from .observation import observe
from .submission_states import DEFERRED


def status(*, state_dir: Path | None = None, display_snapshot: bool = False, _gate_fd=None) -> dict:
    root = Path(state_dir or DEFAULT_STATE)
    requests = root / "requests"
    gate = requests / "submission.lock"
    gate_busy = locked(gate) if _gate_fd is None else False
    if _gate_fd is not None:
        import os
        if not os.path.samestat(gate.lstat(), os.fstat(_gate_fd)):
            raise ValueError("submission gate changed")
    deferred = []
    for path in sorted(requests.glob("*.json")):
        if path.is_symlink():
            raise ValueError("unsafe request journal")
        record = json.loads(path.read_text(encoding="utf-8"))
        if record.get("state") in DEFERRED:
            outcome = observe(record["issue"], record["at"], state_dir=root)
            deferred.append({key: outcome[key] for key in ("issue", "at", "state", "reason",
                             "coordination_release_pending", "admission_owner") if key in outcome})
    pending = {"explicit_submissions": deferred} if deferred else {}
    from .repository_leases import inventory
    leases = inventory(root)
    if leases:
        pending["repository_leases"] = leases
    from .workspace_access import active as active_writers
    writers = active_writers(root)
    if writers:
        pending["external_writers"] = writers
    from .quota_suspension import public_status
    suspended = public_status(root)
    if suspended:
        pending["quota_suspensions"] = suspended
    from .quota_resume import retained_reservations
    retained = retained_reservations(root)
    if retained:
        # Keep the historical capacity-counted reservations field compatible.
        # These claims fence repositories without occupying a worker slot.
        pending["retained_resume_reservations"] = retained
    active = unresolved(root, display_snapshot=True) if display_snapshot else unresolved(root)
    legacy_busy = locked(root / "execution.lock")
    # A lock held without a corresponding durable identity is ambiguous:
    # never declare that worker capacity safe to reuse.
    repo_busy = [row for row in active if locked(task_lock(root, row[0]))]
    orphan_locks = False
    for path in root.glob("execution-repo-*.lock"):
        if (locked(path) and not any(repo_lock(root, row[0]) == path for row in active)
                and not any(repo_lock(root, row["repository"]) == path for row in writers)):
            orphan_locks = True
    limit = capacity()
    count = len(active)
    if not active and not legacy_busy and not gate_busy and not orphan_locks:
        return {"state": "idle", "available": True,
                "active_issue": None, "active_at": None,
                "active_count": 0, "capacity": limit, "reservations": [], **pending}
    if legacy_busy or gate_busy or orphan_locks or count > limit:
        state = "uncertain"
    elif repo_busy:
        state = "running"
    elif all(row[2] in ("requested", "provisioning") for row in active):
        state = "reserved"
    else:
        state = "uncertain"
    reservations = []
    for ref, at, observed in active:
        row = {"issue": ref, "at": at, "state": observed}
        # Retain old admission fields. Progress is optional and can never
        # override an accepted/terminal identity or a repository lock.
        snapshot = observe(ref, at, state_dir=root)
        # Optional read-only projection; never change capacity or reservation state.
        for field in ("progress", "native_wait", "resume_phase", "execution_state",
                      "capacity_state", "reservation_state", "resume_diagnostic"):
            if field in snapshot:
                row[field] = snapshot[field]
        reservations.append(row)
    return {"state": state,
            "available": (not legacy_busy and not gate_busy
                          and not orphan_locks and count < limit),
            "active_issue": active[0][0] if count == 1 else None,
            "active_at": active[0][1] if count == 1 else None,
            "active_count": count, "capacity": limit,
            "reservations": reservations, **pending}
