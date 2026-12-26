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
import tempfile

from . import pickup_budget, quota_display, quota_owner
from .app_server_transport import DIAGNOSTIC_REASONS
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
def _available(home, trace=None):
    state = home / ".local/state"
    root = home / ".local/share/gway-agent-ops"
    trace = {} if trace is None else trace
    with ExitStack() as locks:
        # Box hold_selected_owner takes Remote's operator inode first,
        # then the AgentOps owner scope (including the quota probe lock).
        for stage, path in (("operator_lock", state / "gway-remote/deploy.lock"),
                            ("release_lock", root / ".deploy.lock"),
                            ("probe_lock", root / "dispatch/quota-probe.lock")):
            trace["stage"] = stage
            locks.enter_context(_shared(path))
        # Optional proposal only. Never initialize a parallel authority.
        trace["stage"] = "maintenance_lock"
        optional = state / "maintenance.lock"
        try:
            optional.lstat()
        except FileNotFoundError:
            pass
        else:
            locks.enter_context(_shared(optional))
        # A crashed reservation can outlive its flock. Never read its token.
        trace["stage"] = "reservation"
        reservation = state / "gway-box-owner-reservation"
        if reservation.resolve() != reservation:
            raise ValueError("unsafe reservation path")
        for marker in (reservation / "active.json", state / "maintenance.uncertain"):
            try:
                marker.lstat()
            except FileNotFoundError:
                continue
            raise MaintenancePending("maintenance uncertain")
        yield


class MaintenancePending(ValueError):
    pass


class SandboxUnavailable(ValueError):
    pass


