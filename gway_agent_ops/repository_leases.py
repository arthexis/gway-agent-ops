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
    return path.exists() or path.is_symlink()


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
    if action != "list":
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
        if action == "status":
            return project(root, repository)
        resource = "repo:" + repository
        shared = store(root)
        if action == "acquire":
            require_local_activation(root)
            return shared.acquire(resource, owner=owner, ttl=ttl,
                                  guard=lambda: _available(root, repository))
        if action == "renew":
            require_local_activation(root)
            return shared.renew(resource, token=token, ttl=ttl)
        if action == "release":
            return shared.release(resource, token=token)
        if action == "reconcile":
            # Expiry alone cannot authorize moving or reusing a dirty
            # checkout. Keep the record until owner release or future
            # identity-bound parking/recovery can attest preservation.
            result = shared.status(resource)
            if result["state"] == "expired":
                result["state"] = "reconcile_required"
            return result
        raise ValueError("repository_lease_action_invalid")


def authorize_writer(root, repository, token):
    if present(root, repository) or token is not None:
        require_local_activation(root)
        store(root).authorize_locked("repo:" + repository, token=token)


def project(root, repository):
    """Local admission projection, never a distributed authorization."""
    repository = _repo(repository)
    key = "repo:" + repository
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
