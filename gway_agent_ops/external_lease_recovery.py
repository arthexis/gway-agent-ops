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
    """Bounded rotating sweep, with no forced stop or unbounded status probes."""
    from .repository_leases import path_for, manage
    from .workspace_access import _repo
    root = Path(root)
    out = {"recovered": [], "unresolved": []}
    folder = root / "repository-leases"
    if not folder.exists() and not folder.is_symlink():
        return out
    _private_directory(folder)
    cursor_path = root / "external-lease-sweep.json"
    # Serialize only the scan cursor, never an execution. The per-resource
    # adapter still acquires the normal admission and repository locks.
    with background._lock(root / "external-lease-sweep.lock", nonblocking=True):
        entries = []
        for path in folder.iterdir():
            if path.suffix == ".json":
                entries.append(path)
                if len(entries) > 4096:
                    raise ValueError("external_lease_inventory_limit")
        entries.sort(key=lambda p: p.name)
        if not entries:
            return out
        try:
            cursor = background._read(cursor_path)
        except FileNotFoundError:
            cursor = {"schema": 1, "last": ""}
        if (type(cursor) is not dict or cursor.get("schema") != 1
                or type(cursor.get("last")) is not str):
            raise ValueError("external_lease_cursor_invalid")
        start = next((i for i, p in enumerate(entries) if p.name > cursor["last"]), 0)
        batch = (entries[start:] + entries[:start])[:limit]
        for path in batch:
            repo = None
            try:
                row = background._read(path)
                resource = row.get("resource")
                if type(resource) is not str or not resource.startswith("repo:"):
                    raise ValueError("external_lease_record_invalid")
                repo = _repo(resource[5:])
                if path != path_for(root, repo):
                    raise ValueError("external_lease_record_invalid")
                from .distributed_leases import present as distributed_present
                if distributed_present(root, repo):
                    continue  # independently swept through its own durable journal
                result = manage("reconcile", repo, root=root)
                if result.get("reconciled"):
                    out["recovered"].append(repo)
                elif result["state"] == "reconcile_required":
                    out["unresolved"].append(repo)
            except FileNotFoundError:
                pass  # another authorized caller retired it
            except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                if repo is None:
                    raise
                out["unresolved"].append(repo)
            finally:
                background._atomic(cursor_path, {"schema": 1, "last": path.name})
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