def _context(home):
    context = runtime_context()
    scratch = quota_display._directory() / SCRATCH
    try:
        info = scratch.lstat()
    except OSError:
        raise SandboxUnavailable("scratch unavailable") from None
    if (context["environment"]["CODEX_HOME"] != context["codex_home"]
            or os.statvfs(scratch).f_flag & os.ST_RDONLY
            or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or scratch.stat().st_dev != scratch.parent.stat().st_dev
            or not all(os.statvfs(path).f_flag & os.ST_RDONLY
                       for path in (home, context["codex_home"], "/"))):
        raise SandboxUnavailable("read-only unit required")
    # Codex 0.179 needs writable startup state even for initialize. Keep
    # account lookup and post-RPC revalidation on the original partition.
    original = Path(context["codex_home"])
    if original != home / ".local/share/gway-agent-ops/codex-home":
        raise SandboxUnavailable("canonical adopted runtime required")
    mode = os.environ.get(quota_owner.MODE, "adopted")
    if mode not in ("adopted", "owner"):
        raise quota_owner.IdentityUnavailable("invalid")
    selected = quota_owner.owner_path(home, os.environ) if mode == "owner" else original
    for name, source in (("auth.json", selected), ("config.toml", original)):
        target = scratch / name
        if (not stat.S_ISREG(target.lstat().st_mode)
                or not os.statvfs(target).f_flag & os.ST_RDONLY
                or not target.samefile(source / name)):
            raise SandboxUnavailable("read-only runtime binding required")
    if mode == "owner":
        # Verify the actual read-only mount, not just a pathname before launch.
        # Keep the original partition for RPC matching and display publication.
        quota_owner.require_match(original, scratch)
    env = dict(context["environment"], CODEX_HOME=str(scratch), HOME=str(scratch), TMPDIR=str(scratch),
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


def _tick(home, trace=None):
    trace = {} if trace is None else trace
    trace["stage"] = "reader_lock"
    with quota_display.reader_slot(refresh=True) as fd:
        trace["stage"] = "runtime_context"
        context = _context(home)
        trace["stage"] = "account"
        account = context_id(runtime=lambda: context)
        now = datetime.now(timezone.utc)
        trace["stage"] = "cache"
        current = quota_display.read(account, now=now)
        if current:
            observed = datetime.fromisoformat(current["weekly"]["observed_at"])
            if (now - observed).total_seconds() < REFRESH_AFTER:
                return "fresh"
        trace["stage"] = "retry"
        started = time.monotonic()
        count = _failures(fd, account, started)
        if count is None:
            return "backoff"
        with _available(home, trace):
            trace["stage"] = "pressure"
            if not _ready():
                return "pressure"
            # Reserve a retry interval before spawning, including on timeout.
            trace["stage"] = "retry"
            data = json.dumps([account, started, min(count + 1, len(RETRIES))]).encode()
            os.ftruncate(fd, 0)
            if os.pwrite(fd, data, 0) != len(data):
                raise OSError("short retry record")
            trace["stage"] = "account"
            if context_id(runtime=lambda: context) != account:
                return "changed"
            trace["stage"] = "rpc"
            result = pickup_budget._live_diagnostic(context=context)
            # Only the normal verified reader may publish. Confirm publication
            # actually succeeded, including when the old snapshot is still valid.
            if result["stage"] != "ok":
                trace["stage"] = _known(result["stage"], RPC_STAGES, "rpc")
                trace["reason"] = _known(result.get("reason"), REASONS, "unavailable")
                return "unavailable"
            trace["stage"] = "account_recheck"
            if context_id(runtime=lambda: context) != account:
                return "unavailable"
            trace["stage"] = "publication"
            if result["budgets"] and quota_display.read(account) == result["budgets"]:
                os.ftruncate(fd, 0)
                return "published"
            return "unavailable"


RPC_STAGES = frozenset({
    "resolve_executable", "spawn", "transport", "initialize", "rate_limits_rpc",
    "normalize", "quota_authority", "incomplete_windows", "cleanup", "runtime_context",
})
REASONS = DIAGNOSTIC_REASONS | {
    "account_mismatch", "account_unverified", "quota_bucket_conflict",
    "quota_bucket_unavailable", "ordinary_usage_denied", "ordinary_usage_unavailable",
    "spend_control_reached", "rate_limit_reached", "plan_unverified", "unreaped_child",
}
RECEIPT = "gway-agentops-quota-refresh.json"


def _known(value, allowed, fallback):
    return value if type(value) is str and value in allowed else fallback


def tick(trace=None):
    trace = {} if trace is None else trace
    trace.update(stage="owner", reason=None)
    try:
        uid = os.geteuid()
        home = Path(pwd.getpwuid(uid).pw_dir)
        if not uid or uid != os.getuid() or home != Path.home():
            return "deferred"
        return _tick(home, trace)
    except BlockingIOError:
        trace["reason"] = "busy"
    except MaintenancePending:
        trace["reason"] = "maintenance"
    except quota_owner.IdentityUnavailable as exc:
        trace.update(stage="reader_identity", reason=_known(
            exc.args[0], {"missing", "unsafe", "account_mismatch"}, "invalid"))
    except SandboxUnavailable:
        trace.update(stage="sandbox", reason="unsafe")
    except FileNotFoundError:
        trace["reason"] = "missing"
    except PermissionError:
        trace["reason"] = "permission"
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, OverflowError, StopIteration):
        trace["reason"] = "invalid"
    return "deferred"


def main():
    """Retain one redacted outcome independently of systemd unit garbage collection."""
    trace = {}
    started = time.monotonic_ns()
    outcome = tick(trace)
    row = dict(schema=1, started_ns=started, finished_ns=time.monotonic_ns(),
               outcome=outcome, stage=trace["stage"], reason=trace["reason"])
    tmp = None
    try:
        folder = quota_display._directory()
        with tempfile.NamedTemporaryFile(dir=folder, prefix=".quota-refresh-", delete=False) as f:
            tmp = Path(f.name)
            f.write(json.dumps(row, allow_nan=False).encode("ascii"))
        os.replace(tmp, folder / RECEIPT)
        tmp = None
    except (OSError, ValueError, IndexError):
        return 74
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    if outcome in ("fresh", "published", "backoff", "pressure"):
        return 0
    if outcome == "deferred" and trace["reason"] in ("busy", "maintenance"):
        return 0
    return 75


if __name__ == "__main__":
    raise SystemExit(main())
