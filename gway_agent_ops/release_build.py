"""Prepare and probe a candidate under the installer lock without activating it."""
from contextlib import contextmanager
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

from .release_policy import directory_identity, owner_directory, owner_executable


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


def prepare_release(source, sha, root, *, run):
    """Leave incomplete builds in place for explicit recovery by the owner."""
    destination = root / "releases" / sha
    if destination.is_symlink():
        raise ValueError("symlink release")
    if not destination.exists():
        run([sys.executable, "-m", "venv", str(destination)], check=True, timeout=90)
        owner_directory(destination)
        with _build_source(source, sha, root) as build_source:
            run([str(destination / "bin/pip"), "install", "--no-deps", str(build_source)],
                check=True, timeout=300, cwd=build_source)
    else:
        owner_directory(destination)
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
    return destination, directory_identity(destination)
