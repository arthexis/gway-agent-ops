"""Prepare and probe a candidate under the installer lock without activating it."""
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

from .release_policy import directory_identity, owner_directory, owner_executable, private_file, release_for


@contextmanager
def _build_source(source, sha, root):
    """Export the approved commit into a disposable private build directory.

    PEP 517 backends can write build/ and metadata alongside their inputs.
    Neither those writes nor untracked files from an earlier install belong
    in an immutable deployment checkout or in the approved package.
    """
    with tempfile.TemporaryDirectory(prefix=".build-", dir=root) as temporary:
        staging = Path(temporary)
        archive = staging / "source.tar"
        tree = staging / "source"
        tree.mkdir(mode=0o700)
        subprocess.run(["git", "-C", str(source), "archive", "--format=tar",
                        "--output", str(archive), sha], check=True, timeout=60)
        with tarfile.open(archive, "r:") as stream:
            # Git archives contain only committed files. Extract regular files
            # and directories explicitly; reject links and traversal on every
            # supported Python version (including older 3.11 builds).
            for member in stream:
                relative = Path(member.name)
                if (relative.is_absolute() or not relative.parts
                        or ".." in relative.parts):
                    raise ValueError("unsafe build archive path")
                target = tree / relative
                if member.isdir():
                    target.mkdir(mode=0o700, parents=True, exist_ok=True)
                elif member.isfile():
                    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    with stream.extractfile(member) as src, target.open("xb") as dst:
                        shutil.copyfileobj(src, dst)
                    target.chmod(0o700 if member.mode & 0o111 else 0o600)
                else:
                    raise ValueError("unsupported build archive entry")
        yield tree


PENDING = ".agentops-build-pending"
COMPLETE = ".agentops-build-complete"


class IncompleteBuild(ValueError):
    """The candidate must not be executed without explicit recovery."""


def _evidence(destination, identity):
    return f"v1 {destination.name} {identity[0]} {identity[1]}\n".encode("ascii")


def _record_complete(destination, identity):
    """Mark successful build probes, independently of subsequent activation."""
    fd = os.open(destination / COMPLETE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(_evidence(destination, identity))
        stream.flush()
        os.fsync(stream.fileno())
    fd = os.open(destination, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _complete(destination, identity, history):
    marker = destination / COMPLETE
    try:
        info = private_file(marker)
    except FileNotFoundError:
        pending = destination / PENDING
        if pending.exists() or pending.is_symlink():
            return False
        # Older installations predate completion markers.
        return any(row["sha"] == destination.name and row["identity"] == identity
                   for row in history)
    expected = _evidence(destination, identity)
    return info.st_size == len(expected) and marker.read_bytes() == expected


def quarantine_incomplete(home, root, sha, history):
    """Move one unverified, unreferenced directory under the existing owner lock."""
    releases = root / "releases"
    candidate = releases / sha
    identity = directory_identity(candidate)
    if (_complete(candidate, identity, history)
            or any(row["identity"] == identity for row in history)):
        raise ValueError("cannot recover a completed or verified build")
    for link in (root / "current", root / "previous", home / ".local/bin/agent"):
        if release_for(link, releases) == candidate:
            raise ValueError("cannot recover a referenced release")
    quarantine = root / "quarantine"
    quarantine.mkdir(mode=0o700, exist_ok=True)
    if owner_directory(quarantine).st_mode & 0o077:
        raise ValueError("unsafe build quarantine")
    if directory_identity(candidate) != identity:
        raise ValueError("candidate changed before quarantine")
    # Reserve a unique private parent. Never overwrite or recursively delete a tree.
    saved = Path(tempfile.mkdtemp(dir=quarantine, prefix="interrupted-")) / sha
    candidate.rename(saved)
    if directory_identity(saved) != identity:
        raise ValueError("quarantine identity changed")
    return saved


def prepare_release(source, sha, root, *, run, history):
    """Never run a candidate until its build completed or it was verified previously."""
    destination = root / "releases" / sha
    if destination.is_symlink():
        raise ValueError("symlink release")
    fresh = not destination.exists()
    if fresh:
        destination.mkdir(mode=0o700)
        identity = directory_identity(destination)
        # An old history record can match a reused inode after pruning.
        (destination / PENDING).touch(mode=0o600, exist_ok=False)
        run([sys.executable, "-m", "venv", str(destination)], check=True, timeout=90)
        owner_directory(destination)
        with _build_source(source, sha, root) as build_source:
            run([str(destination / "bin/pip"), "install", "--no-deps", str(build_source)],
                check=True, timeout=300, cwd=build_source, stdout=sys.stderr)
    else:
        identity = directory_identity(destination)
        if not _complete(destination, identity, history):
            raise IncompleteBuild("unverified candidate requires --recover-build")
    exe = destination / "bin/agent"
    owner_executable(exe)
    # Probe the bundled dependency in the immutable release, not the
    # source checkout or a mutable PYTHONPATH, before switching any link.
    run([str(destination / "bin/python"), "-I", "-m", "gway_agent_ops.reservation_bundle"],
        check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    run([str(destination / "bin/gway-reserve"), "--help"], check=True, timeout=30,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    run([str(exe), "--help"], check=True, timeout=30,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if directory_identity(destination) != identity:
        raise ValueError("release directory changed during build")
    if fresh:
        _record_complete(destination, identity)
        (destination / PENDING).unlink()
    return destination, identity
