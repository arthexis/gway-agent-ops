"""Local release transaction evidence, scoped to the existing installation lock."""
import json
import os
from pathlib import Path
import secrets

from .release_policy import private_file

PENDING = ".release-effect-pending-"
RETURNED = ".release-effect-returned"


def _sync(root):
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _held(root, fd):
    info = private_file(root / ".deploy.lock")
    key = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
    expected = ["FLOCK", "ADVISORY", "WRITE", str(os.getpid()), key, "0", "EOF"]
    if not (os.path.samestat(os.fstat(fd), info) and any(
            line.startswith("lock:") and line.split()[2:] == expected
            for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines())):
        raise ValueError("release effect lock lost")
    return [info.st_dev, info.st_ino]


def _record(root, operation, targets, intent=None):
    """Record local facts only. A sealed independent checkpoint is still required."""
    import hashlib
    import stat

    path = root / ".release-events-v1"
    flags = os.O_APPEND | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    if intent is None:
        flags |= os.O_CREAT
    with os.fdopen(os.open(path, flags, 0o600), "r+b", buffering=0) as stream:
        info = os.fstat(stream.fileno())
        if not (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_nlink == 1
            and os.path.samestat(info, path.lstat())
            and info.st_size <= 4194304
        ):
            raise ValueError("unsafe release sequence")
        raw = stream.read(4194305)
        if len(raw) != info.st_size or (raw and not raw.endswith(b"\n")):
            raise ValueError("torn release sequence")
        seq = raw.count(b"\n") + 1
        tail = json.loads(raw[:-1].rsplit(b"\n", 1)[-1]) if raw else {}
        generation = tail["generation"] if raw else os.urandom(32).hex()
        previous = hashlib.sha256(raw).hexdigest()
        if tail.get("seq", 0) != seq - 1 or (intent and intent != previous):
            raise ValueError("release sequence changed")
        lock = (root / ".deploy.lock").lstat()
        event = dict(
            generation=generation,
            seq=seq,
            previous=previous,
            kind="returned" if intent else "intent",
            resource=root.name,
            operation=operation,
            targets=targets,
            uid=os.geteuid(),
            node=os.uname().nodename,
            lock=[lock.st_dev, lock.st_ino],
            boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        )
        data = json.dumps(event, sort_keys=True, separators=(",", ":")).encode() + b"\n"
        # Reserve space for the matching return before any mutation.
        space = len(data) if intent else 2 * len(data) + 16
        if seq > (8192 if intent else 8191) or len(raw) + space > 4194304:
            raise ValueError("release checkpoint required")
        if stream.write(data) != len(data):
            raise OSError("incomplete release event")
        os.fsync(stream.fileno())
        if not os.path.samestat(info, path.lstat()):
            raise ValueError("release sequence replaced")
        _sync(root)
        return hashlib.sha256(raw + data).hexdigest()


def begin(root, operation, targets):
    """Persist intent first. Failure or abandonment preserves this exact intent."""
    from .release_state import _owner_lock

    owner, fd = _owner_lock.get()
    if owner != root or operation not in ("install", "prune", "publish", "reconcile"):
        raise ValueError("release effect owner mismatch")
    nonce = secrets.token_hex(16)
    identity = _held(root, fd)
    row = dict(schema=1, operation=operation, targets=targets, nonce=nonce,
               lock=identity, boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip())
    raw = json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
    if len(raw) > 65536:
        raise ValueError("release effect too large")
    path = root / (PENDING + nonce)
    out = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(out, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
        original = os.fstat(stream.fileno())
    _sync(root)

    bound = json.loads(raw)["targets"]
    intent = _record(root, operation, bound)

    def returned():
        # Never clear a different invocation's intent or claim effects beyond
        # this synchronous writer. Independent readback is still required.
        if (_owner_lock.get() != (root, fd) or _held(root, fd) != identity
                or not os.path.samestat(original, private_file(path))
                or path.read_bytes() != raw):
            raise ValueError("release effect identity changed")
        dest = root / RETURNED
        try:
            private_file(dest)
        except FileNotFoundError:
            pass
        _record(root, operation, bound, intent)
        os.replace(path, dest)
        _sync(root)

    return returned

