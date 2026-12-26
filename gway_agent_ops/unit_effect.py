"""Transient unit evidence. No service outcome inferred from systemd-run."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys


def check(ok):
    if not ok:
        raise ValueError("unit effect unverified")


def sync(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def append(path, row):
    data = json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    sync(path.parent)
    return hashlib.sha256(data).hexdigest()


def directory(path):
    info = path.lstat()
    check(path.resolve(strict=True) == path and stat.S_ISDIR(info.st_mode)
          and info.st_uid == os.getuid() and not info.st_mode & 0o077)


def identity(unit, nonce):
    return dict(unit=unit + ".service", nonce=nonce, uid=os.getuid(), node=os.uname().nodename,
                boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip())


def issue_attempt(root, digest):
    """Reconcile one issue handoff while the caller holds submission.lock.

    Keep the existing 32-hex journal format. A surviving fragment is enough
    to prohibit replay. Only a matching ExecStartPre proves unit startup.
    Neither a start nor a clean stop proves an issue result.
    """
    check(re.fullmatch("[0-9a-f]{64}", digest))
    unit = "gway-agent-" + digest[:32]
    nonce = hashlib.sha256(("issue-unit-v1/" + digest).encode()).hexdigest()[:32]
    directory(root)
    journal = root / "unit-effects"
    try:
        directory(journal)
    except FileNotFoundError:
        return begin(root, unit, nonce=nonce), None
    found = {}
    for phase in ("pending", "start", "settled", "intent"):
        path = journal / (nonce + "." + phase)
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 4096):
            return None, "launch_unconfirmed"
        found[phase] = path
    if not found:
        return begin(root, unit, nonce=nonce), None
    try:
        source, = [found[k] for k in ("pending", "intent") if k in found]
        data = source.read_bytes()
        check(json.loads(data) == identity(unit, nonce))
        start = json.loads(found["start"].read_bytes())
        check(type(start) is dict and set(start) == {"operation", "invocation", "cgroup"}
              and start["operation"] == hashlib.sha256(data).hexdigest()
              and type(start["invocation"]) is str
              and re.fullmatch("[0-9a-f]{32}", start["invocation"])
              and type(start["cgroup"]) is int and start["cgroup"] > 0)
        if "settled" in found or "intent" in found:
            check(json.loads(found["settled"].read_bytes()) == start)
    except (OSError, ValueError, KeyError, RecursionError):
        return None, "launch_unconfirmed"
    return None, "requested"


def begin(root, unit, *, nonce=None):
    # Caller holds submission.lock (also for background scheduler handoff).
    directory(root)
    check(re.fullmatch("gway-(agent|background)-[0-9a-f]{32}", unit))
    journal = root / "unit-effects"
    journal.mkdir(exist_ok=True, mode=0o700)
    directory(journal)
    sync(root)
    nonce = nonce or secrets.token_hex(16)
    script = Path(__file__).resolve(strict=True)
    check(all(re.fullmatch(r"/[a-zA-Z0-9_./+-]+", str(p)) for p in (journal, script)))
    command = f"/usr/bin/python3 -IBS {script} {journal} {unit} {nonce}"
    digest = append(journal / (nonce + ".pending"), identity(unit, nonce))
    return ["--property=ExitType=cgroup", "--property=ExecStartPre=" + command + " " + digest + " start",
            "--property=ExecStopPost=" + command + " " + digest + " stop"]


def transition(journal, unit, nonce, digest, phase):
    directory(journal)
    pending = journal / (nonce + ".pending")
    data = pending.read_bytes()
    row = identity(unit, nonce)
    check(hashlib.sha256(data).hexdigest() == digest and json.loads(data) == row)
    invocation = os.environ["INVOCATION_ID"]
    check(re.fullmatch("[0-9a-f]{32}", invocation))
    line, = Path("/proc/self/cgroup").read_text().splitlines()
    check(line.startswith("0::/") and ".." not in line.split("/"))
    group = Path("/sys/fs/cgroup") / line[4:]
    if group.name == ".control":
        group = group.parent
    check(group.name == row["unit"])
    record = dict(operation=digest, invocation=invocation, cgroup=group.stat().st_ino)
    start = journal / (nonce + ".start")
    if phase == "start":
        append(start, record)
        return
    check(phase == "stop" and os.environ["SERVICE_RESULT"] == "success"
          and os.environ["EXIT_CODE"] == "exited" and os.environ["EXIT_STATUS"] == "0"
          and json.loads(start.read_bytes()) == record)
    # Only this finalizer may remain, including in the .control subgroup.
    pids = []
    for child in group.iterdir():
        if child.is_dir():
            check(child.name == ".control" and not any(p.is_dir() for p in child.iterdir()))
            pids.extend((child / "cgroup.procs").read_text().split())
    pids.extend((group / "cgroup.procs").read_text().split())
    check(pids == [str(os.getpid())])
    with os.fdopen(os.open(journal.parent / "submission.lock", os.O_RDWR | os.O_NOFOLLOW), "r+b") as gate:
        fcntl.flock(gate, fcntl.LOCK_EX)
        check(pending.read_bytes() == data)
        append(journal / (nonce + ".settled"), record)
        os.rename(pending, journal / (nonce + ".intent"))
        sync(journal)


if __name__ == "__main__":
    transition(Path(sys.argv[1]), *sys.argv[2:])
