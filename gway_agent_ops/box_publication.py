"""One read-only publication sample for Box. Never grant capture authority."""
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import sys
import time

from . import publication_review as review, release_observation as release
from .release_policy import SHA, owner_directory, owner_executable, private_file
from .release_state import HISTORY, LOCK, read_history


def require(ok):
    if not ok:
        raise ValueError("unverified publication")


def guard(root, request):
    require(os.getuid() == os.geteuid() == request["uid"] != 0
            and request["operation"] == "publisher:agentops"
            and request["node"] == os.uname().nodename.split(".")[0]
            and request["boot"] == Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            and time.monotonic_ns() < request["end"] and os.getppid() == request["holder"])
    info = private_file(root / LOCK)
    require([info.st_dev, info.st_ino] == request["lock"])
    key = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
    expected = ["FLOCK", "ADVISORY", "WRITE", str(os.getppid()), key, "0", "EOF"]
    with open("/proc/locks", encoding="ascii") as locks:
        for index, line in enumerate(locks):
            require(index < 65536)
            if line.split()[1:] == expected:
                return
    raise ValueError("missing parent exclusion")


def sample(request):
    home = Path.home()
    root = home / ".local/share/gway-agent-ops"
    for path in (home, home / ".local", root.parent, root):
        owner_directory(path)
    require(root.resolve(strict=True) == root)
    guard(root, request)
    current = request["revision"]
    inputs = request["inputs"]
    previous = inputs["previous"]
    require(set(inputs) == {"previous", "retained"} and SHA.fullmatch(current)
            and SHA.fullmatch(previous) and previous != current
            and request["executable"] == str(root / "current/bin/agent-mcp"))
    pin = review.PublicationReview(request["tip"], tuple(tuple(r) for r in inputs["retained"]))
    budget = release.boundary._ObservationBudget()
    builds, plan, retained = release._builds(home, root, current, previous, budget, pin)
    result = review.verify(root, pin, retained, current, previous, budget)
    returned = json.loads(release.boundary._read(root / ".release-effect-returned", budget))
    require(sha256(review._canonical(returned)).hexdigest() == result)
    if returned["operation"] == "publish":
        require(returned["targets"] == [current, request["deployment"]])
    releases = root / "releases"
    active = releases / current
    links = []
    for path, target in ((root / "current", active), (root / "previous", releases / previous),
                         (home / ".local/bin/agent", active / "bin/agent")):
        info = path.lstat()
        require(stat.S_ISLNK(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                and path.resolve(strict=True) == target)
        links.append([release._stamp(info), os.readlink(path)])
    records = read_history(root)
    require(len(records) == len({r["sha"] for r in records}))
    for revision in (current, previous):
        require(dict(sha=revision, identity=release.directory_identity(releases / revision)) in records)
    for name, *_ in builds:
        exe = owner_executable(releases / name / "bin/agent")
        require(exe.st_size and exe.st_nlink == 1)
    mcp = owner_executable(active / "bin/agent-mcp")
    require(mcp.st_size and mcp.st_nlink == 1)
    facts = [result, builds, plan, links, release._stamp(mcp), release._stamp(private_file(root / HISTORY))]
    guard(root, request)
    return dict(request=sha256(review._canonical(request)).hexdigest(),
                publication=sha256(review._canonical(facts)).hexdigest(), backup_admitted=False)


def main():
    require(sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode)
    raw = sys.stdin.buffer.read(1048577)
    require(0 < len(raw) <= 1048576)
    print(json.dumps(sample(json.loads(raw))))
