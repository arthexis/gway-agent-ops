"""Private, bounded cross-process quota projection; never an admission authority."""
import hashlib
import json
import os
import stat
import tempfile
from datetime import datetime
from pathlib import Path

MAX_BYTES = 65536
MAX_FILES = 20
VERSION = 2


def _stamp(path):
    s = path.stat()
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_uid]


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _decode_windows(value):
    if type(value) is not dict or set(value) - {"five_hour", "weekly"}:
        raise ValueError("invalid quota windows")
    result = {}
    for name, row in value.items():
        if type(row) is not list or len(row) != 3:
            raise ValueError("invalid quota observation")
        observed, remaining, reset = row
        if type(observed) is not str or type(remaining) not in (int, float) or not 0 <= remaining <= 100:
            raise ValueError("invalid quota observation")
        observed = datetime.fromisoformat(observed)
        if observed.tzinfo is None:
            raise ValueError("naive observation")
        if reset is not None:
            if type(reset) is not str or datetime.fromisoformat(reset).tzinfo is None:
                raise ValueError("invalid reset")
        result[name] = (observed, remaining, reset)
    return result


class QuotaIndex:
    """Store only validated window projections, scoped to the source directory."""
    def __init__(self, root, directory, account=None):
        self.account = account
        self.root = root
        self.directory = directory
        self.previous = {}
        self.current = {}

    def __enter__(self):
        resolved = self.root.resolve(strict=True)
        s = resolved.stat()
        binding = [str(resolved), s.st_dev, s.st_ino, os.getuid(), self.account, "codex"]
        self.binding = hashlib.sha256(_encode(binding)).hexdigest()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = self.directory.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise ValueError("unsafe quota index directory")
        self.path = self.directory / "quota-v1.json"
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                st = os.fstat(stream.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                    raise ValueError("unsafe quota index file")
                raw = stream.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError("oversized quota index")
            envelope = json.loads(raw)
            data = envelope["data"]
            if envelope["sha256"] != hashlib.sha256(_encode(data)).hexdigest():
                raise ValueError("quota index digest mismatch")
            if data["version"] != VERSION or data["binding"] != self.binding:
                return self
            entries = data["entries"]
            if type(entries) is not dict or len(entries) > MAX_FILES:
                raise ValueError("invalid quota index entries")
            for key, row in entries.items():
                if (type(key) is not str or len(key) != 64 or
                        type(row) is not dict or set(row) != {"stamp", "windows"} or
                        type(row["stamp"]) is not list or len(row["stamp"]) != 6 or
                        any(type(x) is not int for x in row["stamp"])):
                    raise ValueError("invalid quota index entry")
                _decode_windows(row["windows"])
            self.previous = entries
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            self.previous = {}
        return self

    def observe(self, path, scan):
        key = hashlib.sha256(os.fsencode(path.relative_to(self.root))).hexdigest()
        before = _stamp(path)
        old = self.previous.get(key)
        if old is not None and old["stamp"] == before and _stamp(path) == before:
            self.current[key] = old
            return _decode_windows(old["windows"])
        observations, complete = scan(path)
        if complete and _stamp(path) == before:
            self.current[key] = {"stamp": before, "windows": {
                name: [row[0].isoformat(), row[1], row[2]] for name, row in observations.items()}}
        return observations

    def __exit__(self, exc_type, *_):
        if exc_type is not None or self.current == self.previous:
            return
        if len(self.current) > MAX_FILES:
            return
        data = {"version": VERSION, "binding": self.binding, "entries": self.current}
        raw = _encode({"data": data, "sha256": hashlib.sha256(_encode(data)).hexdigest()})
        if len(raw) > MAX_BYTES:
            return
        temp = None
        try:
            fd, temp = tempfile.mkstemp(prefix=".quota-", dir=self.directory)
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
            os.replace(temp, self.path)
        except OSError:
            pass
        finally:
            if temp is not None:
                try:
                    Path(temp).unlink(missing_ok=True)
                except OSError:
                    pass
