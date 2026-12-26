"""Read-only admission, provenance and owner checks shared by release operations."""
from __future__ import annotations

import os
import re
import stat
import subprocess

SHA = re.compile(r"[a-f0-9]{40}")


def require_idle(*, preparing_cut=False, state_dir=None, _gate_fd=None):
    from .admission_status import status
    result = status(state_dir=state_dir, _gate_fd=_gate_fd) if state_dir is not None else status()
    if preparing_cut and state_dir is not None and result.get("repository_leases"):
        from .upgrade_dispatch import inactive_writers
        if len(inactive_writers(state_dir)) == len(result["repository_leases"]):
            result = {**result, "repository_leases":[]}
    if (result.get("state") != "idle" or result.get("active_count") != 0
            or (not preparing_cut and result.get("explicit_submissions"))
            or any(result.get(key) for key in ("reservations",
                "repository_leases", "external_writers", "quota_suspensions",
                "retained_resume_reservations"))):
        raise ValueError("admission not idle")


def git_text(source, *args, run=subprocess.run):
    return run(["git", "-C", str(source), *args], capture_output=True,
               text=True, check=True, timeout=20).stdout.strip()


def require_checkout(source, sha, *, run=subprocess.run):
    """Check the approved revision and all tracked and untracked changes."""
    if not SHA.fullmatch(sha or ""):
        raise ValueError("full approved source SHA required")

    if (git_text(source, "rev-parse", "--verify", "HEAD", run=run) != sha
            or git_text(source, "status", "--porcelain", "--untracked-files=all", run=run)):
        raise ValueError("unapproved or dirty deployment checkout")


def approved_input(source, sha, relative, *, run=subprocess.run):
    """Check the exact bytes even when Git status hides a local modification."""
    path = source / relative
    if path.resolve(strict=True) != path or not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("unsafe deployment input")
    committed = run(["git", "-C", str(source), "cat-file", "blob", f"{sha}:{relative}"],
                    capture_output=True, check=True, timeout=20).stdout
    if path.read_bytes() != committed:
        raise ValueError("deployment input differs from approved revision")
    return committed


def owner_directory(path):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022):
        raise ValueError("unsafe owner directory")
    return info


def directory_identity(path):
    """Return the stable [device, inode] pair recorded in verification history."""
    info = owner_directory(path)
    return [info.st_dev, info.st_ino]


def owner_executable(path):
    owner_directory(path.parent)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or not info.st_mode & 0o100):
        raise ValueError("untrusted owner executable")
    return info


def private_file(path):
    return require_private_file(path.lstat())


def require_private_file(info):
    """Check either lstat evidence or the already-open lock descriptor."""
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_nlink != 1):
        raise ValueError("unsafe owner file")
    return info


def release_for(link, releases):
    if not link.is_symlink():
        if link.exists():
            raise ValueError("unexpected non-link activation")
        return None
    resolved = link.resolve(strict=True)
    directory = releases.resolve(strict=True)
    if resolved.parent == directory and SHA.fullmatch(resolved.name):
        return resolved
    if resolved.parent.name == "bin" and resolved.name == "agent":
        candidate = resolved.parent.parent
        if candidate.parent == directory and SHA.fullmatch(candidate.name):
            return candidate
    raise ValueError("unrecognized activation target")
