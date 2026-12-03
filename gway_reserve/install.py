"""Owner-local immutable source release; no pip/network or resident service."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import shutil
import secrets

from .core import _private, _sync, ReservationError, _file

FILES = ("gway_reserve/__init__.py", "gway_reserve/core.py", "gway_reserve/cli.py",
         "gway_reserve/install.py")
LAUNCHER = b"""#!/usr/bin/python3
import sys
from pathlib import Path
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gway_reserve.cli import main
raise SystemExit(main())
"""


def git(source, *args):
    return subprocess.check_output(["git", "-C", str(source), *args], timeout=15)


def _contents(source, revision):
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ReservationError("revision_invalid")
    if git(source, "rev-parse", "HEAD").decode().strip() != revision:
        raise ReservationError("revision_mismatch")
    if git(source, "status", "--porcelain", "--untracked-files=all"):
        raise ReservationError("source_dirty")
    contents = {name: git(source, "show", revision + ":" + name) for name in FILES}
    contents["bin/gway-reserve"] = LAUNCHER
    contents["receipt.json"] = (json.dumps({"revision": revision,
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}},
        sort_keys=True) + "\n").encode()
    return contents


def _verify(dest, contents):
    for name, expected in contents.items():
        path = dest / name
        if path.is_symlink() or not path.is_file() or path.read_bytes() != expected:
            raise ReservationError("release_content_mismatch")
        meta = path.stat()
        if meta.st_uid != os.getuid() or meta.st_mode & 0o022:
            raise ReservationError("release_unsafe")
        if name.startswith("bin/") and not meta.st_mode & 0o100:
            raise ReservationError("launcher_not_executable")
    if set(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file() or p.is_symlink()) != set(contents):
        raise ReservationError("release_unexpected_files")


def install(source, revision, *, root=None, bin_dir=None):
    if os.getuid() == 0:
        raise ReservationError("non_root_required")
    root = Path(root or Path.home()/".local/share/gway-reserve")
    bin_dir = Path(bin_dir or Path.home()/".local/bin")
    _private(root)
    releases = root / "releases"
    _private(releases)
    bin_dir.mkdir(parents=True, exist_ok=True)
    meta = bin_dir.lstat()
    if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o022:
        raise ReservationError("bin_directory_unsafe")
    from .core import Store
    contents = _contents(Path(source), revision)
    dest = releases / revision
    launcher = bin_dir / "gway-reserve"
    target = dest / "bin/gway-reserve"
    with Store(root / "install-state").locked("install:gway-reserve"):
        if dest.exists() or dest.is_symlink():
            _private(dest)
            _verify(dest, contents)
        else:
            temp = Path(tempfile.mkdtemp(prefix=".stage-", dir=releases))
            try:
                for name, data in contents.items():
                    path = temp / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("xb") as stream:
                        stream.write(data)
                        stream.flush()
                        os.fsync(stream.fileno())
                    path.chmod(0o700 if name.startswith("bin/") else 0o600)
                _verify(temp, contents)
                subprocess.run(["/usr/bin/python3", "-B", str(temp/"bin/gway-reserve"), "--help"],
                               check=True, stdout=subprocess.DEVNULL, timeout=10)
                for path in (temp/"bin", temp/"gway_reserve", temp):
                    _sync(path)
                os.rename(temp, dest)
                _sync(releases)
            finally:
                if temp.exists():
                    shutil.rmtree(temp)
        if launcher.is_symlink():
            previous = launcher.readlink()
            if previous == target:
                return {"changed": False, "revision": revision}
            if not previous.is_absolute() or previous.parent.parent.parent != releases or not re.fullmatch(r"[0-9a-f]{40}", previous.parent.parent.name) or previous.name != "gway-reserve" or previous.parent.name != "bin":
                raise ReservationError("foreign_launcher")
        elif launcher.exists():
            raise ReservationError("foreign_launcher")
        tmp = bin_dir / (".gway-reserve-" + secrets.token_hex(16))
        tmp.symlink_to(target)
        try:
            os.replace(tmp, launcher)
            _sync(bin_dir)
        finally:
            tmp.unlink(missing_ok=True)
        return {"changed": True, "revision": revision}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--source", required=True)
    p.add_argument("--revision", required=True)
    args = p.parse_args()
    print(json.dumps(install(args.source, args.revision)))


if __name__ == "__main__":
    main()
