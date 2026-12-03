"""Staged local repository lease adapter.

All mutations use canonical repo flock and submission gate. Disabled by
default; coordinated nodes cannot acquire local-only durable leases.
Existing lease presence blocks all admission even without the library.
"""
import os
from pathlib import Path
import stat

from . import background, capacity
from .dispatch import DEFAULT_STATE, _private_directory
from .workspace_access import _repo, _available


def path_for(root, ref):
    return Path(root) / "repository-leases" / (capacity.repo_lock(root, ref).stem + ".json")


def present(root, ref):
    path = path_for(root, ref)
    folder = path.parent
    if folder.exists() or folder.is_symlink():
        st = folder.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise ValueError("repository_lease_directory_unsafe")
    from .distributed_leases import present as distributed_present
    return path.exists() or path.is_symlink() or distributed_present(root, ref)


def store(root):
    try:
        from gway_reserve import Store
    except ModuleNotFoundError as exc:
        raise ValueError("reservation_library_unavailable") from exc
    return Store(legacy_root=root, repository_adapter=True,
                 root=Path(root)/"reservation-adapter")


def require_local_activation(root):
    from .coordination import configured
    # Only explicitly migrated owner-local installations, never a node
    # enrolled in distributed coordination. An absent flag is not enablement.
    marker = Path(root) / "repository-leases-enabled.json"
    try:
        record = background._read(marker)
    except FileNotFoundError:
        raise ValueError("repository_leases_not_enabled") from None
    if record != {"schema": 1, "mode": "local-only", "admission_migrated": True}:
        raise ValueError("repository_lease_activation_invalid")
    if configured(root) is not None:
        raise ValueError("repository_leases_require_watchtower")


def manage(action, repository=None, *, owner=None, ttl=1800, token=None, root=None):
    if action not in ("list", "archives"):
        repository = _repo(repository)
    elif repository is not None:
        raise ValueError("repository_list_requires_no_repository")
    root = Path(root or DEFAULT_STATE)
    _private_directory(root)
    requests = root / "requests"
    _private_directory(requests)
    with background._lock(requests / "submission.lock", nonblocking=True):
        if action == "list":
            return inventory(root)
        if action == "archives":
            from .external_lease_recovery import archived
            return archived(root)
        if action == "status":
            return project(root, repository)
        from .distributed_leases import present as distributed_present
        if distributed_present(root, repository):
            raise ValueError("distributed_lease_requires_adapter")
        resource = "repo:" + repository
        shared = store(root)
        if action == "acquire":
            require_local_activation(root)
            from .external_lease_recovery import candidate, bind
            import hashlib
            snapshot = None
            def guard():
                nonlocal snapshot
                _available(root, repository)
                snapshot = candidate(repository)
            result = shared.acquire(resource, owner=owner, ttl=ttl, guard=guard)
            # If binding persistence fails, no successful token is returned;
            # the lease remains fenced for explicit reconciliation.
            digest = hashlib.sha256(result["reservation"].encode()).hexdigest()
            bind(root, repository, digest, snapshot)
            return result
        if action == "renew":
            require_local_activation(root)
            return shared.renew(resource, token=token, ttl=ttl)
        if action == "release":
            return shared.release(resource, token=token)
        if action == "reconcile":
            from .external_lease_recovery import recover
            return recover(root, repository, shared)
        raise ValueError("repository_lease_action_invalid")


def authorize_writer(root, repository, token, checkout=None):
    from .distributed_leases import present as distributed_present, authorize_locked
    if distributed_present(root, repository):
        return authorize_locked(root, repository, token, checkout, store(root))
    if present(root, repository) or token is not None:
        require_local_activation(root)
        shared = store(root)
        key = "repo:" + repository
        shared.authorize_locked(key, token=token)
        row = shared._read(key)
        if row is not None:
            from .external_lease_recovery import authorize_checkout
            authorize_checkout(root, repository, row["digest"], checkout)


def project(root, repository):
    """Local admission projection, never a distributed authorization."""
    repository = _repo(repository)
    key = "repo:" + repository
    from .distributed_leases import present as distributed_present
    if distributed_present(root, repository):
        return {"resource":key,"repository":repository,"state":"distributed_reserved","scope":"watchtower"}
    view = store(root).status(key)
    if view["state"] == "expired":
        view["state"] = "reconcile_required"
    if view["state"] == "free":
        try:
            _available(root, repository)
        except ValueError as exc:
            if str(exc) not in ("workspace_legacy_execution_active", "workspace_dispatch_reserved",
                                "workspace_suspended"):
                raise
            view["state"] = "dispatch_reserved"
    from .coordination import coordination_status
    return {**view, "repository": repository, "scope": "local",
            "coordination": coordination_status()["mode"]}


def inventory(root):
    folder = Path(root)/"repository-leases"
    if not folder.exists() and not folder.is_symlink():
        return []
    _private_directory(folder)
    result = []
    for path in sorted(folder.glob("*.json")):
        try:
            row = background._read(path)
        except FileNotFoundError:
            continue
        resource = row.get("resource")
        if type(resource) is not str or not resource.startswith("repo:") or path != path_for(root, resource[5:]):
            raise ValueError("repository_lease_record_invalid")
        try:
            result.append(project(root, resource[5:]))
        except (OSError, ValueError, TypeError, KeyError):
            # A malformed or unavailable record must not appear free.
            result.append({"repository": resource[5:], "state": "reconcile_required", "scope": "local"})
    return result
