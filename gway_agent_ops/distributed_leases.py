"""Checkout-local writer admission with settlement for existing Watchtower claims.

The caller supplies a stable secret before any request. No secret is stored
or echoed. One per-repo journal fences admission until checkout parking completes.
All transitions run under the submission gate and canonical repository flock.
CLI routing requires explicit migration activation; no default enablement.
"""
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import re

from . import background, coordination, external_lease_recovery as recovery
from . import workspace_parking as parking
from .dispatch import _private_directory
from .workspace_access import _repo, _available
from gway_reserve.core import OWNER, TOKEN, _atomic, _private


def path_for(root, repository):
    from .capacity import repo_lock
    return Path(root) / "distributed-leases" / (repo_lock(root, repository).stem + ".json")


def present(root, repository, *, create=True):
    path = path_for(root, repository)
    if path.parent.exists() or path.parent.is_symlink():
        _private_directory(path.parent, create=create)
    return path.exists() or path.is_symlink()


def _digest(token):
    if type(token) is not str or not TOKEN.fullmatch(token):
        raise ValueError("distributed_lease_token_invalid")
    return hashlib.sha256(token.encode()).hexdigest()


def _load(root, repository, *, readonly=False):
    path = path_for(root, repository)
    if not present(root, repository, create=not readonly):
        return None
    row = background._read(path)
    if (type(row) is not dict or row.get("schema") != 1 or row.get("repository") != repository
            or not coordination.matches(coordination.HEX,row.get("digest"))
            or not coordination.matches(coordination.TOKEN,row.get("epoch"))
            or row.get("phase") not in ("requested","cancelled","issuing","active","retiring")
            or type(row.get("snapshot")) is not dict
            or type(row.get("owner")) is not str or not OWNER.fullmatch(row["owner"])
            or type(row.get("ttl")) is not int or not 1 <= row["ttl"] <= 86400
            or type(row.get("request_clock")) is not dict):
        raise ValueError("distributed_lease_journal_invalid")
    return row


def _save(root, repository, row):
    path = path_for(root, repository)
    _private_directory(path.parent)
    background._atomic(path, row)


def _drop(path):
    path.unlink()
    background._sync_dir(path.parent)


def _box(root, row=None, *, create=False):
    box = coordination.configured(root)
    if box is None or (row is not None and (
            row["epoch"] != box.config["epoch"] or row.get("local_node", box.node) != box.node
            or ("local_node" in row and "claim" in row))):
        raise ValueError("distributed_lease_epoch_unavailable")
    if create:
        marker = Path(root) / "repository-leases-enabled.json"
        if (background._read(marker) != {"schema":1,"mode":"watchtower","admission_migrated":True}
                or box.config.get("external_repository_leases") is not True):
            raise ValueError("distributed_lease_not_enabled")
    return box


@contextmanager
def _locked(root, repository):
    from .repository_leases import store
    root = Path(root)
    _private_directory(root)
    requests = root / "requests"
    _private_directory(requests)
    with background._lock(requests / "submission.lock", nonblocking=True):
        shared = store(root)
        with shared.locked("repo:" + repository):
            yield shared


def _new_binding(box):
    return {"local_node": box.node}


def _verify(box, repository, row):
    # _box has checked the destination and epoch under the repository lock.
    if "local_node" not in row:
        box.external_verify(repository, row["digest"], row["claim"])


def _view(repository, state, row=None, **extra):
    return {"resource":"repo:"+repository,"state":state,"scope":"checkout" if row and "local_node" in row else "watchtower",**extra}


def _identity(row, token):
    if not hmac.compare_digest(row["digest"], _digest(token)):
        raise ValueError("distributed_lease_identity_mismatch")


def _bound(root, repository, row):
    bound = recovery.binding(root, repository, row["digest"])
    expected = {"schema":1,"repository":repository,**row["snapshot"]}
    if bound != expected:
        raise ValueError("distributed_lease_binding_unconfirmed")
    return bound


def _local(shared, repository, row):
    lease = shared._read("repo:"+repository)
    if lease is not None and (lease["digest"] != row["digest"] or lease["owner"] != row["owner"]):
        raise ValueError("distributed_lease_local_conflict")
    return lease


