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
        os.replace(path, dest)
        _sync(root)

    return returned

