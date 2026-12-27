"""Local, partial release evidence. Never a maintenance or backup admission."""
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
import subprocess
import time

from . import maintenance_boundary as boundary, release_build, release_reconcile
from . import publication_review, release_effect
from .release_activation import REPORT_UNITS, SCHEDULER_UNITS, _unit_snapshot
from .release_policy import SHA, directory_identity, owner_directory, owner_executable, private_file
from .release_retention import retention_plan
from .release_state import HISTORY, LOCK, read_history

UNITS = SCHEDULER_UNITS + REPORT_UNITS
MANIFEST = Path("/etc/gway-mcp-providers/agentops.json")
DIGEST = re.compile("[a-f0-9]{64}")


@dataclass(frozen=True)
class Sample:
    challenge: str
    sampled_ns: int
    revision: str
    previous: str
    manifest_sha256: str
    history_sha256: str
    release_identity: tuple
    lock_identity: tuple
    unit_transitions: tuple
    # Neither a successful sample nor an unchanged series proves crash cleanup.
    durable_effects: str = "unknown"
    external_writers_covered: bool = False
    backup_admitted: bool = False
    publication_only: bool = False
    retained_unverified: int = 0


def _stamp(st):
    return st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns


def _lock_stamp(root, fd):
    info = private_file(root / LOCK)
    if _stamp(os.fstat(fd)) != _stamp(info):
        raise ValueError("release lock replaced")
    # Do not mistake another descriptor or an inherited lock for this holder.
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        parts = line.split()
        if (len(parts) == 9 and parts[0] == "lock:"
                and parts[2:6] == ["FLOCK", "ADVISORY", "WRITE", str(os.getpid())]
                and parts[7:] == ["0", "EOF"]):
            major, minor, inode = parts[6].split(":")
            if (int(major, 16), int(minor, 16), int(inode)) == (
                    os.major(info.st_dev), os.minor(info.st_dev), info.st_ino):
                return _stamp(info)
    raise ValueError("release lock no longer held")


def _unit(path, deadline):
    keys = ("Id", "LoadState", "ActiveState", "SubState", "Job", "NeedDaemonReload",
            "FragmentPath", "DropInPaths", "StateChangeTimestampMonotonic")
    runtime = f"/run/user/{os.getuid()}"
    remaining = (deadline - time.monotonic_ns()) / 1e9
    if remaining <= 0:
        raise TimeoutError("unit observation expired")
    result = subprocess.run(
        ["/usr/bin/systemctl", "--user", "show", path.name, "--all",
         "--property=" + ",".join(keys)], timeout=min(remaining, 3), check=True,
        text=True, capture_output=True, env={"LC_ALL": "C", "XDG_RUNTIME_DIR": runtime,
                                           "DBUS_SESSION_BUS_ADDRESS": "unix:path=" + runtime + "/bus"})
    lines = result.stdout.splitlines()
    values = dict(line.split("=", 1) for line in lines)
    if len(lines) != len(keys) or values.keys() != set(keys):
        raise ValueError("unit coverage incomplete")
    row = tuple(values[k] for k in keys)
    name, load, active, sub, job, reload, fragment, overrides, changed = row
    if ((name, load, job, reload, fragment, overrides) !=
            (path.name, "loaded", "0", "no", str(path), "")
            or (active, sub) != ("inactive", "dead")
            or not re.fullmatch("[0-9]+", changed)):
        raise ValueError("unit transition or unresolved unit")
    return name, int(changed)


def _entries(directory, budget):
    with os.scandir(directory) as entries:
        for entry in entries:
            budget.entry()
            yield entry.name


def _builds(home, root, current, previous, budget, publication):
    retained = []
    unit_dir = home / ".config/systemd/user"
    for path in (home / ".local/bin", home / ".config", unit_dir.parent, unit_dir):
        owner_directory(path)
    for directory, prefixes in (
            (root, (".build-", ".verified-", ".reconcile-history-", ".agent-release-")),
            (home / ".local/bin", (".agent-release-",)),
            (unit_dir, tuple("." + name + "." for name in UNITS))):
        for name in _entries(directory, budget):
            if directory == root and name.startswith((release_effect.PENDING, ".release-next-")):
                raise ValueError("pending publication")
            if not name.startswith(prefixes):
                continue
            if (publication is None or directory != root
                    or not re.fullmatch(r"\.build-[a-z0-9_]{8}", name)):
                raise ValueError("interrupted release transaction")
            stage = directory / name
            if owner_directory(stage).st_mode & 0o077:
                raise ValueError("unsafe staging directory")
            retained.append(publication_review.retained_root(root, stage))
    releases = root / "releases"
    owner_directory(releases)
    builds = []
    history = read_history(root) if publication is not None else []
    for name in sorted(_entries(releases, budget)):
        if len(builds) >= 4096 or not SHA.fullmatch(name):
            raise ValueError("unknown release inventory")
        path = releases / name
        identity = directory_identity(path)
        try:
            (path / release_build.PENDING).lstat()
        except FileNotFoundError:
            pass
        else:
            raise ValueError("build pending")
        outside = publication is not None and name not in (current, previous)
        if outside:
            retained.append(publication_review.retained_root(root, path))
        try:
            marker = _stamp(private_file(path / release_build.COMPLETE))
        except FileNotFoundError:
            if publication is None:
                raise
            marker = None
        if (not outside or marker is not None) and not release_build._complete(path, identity, history):
            raise ValueError("build completion unresolved")
        # A killed prune may have removed files but left the directory inode.
        cli = owner_executable(path / "bin/agent")
        builds.append((name, identity, _stamp(path.stat()), marker, _stamp(cli)))
    plan = retention_plan(root, home)
    if (plan["status"] != "candidates_ready" or plan["errors"]
            or (publication is None and any("unverified" in item["reasons"] for item in plan["protected"]))):
        raise ValueError("prune inventory unresolved")
    return builds, plan, retained