def request(root, repository, *, owner, ttl, token):
    """Retry using the same caller-owned token; pending never authorizes run."""
    repository = _repo(repository)
    digest = _digest(token)
    if type(owner) is not str or not OWNER.fullmatch(owner):
        raise ValueError("distributed_lease_owner_invalid")
    with _locked(root, repository) as shared:
        clock = shared._ttl(ttl)
        row = _load(root, repository)
        box = _box(root, row, create=True)
        if row is None:
            _available(root, repository)
            if shared._read("repo:"+repository) is not None:
                raise ValueError("distributed_lease_local_conflict")
            if (box.external_submission(repository,digest,create=False)[0] != "absent"
                    or recovery.binding(root,repository,digest) is not None):
                raise ValueError("distributed_lease_identity_retired")
            snapshot = recovery.candidate(repository)
            if snapshot is None:
                raise ValueError("distributed_lease_workspace_unbound")
            row = {**_new_binding(box),"schema":1,"repository":repository,"digest":digest,
                   "epoch":box.config["epoch"],"owner":owner,"ttl":ttl,
                   "request_clock":clock,"snapshot":snapshot,"phase":"requested"}
            _save(root, repository, row)
        _identity(row, token)
        if (owner,ttl) != (row["owner"],row["ttl"]):
            raise ValueError("distributed_lease_request_changed")
        if row["phase"] in ("cancelled","retiring"):
            raise ValueError("distributed_lease_retiring")
        if row["phase"] == "active":
            _verify(box, repository, row)
            lease = _local(shared,repository,row)
            _bound(root,repository,row)
            if lease is None:
                raise ValueError("distributed_lease_local_missing")
            return _view(repository,shared._state(lease),row)
        if row["phase"] == "requested" and shared._state(row["request_clock"]) != "reserved":
            raise ValueError("distributed_lease_request_expired")
        if "local_node" not in row:
            state, claim = box.external_submission(repository,digest)
            if state != "reserved":
                if row["phase"] != "requested":
                    raise ValueError("distributed_lease_grant_unconfirmed")
                return _view(repository,state)
            if row["phase"] == "requested":
                row = {**row, "claim": claim}
        _available(root,repository)
        if row["phase"] == "requested":
            if recovery.candidate(repository) != row["snapshot"]:
                raise ValueError("distributed_lease_checkout_changed")
            row = {**row,"phase":"issuing","lease":{
                "schema":1,"resource":"repo:"+repository,"owner":owner,"digest":digest,**clock}}
            _save(root,repository,row)
        _verify(box, repository, row)
        if shared._state(row["lease"]) != "reserved":
            raise ValueError("distributed_lease_issue_expired")
        if recovery.candidate(repository) != row["snapshot"]:
            raise ValueError("distributed_lease_checkout_changed")
        if recovery.binding(root,repository,digest) is None:
            recovery.bind(root,repository,digest,row["snapshot"])
        _bound(root,repository,row)
        local = _local(shared,repository,row)
        if local is None:
            from .repository_leases import path_for as lease_path
            path = lease_path(root,repository)
            _private(path.parent)
            _atomic(path,row["lease"])
        elif local != row["lease"]:
            raise ValueError("distributed_lease_local_conflict")
        _save(root,repository,{**row,"phase":"active"})
        return _view(repository,"reserved",row)


def authorize_locked(root, repository, token, checkout, shared):
    """Writer already holds both locks; verify the original admission route."""
    row = _load(root,repository)
    if row is None or row["phase"] != "active":
        raise ValueError("distributed_lease_not_active")
    _identity(row,token)
    box = _box(root,row,create=True)
    _verify(box, repository, row)
    _bound(root,repository,row)
    shared.authorize_locked("repo:"+repository,token=token)
    recovery.authorize_checkout(root,repository,row["digest"],checkout)


def renew(root, repository, *, token, ttl):
    repository = _repo(repository)
    with _locked(root,repository) as shared:
        row = _load(root,repository)
        if row is None or row["phase"] != "active":
            raise ValueError("distributed_lease_not_active")
        _identity(row,token)
        _verify(_box(root,row,create=True), repository, row)
        _available(root,repository)
        _bound(root,repository,row)
        if recovery.candidate(repository) != row["snapshot"]:
            raise ValueError("distributed_lease_checkout_changed")
        lease = _local(shared,repository,row)
        if shared._state(lease) != "reserved":
            raise ValueError("distributed_lease_not_live")
        from .repository_leases import path_for as lease_path
        _atomic(lease_path(root,repository),{**lease,**shared._ttl(ttl)})
        return _view(repository,"reserved",row)


