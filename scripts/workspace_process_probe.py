#!/usr/bin/python3 -I
"""Root-installed read-only workspace evidence; no command execution."""
import os
from pathlib import Path
import pwd
import re
import stat
import sys


def checked_workspace(raw, uid):
    base = Path(pwd.getpwuid(uid).pw_dir) / ".local/share/gway-agent-ops/workspaces"
    path = Path(raw)
    parts = path.relative_to(base).parts
    if (len(parts) != 2 or not all(re.fullmatch(r"[A-Za-z0-9_.-]+", p)
                                  and p not in (".", "..") for p in parts)
            or str(path) != raw or path.resolve(strict=True) != path):
        raise ValueError("invalid workspace")
    for p in (base, path.parent, path):
        info = p.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o022:
            raise ValueError("unsafe workspace")
    if base.stat().st_mode & 0o077:
        raise ValueError("workspace root not private")
    return path


def scan(path, uid, proc_root=Path("/proc")):
    count = descriptors = 0
    for proc in proc_root.iterdir():
        if not proc.name.isdecimal():
            continue
        count += 1
        if count > 4096:
            raise ValueError("scan limit")
        try:
            lines = (proc / "status").read_text().splitlines()
            ids = [line.split()[1:] for line in lines if line.startswith("Uid:")]
            if len(ids) != 1 or len(ids[0]) != 4:
                raise ValueError("unknown uid")
            if uid not in [int(x) for x in ids[0]]:
                continue
            for link in (proc / "cwd", *(proc / "fd").iterdir()):
                descriptors += 1
                if descriptors > 32768:
                    raise ValueError("scan limit")
                try:
                    target = os.readlink(link)
                except FileNotFoundError:
                    continue
                if target.startswith("/") and Path(target.removesuffix(" (deleted)")).is_relative_to(path):
                    return "active"
        except FileNotFoundError:
            if proc.exists():
                raise ValueError("process evidence unavailable")
    return "clear"


def main():
    try:
        if os.geteuid() != 0 or len(sys.argv) != 1:
            raise ValueError("invalid invocation")
        uid = int(os.environ["SUDO_UID"])
        if uid <= 0:
            raise ValueError("invalid uid")
        raw = sys.stdin.buffer.read(4097)
        if len(raw) > 4096 or not raw.endswith(b"\n") or b"\n" in raw[:-1]:
            raise ValueError("invalid input")
        path = checked_workspace(raw[:-1].decode("utf-8"), uid)
        before = path.stat()
        result = scan(path, uid)
        after = checked_workspace(raw[:-1].decode("utf-8"), uid).stat()
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise ValueError("workspace changed")
        print(result)
        return 0
    except (OSError, ValueError, KeyError, UnicodeError):
        print("unavailable")
        return 1


if __name__ == "__main__":
    sys.exit(main())
