"""Private volatile informational projection of a verified live quota read."""
from contextlib import contextmanager
import fcntl
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
import tempfile
from .pickup_policy import applicable_windows, budget_decision
from .quota_pacing import MAX_AGE_SECONDS

NAME = "gway-agentops-quota-display.json"
MAX_BYTES = 8192


def _directory():
    path = Path("/run/user") / str(os.getuid())
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("private runtime unavailable")
    mount = None
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        before, after = line.split(" - ", 1)
        target = before.split()[4]
        if str(path) == target or str(path).startswith(target.rstrip("/") + "/"):
            if mount is None or len(target) >= len(mount[0]):
                mount = target, after.split()[0]
    if mount is None or mount[1] != "tmpfs":
        raise ValueError("volatile runtime unavailable")
    return path


def _valid(budgets, now):
    return (isinstance(budgets, dict) and set(budgets) == {"five_hour", "weekly"}
            and bool(applicable_windows(budgets))
            and budget_decision(budgets, now=now, max_age=timedelta(seconds=MAX_AGE_SECONDS))
            in ("eligible", "budget_exhausted"))


def read(account, *, now=None):
    if not account:
        return None
    now = now or datetime.now(timezone.utc)
    try:
        path = _directory() / NAME
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                return None
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return None
        data = json.loads(raw)
        if data.get("schema") == 1 and data.get("account") == account and _valid(data["budgets"], now):
            return data["budgets"]
    except (OSError, ValueError, TypeError, AttributeError, IndexError, KeyError):
        pass
    return None


def publish(account, budgets, *, now=None):
    """Called only after an account-matched authoritative read has completed."""
    now = now or datetime.now(timezone.utc)
    temp = None
    try:
        if not account or not _valid(budgets, now):
            return False
        fields = ("remaining_percent", "resets_at", "source", "observed_at", "available", "plan", "applicable")
        clean = {name: {key: row.get(key) for key in fields} for name, row in budgets.items()}
        raw = json.dumps({"schema": 1, "account": account, "budgets": clean},
                         separators=(",", ":"), allow_nan=False).encode()
        if len(raw) > MAX_BYTES:
            return False
        path = _directory() / NAME
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".quota-display-", delete=False) as output:
            temp = Path(output.name)
            output.write(raw)
        os.replace(temp, path)
        return True
    except (OSError, ValueError, TypeError, AttributeError, IndexError, KeyError):
        return False
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


@contextmanager
def reader_slot(*, refresh=False):
    """Display yields to any active real read. Real reads never depend on tmpfs."""
    fd = None
    try:
        try:
            path = _directory() / "gway-agentops-quota-reader.lock"
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC |
                         os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                raise ValueError("unsafe quota lock")
            mode = fcntl.LOCK_EX if refresh else fcntl.LOCK_SH
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except (OSError, ValueError):
            if refresh:
                raise
            # A foreground read arriving later must still use its own live RPC.
        yield fd
    finally:
        if fd is not None:
            os.close(fd)