def retire(root, repository, *, token=None):
    """Cancel pending work or park granted work; legacy grants also require central ack.

    Automatic retirement requires same-boot expiry. Explicit owner cancellation
    also parks a granted checkout, even if the lease is not expired.
    """
    repository = _repo(repository)
    with _locked(root,repository) as shared:
        row = _load(root,repository)
        if row is None:
            return _view(repository,"absent")
        if token is not None:
            _identity(row,token)
        box = _box(root,row)
        digest = row["digest"]
        if "local_node" not in row:
            state,claim = box.external_submission(repository,digest,create=False)
        local = _local(shared,repository,row)
        if row["phase"] not in ("cancelled","retiring"):
            clock = local or row.get("lease") or row["request_clock"]
            if token is None and shared._state(clock) != "expired":
                return _view(repository,"reconcile_required" if shared._state(clock)=="reconcile_required" else "reserved",row)
            _available(root,repository)
            if row["phase"] == "requested":
                if local is not None:
                    raise ValueError("distributed_lease_local_conflict")
                row = {**row,"phase":"cancelled"}
                _save(root,repository,row)
            else:
                _verify(box, repository, row)
                if local is not None:
                    _bound(root,repository,row)
                # Issuing may have crashed before local publication; preserve
                # the exact snapshot anyway and never assume no writes.
                ident = recovery._id(repository,digest)
                parking.park_bound(repository,row["snapshot"],archive_id=ident,
                    metadata={"repository":repository,"kind":"external_lease","archive_id":ident},root=root)
                row = {**row,"phase":"retiring"}
                _save(root,repository,row)
        if row["phase"] == "cancelled":
            if local is not None:
                raise ValueError("distributed_lease_local_conflict")
            if "local_node" in row or state == "absent":
                # Durable cancellation before mailbox creation is safe.
                _drop(path_for(root,repository))
                return _view(repository,"released",row)
            if state in ("pending","contended"):
                return _view(repository,"cancelling")
        else:
            if local is not None:
                from .repository_leases import path_for as lease_path
                _drop(lease_path(root,repository))
            if "local_node" in row:
                _drop(path_for(root,repository))
                return _view(repository,"released",row)
            if state == "absent" or state == "replayed":
                raise ValueError("distributed_lease_grant_unconfirmed")
        if state == "reserved":
            if row["phase"] == "retiring" and row["claim"] != claim:
                raise ValueError("distributed_lease_grant_unconfirmed")
            box.external_terminal(repository,digest,claim)
            return _view(repository,"release_pending")
        if state == "terminal":
            return _view(repository,"release_pending")
        if state == "released" or (state == "replayed" and row["phase"] == "cancelled"):
            _drop(path_for(root,repository))
            return _view(repository,"released",row)
        raise ValueError("distributed_lease_grant_unconfirmed")


def _project_state(repository, row, shared, local, state):
    phase = row["phase"]
    if phase == "active":
        if state != "reserved" or local is None:
            result = "reconcile_required"
        else:
            result = shared._state(local)
            if result == "expired":
                result = "reconcile_required"
    elif phase in ("cancelled", "retiring"):
        result = "release_pending"
    elif shared._state(row.get("lease") or row["request_clock"]) != "reserved":
        result = "reconcile_required"
    elif phase == "issuing" or state == "reserved":
        result = "grant_pending_publication"
    else:
        result = state if state in ("pending", "contended") else "pending"
    return {**_view(repository, result,row), "repository": repository, "owner": row["owner"]}


def project(root, repository):
    """Sanitized projection; a held flock wins over the journal."""
    from .repository_leases import store
    from gway_reserve import Busy
    repository = _repo(repository)
    shared = store(root)
    try:
        with shared.locked("repo:" + repository):
            row = _load(root, repository)
            if row is None:
                return _view(repository, "absent")
            box = _box(root, row)
            local = _local(shared, repository, row)
            if "local_node" in row:
                state = shared._state(local) if local else "absent"
            else:
                state, _ = box.external_submission(repository, row["digest"], create=False)
            return _project_state(repository, row, shared, local, state)
    except Busy:
        return {**_view(repository, "locked"), "repository": repository}


