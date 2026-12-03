"""Local external repository lease preservation. No TTL-only takeover.

The reservation adapter owns the submission gate and canonical flock.
Bindings are created before a successful acquire response, never invented
for a preexisting lease. Receipts contain no bearer or digest in public output.
"""
import hashlib
import os
from pathlib import Path
import re

from . import background, workspace, workspace_parking as parking
from .dispatch import _private_directory

HEX = re.compile(r"[0-9a-f]{64}\Z")


def _id(repository, digest):
    if type(digest) is not str or not HEX.fullmatch(digest):
        raise ValueError("lease_identity_invalid")
    return hashlib.sha256(("gway-external-lease-v1\n" + repository + "\n" + digest).encode()).hexdigest()


def _path(root, repository, digest):
    return Path(root) / "external-lease-bindings" / (_id(repository, digest) + ".json")


def candidate(repository):
    """Only a marked checkout within the configured managed root is eligible."""
    try:
        base = parking._configured_root()
    except ValueError as exc:
        if str(exc) == "workspace_root_unconfigured":
            return None
        raise
    owner, name = repository.split("/")
    parent = workspace._match(base, owner)
    path = workspace._match(parent, name) if parent else None
    if path is None:
        return None
    workspace._validate(path, repository)
    snap = parking.snapshot(path, repository)
    return snap if snap["provenance"] is not None else None


def bind(root, repository, digest, snapshot):
    if snapshot is None:
        return
    path = _path(root, repository, digest)
    _private_directory(path.parent)
    if path.exists() or path.is_symlink():
        raise ValueError("external_lease_binding_exists")
    background._atomic(path, {"schema": 1, "repository": repository, **snapshot})


def binding(root, repository, digest):
    path = _path(root, repository, digest)
    if not path.exists() and not path.is_symlink():
        return None
    _private_directory(path.parent)
    row = background._read(path)
    if (type(row) is not dict or row.get("schema") != 1
            or row.get("repository") != repository
            or type(row.get("path")) is not str
            or type(row.get("provenance")) is not dict):
        raise ValueError("external_lease_binding_invalid")
    return row


def authorize_checkout(root, repository, digest, checkout):
    row = binding(root, repository, digest)
    if row is None:
        return  # legacy/unbound lease: explicit release only, never auto-park
    if checkout is None or parking.snapshot(Path(checkout), repository) != {
            k: row[k] for k in ("path", "identity", "provenance")}:
        raise ValueError("external_lease_checkout_changed")


def recover(root, repository, shared):
    """Under submission gate; acquire exact flock and inspect lease again."""
    from .repository_leases import path_for, require_local_activation
    from .workspace_access import _available
    from gway_reserve import Busy
    key = "repo:" + repository
    try:
        with shared.locked(key):
            row = shared._read(key)
            view = shared._public(key, row)
            if view["state"] != "expired":
                return view
            require_local_activation(root)
            _available(root, repository)
            bound = binding(root, repository, row["digest"])
            if bound is None:
                return {**view, "state": "reconcile_required", "reason": "workspace_unbound"}
            archive_id = _id(repository, row["digest"])
            parked = parking.park_bound(repository, bound, archive_id=archive_id,
                metadata={"repository": repository, "kind": "external_lease",
                          "archive_id": archive_id}, root=root)
            # Exact record remains protected by flock; confirm it before unlink.
            if shared._read(key) != row:
                raise ValueError("external_lease_changed")
            path = path_for(root, repository)
            path.unlink()
            background._sync_dir(path.parent)
            return {"resource": key, "state": "free", "reconciled": True,
                    "workspace": parked}
    except Busy:
        return {"resource": key, "state": "locked"}


def sweep(root, *, limit=4):
    """Bounded automatic recovery of eligible expired leases, no forced stop."""
    from .repository_leases import inventory, manage
    import time
    out = {"recovered": [], "unresolved": []}
    folder = Path(root) / "repository-leases"
    if not folder.exists() and not folder.is_symlink():
        return out
    # Avoid repeatedly selecting the same blocked repository. Rotate the
    # ordered candidate list each minute; no persistent scheduling service.
    candidates = [r["repository"] for r in inventory(root)
                  if r["state"] == "reconcile_required"]
    if candidates:
        start = (int(time.time() // 60) * limit) % len(candidates)
        candidates = (candidates[start:] + candidates[:start])[:limit]
    for repo in candidates:
        try:
            result = manage("reconcile", repo, root=root)
            out["recovered" if result.get("reconciled") else "unresolved"].append(repo)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            out["unresolved"].append(repo)
    return out


def archived(root):
    """Sanitized inventory of external parking receipts; never restore/delete."""
    folder = Path(root) / "workspace-parking"
    if not folder.exists() and not folder.is_symlink():
        return []
    _private_directory(folder)
    result = []
    for path in sorted(folder.glob("*.json")):
        row = background._read(path)
        if row.get("kind") != "external_lease":
            continue
        ident = row.get("archive_id")
        if type(ident) is not str or not HEX.fullmatch(ident) or path.stem != ident:
            raise ValueError("external_lease_receipt_invalid")
        state = row.get("phase")
        if state not in ("prepared", "parked"):
            raise ValueError("external_lease_receipt_invalid")
        archive = Path(row["parked"])
        # Report missing or replaced archives honestly; no path disclosure.
        if state == "parked":
            try:
                if parking._identity(archive) != row["identity"]:
                    state = "archive_unconfirmed"
            except (OSError, ValueError):
                state = "archive_unconfirmed"
        result.append({"repository": row["repository"], "archive": ".parked-" + ident,
                       "state": state})
    return result
