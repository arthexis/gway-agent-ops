"""Activate owner-managed CLI, release links and systemd units as one transaction."""
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import stat
import subprocess
import uuid

from .release_policy import approved_input, owner_directory, release_for


def _sync_parent(path):
    fd = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _switch(link, target):
    link.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    owner_directory(link.parent)
    temp = link.parent / (".agent-release-" + uuid.uuid4().hex)
    try:
        temp.symlink_to(target)
        os.replace(temp, link)
        _sync_parent(link)
    finally:
        temp.unlink(missing_ok=True)


def link_snapshot(links):
    snapshot = {}
    for link in links:
        if link.is_symlink():
            snapshot[link] = link.readlink()
        elif link.exists():
            raise ValueError("unexpected non-link activation")
        else:
            snapshot[link] = None
    return snapshot


def _restore_links(snapshot, staged):
    """Restore validated pointers exactly, including an absent first-install link."""
    failed = False
    for link, prior in snapshot.items():
        try:
            current = link_snapshot((link,))[link]
            if current == prior:
                continue
            if link not in staged or current != staged[link]:
                raise ValueError("activation pointer changed during rollback")
            if prior is None:
                link.unlink()
                _sync_parent(link)
            else:
                _switch(link, prior)
        except (OSError, ValueError):
            failed = True
    if failed or link_snapshot(snapshot) != snapshot:
        raise RuntimeError("Agent Ops release pointer rollback could not be confirmed")


def probe_cli(link, *, run=subprocess.run):
    for argument in ("--help", "--version"):
        run([str(link), argument], check=True, timeout=30,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


SCHEDULER_UNITS = (
    "gway-agent-ops-scheduler.service", "gway-agent-ops-scheduler.timer",
    "gway-agent-ops-quota-display.service", "gway-agent-ops-quota-display.timer",
)
REPORT_UNITS = ("gway-agent-report.service", "gway-agent-report.timer")


def _unit_snapshot(path):
    if not path.exists() and not path.is_symlink():
        return None
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or info.st_mode & 0o022 or info.st_size > 8192):
        raise ValueError("unsafe user unit destination")
    return path.read_bytes(), stat.S_IMODE(info.st_mode)


def plan_user_units(source, home, sha):
    """Validate every template/destination before publishing any unit."""
    root = home / ".config"
    for child in (root, root / "systemd", root / "systemd/user"):
        if child.is_symlink():
            raise ValueError("unsafe user unit directory")
        child.mkdir(mode=0o700, exist_ok=True)
        owner_directory(child)
    plan = {}
    for folder, names in (("packaging/systemd", SCHEDULER_UNITS),
                          ("systemd", REPORT_UNITS)):
        for name in names:
            template = source / folder / name
            info = template.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > 8192:
                raise ValueError("invalid user unit template")
            dest = root / "systemd/user" / name
            plan[dest] = (_unit_snapshot(dest), approved_input(source, sha, f"{folder}/{name}"))
    return plan


def _write_unit(dest, data, mode=0o600):
    temp = dest.parent / ("." + dest.name + "." + uuid.uuid4().hex)
    try:
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, dest)
        _sync_parent(dest)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def _user_unit_transaction(plan):
    """Stage scheduler, display and report units without enabling or starting services."""
    try:
        for dest, (prior, data) in plan.items():
            if _unit_snapshot(dest) != prior:
                raise ValueError("user unit changed during installation")
            if prior is None or prior[0] != data:
                _write_unit(dest, data)
        yield
    except BaseException:
        failed = False
        for dest, (prior, data) in reversed(tuple(plan.items())):
            try:
                current = _unit_snapshot(dest)
                if current == prior:
                    continue
                if current != (data, 0o600):
                    raise ValueError("user unit changed during rollback")
                if prior is None:
                    dest.unlink()
                    _sync_parent(dest)
                else:
                    _write_unit(dest, *prior)
            except (OSError, ValueError):
                failed = True
        if failed or any(_unit_snapshot(dest) != prior for dest, (prior, _) in plan.items()):
            raise RuntimeError("Agent Ops user unit rollback could not be confirmed")
        raise


@dataclass(frozen=True)
class Activation:
    entry: Path
    current: Path
    previous: Path
    old: Path | None
    snapshot: dict

    @classmethod
    def capture(cls, home, root):
        """Validate all existing pointers before starting a build."""
        releases = root / "releases"
        entry = home / ".local/bin/agent"
        current, previous = root / "current", root / "previous"
        old = release_for(entry, releases)
        release_for(current, releases)
        release_for(previous, releases)
        return cls(entry, current, previous, old, link_snapshot((current, entry, previous)))

    @contextmanager
    def activate(self, destination, plan, *, run):
        """Keep rollback available until the caller accepts provider publication."""
        if link_snapshot(self.snapshot) != self.snapshot:
            raise ValueError("activation pointers changed during build")
        exe = destination / "bin/agent"
        staged = {}

        def publish(link, target):
            if link_snapshot((link,))[link] != self.snapshot[link]:
                raise ValueError("activation pointer changed during installation")
            staged[link] = target
            _switch(link, target)

        def verify_staged():
            for dest, (prior, data) in plan.items():
                expected = prior if prior is not None and prior[0] == data else (data, 0o600)
                if _unit_snapshot(dest) != expected:
                    raise ValueError("user unit changed during publication, reconciliation required")
            if link_snapshot(self.snapshot) != {**self.snapshot, **staged}:
                raise ValueError("activation pointers changed during publication, reconciliation required")

        try:
            with _user_unit_transaction(plan):
                if self.old is not None and self.old != destination:
                    publish(self.previous, self.old)
                # Resolve the existing pointer before the two adjacent replacements.
                change_current = not self.current.is_symlink() or self.current.resolve() != destination
                if self.old != destination:
                    publish(self.entry, exe)
                if change_current:
                    publish(self.current, destination)
                if (self.entry.resolve(strict=True) != exe
                        or self.current.resolve(strict=True) != destination):
                    raise ValueError("installed activation mismatch")
                probe_cli(self.entry, run=run)
                verify_staged()
                yield
        except BaseException:
            _restore_links(self.snapshot, staged)
            raise
        # The external publisher may already have committed its manifest.
        # Refuse acceptance, but never roll back just the local half now.
        verify_staged()
