"""Owner-local cooperative reservations; Linux flock and durable lease records.

All callers must use the same store. Time expiry is not process fencing.
A live kernel lock always wins. No distributed ownership is implied.
"""
from contextlib import contextmanager
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import time

RESOURCE = re.compile(r"[a-z][a-z0-9_-]{0,31}:[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,191}\Z")
REPO = re.compile(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+\Z")
OWNER = re.compile(r"[a-zA-Z0-9_.:@/-]{1,96}\Z")
TOKEN = re.compile(r"[0-9a-f]{64}\Z")
MAX_TTL = 86400
DEFAULT_ROOT = Path.home() / ".local/state/gway-reserve"
LEGACY_ROOT = Path.home() / ".local/share/gway-agent-ops/dispatch"


class ReservationError(ValueError):
    pass


class Busy(ReservationError):
    pass


def resource_key(resource):
    if type(resource) is not str or not RESOURCE.fullmatch(resource):
        raise ReservationError("invalid_resource")
    if resource.startswith("repo:"):
        repository = resource[5:]
        if not REPO.fullmatch(repository) or any(p in (".", "..") for p in repository.split("/")):
            raise ReservationError("invalid_repository")
        return "repo:" + repository.casefold()
    return resource


def repo_lock(root, repository):
    key = resource_key("repo:" + repository)[5:]
    return Path(root) / ("execution-repo-" + hashlib.sha256(key.encode()).hexdigest()[:24] + ".lock")


def _private(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ReservationError("unsafe_directory")


def _file(st):
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_nlink != 1:
        raise ReservationError("unsafe_file")


def _sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic(path, data):
    temp = path.parent / ("." + secrets.token_hex(16))
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, sort_keys=True, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        _sync(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def _boot():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


class Store:
    def __init__(self, root=None, *, legacy_root=None, repository_adapter=False):
        self.root = Path(root or DEFAULT_ROOT)
        self.legacy_root = Path(legacy_root or LEGACY_ROOT)
        self.repository_adapter = repository_adapter

    def lock_path(self, resource):
        key = resource_key(resource)
        if key.startswith("repo:"):
            return repo_lock(self.legacy_root, key[5:])
        return self.root / (hashlib.sha256(key.encode()).hexdigest() + ".lock")

    def _path(self, key):
        if key.startswith("repo:"):
            return self.legacy_root / "repository-leases" / (repo_lock(self.legacy_root, key[5:]).stem + ".json")
        return self.root / (hashlib.sha256(key.encode()).hexdigest() + ".json")

    def _adapter(self, key):
        if key.startswith("repo:") and not self.repository_adapter:
            raise ReservationError("repository_leases_require_migration")

    @contextmanager
    def locked(self, resource):
        key = resource_key(resource)
        path = self.lock_path(key)
        _private(self.root)
        _private(path.parent)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            _file(os.fstat(fd))
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Busy("resource_locked") from None
            yield key, fd
        finally:
            os.close(fd)

    def _read(self, key):
        path = self._path(key)
        if path.parent.exists() or path.parent.is_symlink():
            _private(path.parent)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "r") as stream:
            _file(os.fstat(stream.fileno()))
            row = json.loads(stream.read(16385))
        if (type(row) is not dict or row.get("schema") != 1 or row.get("resource") != key
                or not isinstance(row.get("owner"), str) or not OWNER.fullmatch(row["owner"])
                or not isinstance(row.get("digest"), str) or not TOKEN.fullmatch(row["digest"])
                or type(row.get("expires")) is not int or type(row.get("boot")) is not str
                or type(row.get("deadline_ns")) is not int):
            raise ReservationError("invalid_record")
        return row

    def _state(self, row):
        if row is None:
            return "free"
        # Reboot or wall clock rollback is not authority to expire a lease.
        if row["boot"] != _boot():
            return "reconcile_required"
        return "expired" if time.monotonic_ns() >= row["deadline_ns"] else "reserved"

    def _public(self, key, row):
        return {"resource": key, "state": self._state(row), **(
            {"owner": row["owner"], "expires_at": row["expires"]} if row else {})}

    def _ttl(self, ttl):
        if type(ttl) is not int or not 1 <= ttl <= MAX_TTL:
            raise ReservationError("invalid_ttl")
        return {"expires": int(time.time()) + ttl,
                "deadline_ns": time.monotonic_ns() + ttl * 10**9, "boot": _boot()}

    def _token(self, row, token):
        if (row is None or type(token) is not str or not TOKEN.fullmatch(token)
                or not hmac.compare_digest(row["digest"], hashlib.sha256(token.encode()).hexdigest())):
            raise ReservationError("reservation_identity_mismatch")

    def acquire(self, resource, *, owner, ttl=1800, guard=None):
        if type(owner) is not str or not OWNER.fullmatch(owner):
            raise ReservationError("invalid_owner")
        with self.locked(resource) as (key, _):
            self._adapter(key)
            _private(self._path(key).parent)
            if guard is not None:
                guard()
            row = self._read(key)
            if self._state(row) != "free":
                raise Busy("resource_reserved_or_reconcile_required")
            token = secrets.token_hex(32)
            row = {"schema": 1, "resource": key, "owner": owner,
                   "digest": hashlib.sha256(token.encode()).hexdigest(), **self._ttl(ttl)}
            _atomic(self._path(key), row)
            return {**self._public(key, row), "reservation": token}

    def renew(self, resource, *, token, ttl=1800):
        with self.locked(resource) as (key, _):
            self._adapter(key)
            row = self._read(key)
            self._token(row, token)
            if self._state(row) != "reserved":
                raise ReservationError("reservation_not_live")
            row.update(self._ttl(ttl))
            _atomic(self._path(key), row)
            return self._public(key, row)

    def release(self, resource, *, token):
        with self.locked(resource) as (key, _):
            self._adapter(key)
            row = self._read(key)
            self._token(row, token)
            self._path(key).unlink()
            _sync(self._path(key).parent)
            return self._public(key, None)

    def reconcile(self, resource):
        """Explicitly retire expired same-boot lease only when kernel lock free."""
        with self.locked(resource) as (key, _):
            self._adapter(key)
            if key.startswith("repo:"):
                raise ReservationError("repository_reconcile_requires_preservation")
            row = self._read(key)
            if self._state(row) != "expired":
                return self._public(key, row)
            self._path(key).unlink()
            _sync(self.root)
            return {**self._public(key, None), "reconciled": True}

    def status(self, resource):
        key = resource_key(resource)
        try:
            with self.locked(key):
                return self._public(key, self._read(key))
        except Busy:
            return {"resource": key, "state": "locked"}

    def list(self):
        _private(self.root)
        rows = []
        for path in sorted(self.root.glob("*.json")):
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "r") as stream:
                    _file(os.fstat(stream.fileno()))
                    key = resource_key(json.loads(stream.read(16385))["resource"])
                if path != self._path(key):
                    raise ReservationError("invalid_record")
                rows.append(self.status(key))
            except FileNotFoundError:
                continue
        return rows

    @contextmanager
    def hold(self, resource, *, token=None):
        with self.locked(resource) as (key, fd):
            if key.startswith("repo:"):
                raise ReservationError("repository_run_requires_adapter")
            self.authorize_locked(key, token=token)
            yield fd

    def authorize_locked(self, resource, *, token=None):
        """Trusted adapter only: caller already owns the canonical flock."""
        key = resource_key(resource)
        self._adapter(key)
        row = self._read(key)
        if row is not None:
            self._token(row, token)
            if self._state(row) != "reserved":
                raise ReservationError("reservation_not_live")
        elif token is not None:
            raise ReservationError("reservation_identity_mismatch")
