"""Single owner lock and bounded verification history shared by release operations."""
from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import json
import os
from pathlib import Path
import uuid

from .release_policy import SHA, owner_directory, private_file, require_private_file


HISTORY = "verified-releases.json"
LOCK = ".deploy.lock"
_owner_lock = ContextVar("release owner", default=(None, None))


@contextmanager
def locked(home):
    home = Path(home)
    owner_directory(home)
    root = home / ".local/share/gway-agent-ops"
    for parent in (home / ".local", home / ".local/share", root):
        parent.mkdir(mode=0o700, exist_ok=True)
        owner_directory(parent)
    fd = os.open(root / LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        require_private_file(os.fstat(fd))
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        token = _owner_lock.set((root, fd))
        try:
            yield root
        finally:
            _owner_lock.reset(token)
    finally:
        os.close(fd)


def read_history(root):
    path = root / HISTORY
    if not path.exists() and not path.is_symlink():
        return []
    return history_snapshot(root)[0]


def history_snapshot(root):
    """Return validated records and the exact journal bytes they came from."""
    path = root / HISTORY
    private_file(path)
    if path.stat().st_size > 65536:
        raise ValueError("verification history too large")
    raw = path.read_bytes()
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or data.get("schema") != 1 or not isinstance(data.get("verified"), list):
        raise ValueError("invalid verification history")
    records = data["verified"]
    if len(records) > 32:
        raise ValueError("verification history too large")
    for item in records:
        if (not isinstance(item, dict) or not isinstance(item.get("sha"), str)
                or not SHA.fullmatch(item["sha"])
                or not isinstance(item.get("identity"), list) or len(item["identity"]) != 2
                or any(type(value) is not int for value in item["identity"])):
            raise ValueError("invalid verification entry")
    return records, raw


def write_history(root, records):
    dest = root / HISTORY
    temp = root / (".verified-" + uuid.uuid4().hex)
    try:
        fd = os.open(temp, os.O_EXCL | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump({"schema": 1, "verified": records[-32:]}, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, dest)
    finally:
        temp.unlink(missing_ok=True)