def _inventory(home, root, current, previous, manifest_digest, units, budget, publication):
    releases = root / "releases"
    unit_dir = home / ".config/systemd/user"
    builds, plan, retained = _builds(home, root, current, previous, budget, publication)
    facts, verified, _ = release_reconcile.evidence(root, home, current, previous, MANIFEST)
    if not verified or facts["manifest_sha256"] != manifest_digest:
        raise ValueError("unverified release or provider manifest")
    if publication is not None:
        facts["publication_return"] = publication_review.verify(
            root, publication, retained, current, previous, budget)
    links = []
    for link, target in ((root / "current", releases / current),
                         (root / "previous", releases / previous),
                         (home / ".local/bin/agent", releases / current / "bin/agent")):
        st = link.lstat()
        if st.st_uid != os.getuid() or link.readlink() != target:
            raise ValueError("unexpected activation link")
        links.append(_stamp(st))
    installed = []
    for name in UNITS:
        path = unit_dir / name
        snapshot = _unit_snapshot(path)
        if snapshot is None or sha256(snapshot[0]).hexdigest() != units[name]:
            raise ValueError("unit content not covered")
        installed.append(_stamp(path.lstat()))
    return facts, builds, plan, links, installed, _stamp(private_file(root / HISTORY))


@contextmanager
def observe(owner, *, revision, previous, manifest_sha256, unit_digests, deadline_ns, publication=None):
    """Require the independently held canonical owner boundary throughout."""
    if type(owner) is not boundary._OwnerProof:
        raise ValueError("live owner boundary required")
    units = dict(unit_digests)
    if (not SHA.fullmatch(revision) or not SHA.fullmatch(previous) or revision == previous
            or not DIGEST.fullmatch(manifest_sha256) or set(units) != set(UNITS)
            or not all(DIGEST.fullmatch(value) for value in units.values())):
        raise ValueError("incomplete release registration")
    if type(deadline_ns) is not int or not 0 < deadline_ns - time.monotonic_ns() <= 30_000_000_000:
        raise TimeoutError("invalid observation deadline")
    home = Path.home()
    root = home / ".local/share/gway-agent-ops"
    binding = owner.recheck()
    if (binding["canonical_roots"] is not True or binding["uid"] != os.getuid()
            or binding["dispatch_root"]["path"] != str(root / "dispatch")
            or binding["background_root"]["path"] != str(root / "background")):
        raise ValueError("incomplete owner coverage")
    dirs = (home, home / ".local", home / ".local/share", root)
    identities = [directory_identity(d) for d in dirs]
    budget = boundary._ObservationBudget()
    # Same inode as release_state.locked, existing-only and nonblocking.
    with boundary._existing_lock(root / LOCK) as fd:
        lock = _lock_stamp(root, fd)
        used = set()
        live = True

        def guard():
            if not live or time.monotonic_ns() >= deadline_ns:
                raise TimeoutError("release observation expired")
            if (owner.recheck() != binding or [directory_identity(d) for d in dirs] != identities
                    or _lock_stamp(root, fd) != lock):
                raise ValueError("owner or release lock changed")
            boundary._check_leases(root / "dispatch", budget)
            if time.monotonic_ns() >= deadline_ns:
                raise TimeoutError("release observation expired")

        def sample():
            guard()
            args = home, root, revision, previous, manifest_sha256, units, budget, publication
            state = _inventory(*args)
            transitions = tuple(_unit(home / ".config/systemd/user" / name, deadline_ns)
                                for name in UNITS)
            if _inventory(*args) != state:
                raise ValueError("release changed during observation")
            guard()
            return state, transitions

        baseline = sample()

        def read(challenge):
            nonlocal live
            try:
                if not DIGEST.fullmatch(challenge) or challenge in used:
                    raise ValueError("invalid or repeated challenge")
                used.add(challenge)
                if sample() != baseline:
                    raise ValueError("release or unit generation changed")
                facts = baseline[0][0]
                return Sample(challenge, time.monotonic_ns(), revision, previous, manifest_sha256,
                              facts["history_sha256"], tuple(facts["identity"]), lock, baseline[1],
                              publication_only=publication is not None,
                              retained_unverified=len(publication.retained) if publication else 0)
            except BaseException:
                live = False
                raise

        try:
            yield read
            if sample() != baseline:
                raise ValueError("release or unit generation changed")
        finally:
            live = False