def _readonly_local(shared, repository, row):
    # Match the vendored lease format without Store._read's mkdir helper.
    from gway_reserve.core import _file, ReservationError
    resource = "repo:" + repository
    path = shared._path(resource)
    try:
        _private_directory(path.parent, create=False)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "r") as stream:
        _file(os.fstat(stream.fileno()))
        data = json.loads(stream.read(16385))
    if (type(data) is not dict or data.get("schema") != 1 or data.get("resource") != resource
            or not isinstance(data.get("owner"), str) or not OWNER.fullmatch(data["owner"])
            or not isinstance(data.get("digest"), str) or not TOKEN.fullmatch(data["digest"])
            or type(data.get("expires")) is not int or type(data.get("boot")) is not str
            or type(data.get("deadline_ns")) is not int):
        raise ReservationError("invalid_record")
    if data["owner"] != row["owner"] or data["digest"] != row["digest"]:
        raise ValueError("distributed_lease_local_conflict")
    return data


def project_session(root, repository, *, epoch, digest):
    """Use the same projection, but no writes and no successor's lease state."""
    from .repository_leases import store
    repository = _repo(repository)
    shared = store(root)
    try:
        with background._read_lock(shared.lock_path("repo:" + repository)):
            row = _load(root, repository, readonly=True)
            if row is None or row["epoch"] != epoch or not hmac.compare_digest(row["digest"], digest):
                raise ValueError("workspace_session_identity_conflict")
            box = _box(root, row)
            local = _readonly_local(shared, repository, row)
            if "local_node" in row:
                state = shared._state(local) if local else "absent"
            else:
                state = box.read_external_state(repository, digest)
            return _project_state(repository, row, shared, local, state)
    except BlockingIOError:
        return {**_view(repository, "locked"), "repository": repository}


def entries(root):
    folder = Path(root)/"distributed-leases"
    if not folder.exists() and not folder.is_symlink():
        return []
    _private_directory(folder)
    paths=[]
    for path in folder.iterdir():
        if path.suffix == ".json":
            paths.append(path)
            if len(paths)>4096:
                raise ValueError("distributed_lease_inventory_limit")
    return sorted(paths,key=lambda p:p.name)


def _repository(root,path):
    row=background._read(path)
    repository=_repo(row["repository"])
    if path != path_for(root,repository):
        raise ValueError("distributed_lease_journal_invalid")
    return repository


def inventory(root):
    result=[]
    for path in entries(root):
        try:
            repository=_repository(root,path)
            result.append(project(root,repository))
        except FileNotFoundError:
            continue
        except (OSError,ValueError,KeyError,TypeError):
            result.append({"scope":"watchtower","state":"reconcile_required"})
    return result


def sweep(root, *, limit=4):
    """Bounded recovery; no caller token or implicit publication of grants."""
    import sqlite3
    root=Path(root)
    out={"recovered":[],"unresolved":[]}
    if not entries(root):
        return out
    cursor_path=root/"distributed-lease-sweep.json"
    with background._lock(root/"distributed-lease-sweep.lock",nonblocking=True):
        paths=entries(root)
        try:
            cursor=background._read(cursor_path)
        except FileNotFoundError:
            cursor={"schema":1,"last":""}
        if type(cursor) is not dict or cursor.get("schema")!=1 or type(cursor.get("last")) is not str:
            raise ValueError("distributed_lease_cursor_invalid")
        start=next((i for i,p in enumerate(paths) if p.name>cursor["last"]),0)
        for path in (paths[start:]+paths[:start])[:max(0,min(limit,4))]:
            repo=None
            try:
                repo=_repository(root,path)
                view=retire(root,repo)
                if view["state"]=="released":
                    out["recovered"].append(repo)
                elif view["state"] in ("release_pending","cancelling","reconcile_required"):
                    out["unresolved"].append(repo)
            except FileNotFoundError:
                pass
            except (OSError,ValueError,RuntimeError,KeyError,TypeError,sqlite3.Error):
                out["unresolved"].append(repo or "journal_unavailable")
            finally:
                background._atomic(cursor_path,{"schema":1,"last":path.name})
    return out
