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


def _archived(root, raw):
    """Require an independently sealed byte-for-byte checkpoint before rotation."""
    import hashlib
    import stat

    tip = hashlib.sha256(raw).hexdigest()
    archive = Path("/var/lib/gway-box/release-checkpoints") / root.name / tip
    for parent in archive.parents:
        info = parent.lstat()
        if info.st_uid or not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o022:
            raise ValueError("unsafe checkpoint authority")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(archive, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not (
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == 0
            and stat.S_IMODE(info.st_mode) == 0o440
            and info.st_gid == os.getegid()
            and stream.read(4194305) == raw
            and os.path.samestat(archive.lstat(), info)
        ):
            raise ValueError("unverified checkpoint")
    chain = hashlib.sha256()
    start = None
    generation = None
    for seq, line in enumerate(raw.splitlines(keepends=True), 1):
        row = json.loads(line)
        if generation is None:
            generation = row["generation"]
        if not (
            row.pop("seq") == seq
            and row.pop("previous") == chain.hexdigest()
            and row["generation"] == generation
            and row["uid"] == os.geteuid()
            and row["resource"] == root.name
            and row["node"] == os.uname().nodename
            and row.pop("kind") == ("intent" if seq % 2 else "returned")
        ):
            raise ValueError("checkpoint discontinuity")
        if seq % 2:
            start = row
        elif start != row:
            raise ValueError("unmatched checkpoint entry")
        else:
            start = None
        chain.update(line)
    if start is not None or not raw:
        raise ValueError("incomplete checkpoint")
    return tip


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
            if intent:
                raise ValueError("release checkpoint required")
            # No inference about cleanup. Only rotate after a separate root
            # authority preserved and validated every byte under exclusion.
            event["generation"] = _archived(root, raw)
            event["seq"] = 1
            event["previous"] = hashlib.sha256(b"").hexdigest()
            data = json.dumps(event, sort_keys=True, separators=(",", ":")).encode()
            tmp = root / (".release-next-" + os.urandom(16).hex())
            flags = os.O_CREAT | os.O_WRONLY | os.O_EXCL | os.O_NOFOLLOW
            with os.fdopen(os.open(tmp, flags, 0o600), "wb") as out:
                out.write(data + b"\n")
                out.flush()
                os.fsync(out.fileno())
            if not os.path.samestat(info, path.lstat()):
                raise ValueError("release sequence replaced")
            os.replace(tmp, path)
            _sync(root)
            return hashlib.sha256(data + b"\n").hexdigest()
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

