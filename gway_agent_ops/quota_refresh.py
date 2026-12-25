"""Owner timer only. No task, mailbox, scheduler or admission entry point."""
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import pwd
import stat
import time

from . import pickup_budget, quota_display
from .adaptive_budget import context_id
from .quota_pacing import MAX_AGE_SECONDS
from .runtime import runtime_context

REFRESH_AFTER = MAX_AGE_SECONDS - 300
RETRIES = (120, 240, 480)
SCRATCH = "gway-agentops-quota-scratch"


def _ready():
    entries = Path("/proc/meminfo").read_text().splitlines()
    available = next(int(line.split()[1]) for line in entries if line.startswith("MemAvailable:"))
    return available >= 512 * 1024 and 0 <= os.getloadavg()[0] < len(os.sched_getaffinity(0)) * .8


@contextmanager
def _shared(path):
    """Never create persistent state. Require the installed owner's existing lock."""
    parent = path.parent.lstat()
    if (path.resolve(strict=True) != path or not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != os.getuid() or parent.st_mode & 0o022):
        raise ValueError("unsafe owner lock path")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or st.st_nlink != 1 or stat.S_IMODE(st.st_mode) != 0o600):
            raise ValueError("unsafe owner lock")
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        if not os.path.samestat(st, path.lstat()):
            raise ValueError("owner lock replaced")
        yield
    finally:
        os.close(fd)


@contextmanager
def _available(home):
    state = home / ".local/state"
    root = home / ".local/share/gway-agent-ops"
    with ExitStack() as locks:
        # Box hold_selected_owner takes Remote's operator inode first,
        # then the AgentOps owner scope (including the quota probe lock).
        for path in (state / "gway-remote/deploy.lock", root / ".deploy.lock",
                     root / "dispatch/quota-probe.lock"):
            locks.enter_context(_shared(path))
        # Optional proposal only. Never initialize a parallel authority.
        optional = state / "maintenance.lock"
        try:
            optional.lstat()
        except FileNotFoundError:
            pass
        else:
            locks.enter_context(_shared(optional))
        # A crashed reservation can outlive its flock. Never read its token.
        reservation = state / "gway-box-owner-reservation"
        if reservation.resolve() != reservation:
            raise ValueError("unsafe reservation path")
        for marker in (reservation / "active.json", state / "maintenance.uncertain"):
            try:
                marker.lstat()
            except FileNotFoundError:
                continue
            raise ValueError("maintenance uncertain")
        yield


def _context(home):
    context = runtime_context()
    scratch = quota_display._directory() / SCRATCH
    info = scratch.lstat()
    if (context["environment"]["CODEX_HOME"] != context["codex_home"]
            or os.statvfs(scratch).f_flag & os.ST_RDONLY
            or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or scratch.stat().st_dev != scratch.parent.stat().st_dev
            or not all(os.statvfs(path).f_flag & os.ST_RDONLY
                       for path in (home, context["codex_home"], "/"))):
        raise ValueError("read-only unit required")
    # The original account and config stay mounted read-only. The service
    # manager removes the private runtime directory even on timeout.
    env = dict(context["environment"], HOME=str(scratch), TMPDIR=str(scratch),
               XDG_CACHE_HOME=str(scratch), CODEX_SQLITE_HOME=str(scratch))
    return dict(context, environment=env)


def _failures(fd, account, now):
    try:
        previous, started, count = json.loads(os.pread(fd, 512, 0))
        if (previous == account and type(count) is int and 1 <= count <= len(RETRIES)
                and type(started) in (float, int) and 0 <= now - started < 86400):
            return None if now - started < RETRIES[count-1] else count
    except (TypeError, ValueError, OverflowError, RecursionError):
        pass
    return 0


def _tick(home):
    with quota_display.reader_slot(refresh=True) as fd:
        context = _context(home)
        account = context_id(runtime=lambda: context)
        now = datetime.now(timezone.utc)
        current = quota_display.read(account, now=now)
        if current:
            observed = datetime.fromisoformat(current["weekly"]["observed_at"])
            if (now - observed).total_seconds() < REFRESH_AFTER:
                return "fresh"
        started = time.monotonic()
        count = _failures(fd, account, started)
        if count is None:
            return "backoff"
        with _available(home):
            if not _ready():
                return "pressure"
            # Reserve a retry interval before spawning, including on timeout.
            data = json.dumps([account, started, min(count + 1, len(RETRIES))]).encode()
            os.ftruncate(fd, 0)
            if os.pwrite(fd, data, 0) != len(data):
                raise OSError("short retry record")
            if context_id(runtime=lambda: context) != account:
                return "changed"
            result = pickup_budget._live_diagnostic(context=context)
            # Only the normal verified reader may publish. Confirm publication
            # actually succeeded, including when the old snapshot is still valid.
            if (result["stage"] == "ok" and context_id(runtime=lambda: context) == account
                    and quota_display.read(account) == result["budgets"]):
                os.ftruncate(fd, 0)
                return "published"
            return "unavailable"


def tick():
    try:
        uid = os.geteuid()
        home = Path(pwd.getpwuid(uid).pw_dir)
        if not uid or uid != os.getuid() or home != Path.home():
            return "deferred"
        return _tick(home)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, OverflowError, StopIteration):
        return "deferred"


if __name__ == "__main__":
    tick()
