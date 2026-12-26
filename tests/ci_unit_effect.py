"""Disposable hosted runner only. No credentials, models or network tasks."""
import fcntl
import json
import os
from pathlib import Path
import secrets
import subprocess
import time
import zipfile

from gway_agent_ops import background as b, nonblocking as n

assert os.environ["GITHUB_ACTIONS"] == "true"
requests = b.STATE.parent / "dispatch/requests"
requests.mkdir(mode=0o700, parents=True, exist_ok=True)
requests.parent.chmod(0o700)
journal = requests / "unit-effects"


def wait(test):
    for _ in range(300):
        if test():
            return
        time.sleep(.1)
    raise AssertionError("unit lifecycle timeout")


def handoff(script):
    digest = secrets.token_hex(32)
    executable = requests / digest
    executable.write_text("#!/bin/sh\n" + script)
    executable.chmod(0o700)
    with n.os.fdopen(os.open(requests / "submission.lock", os.O_CREAT | os.O_RDWR, 0o600), "r+b") as gate:
        fcntl.flock(gate, fcntl.LOCK_EX)
        result = n._launch("demo/repo#1", "now", digest, str(executable),
                           requests / (digest + ".json"), {"state": "requested"}, subprocess.run)
        assert result["state"] == "requested", result
        pending, = journal.glob("*.pending")
        return pending, digest


try:
    done = requests / "descendant"
    p, digest = handoff(f"(sleep 2; touch {done}) &\nexit 0\n")
    wait(lambda: p.with_suffix(".start").exists())
    assert p.exists() and not done.exists()
    wait(lambda: p.with_suffix(".intent").exists())
    assert done.exists() and p.with_suffix(".settled").exists()
    # Re-enter after systemd collected the unit. A surviving receipt must
    # prevent a second launch even when the request marker was rolled back.
    def forbidden(*args, **kwargs):
        raise AssertionError("duplicate systemd dispatch")

    with (requests / "submission.lock").open("r+b") as gate:
        fcntl.flock(gate, fcntl.LOCK_EX)
        recovered = n._launch("demo/repo#1", "now", digest, str(requests / digest),
                              requests / (digest + ".json"),
                              {"state": "launch_unconfirmed"}, forbidden)
        assert recovered["state"] == "requested"
    output = requests / "output"
    output.mkdir(mode=0o700)
    b.CONFIG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with b.CONFIG.open("x") as f:
        os.fchmod(f.fileno(), 0o600)
        json.dump(dict(roots=[str(output)], policy=dict(min_disk_bytes=1, min_ram_bytes=1,
                                                       max_load=10000, max_iowait=100)), f)
    archive = output / "test.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("result.txt", "fixture")
    task = b.start("extract", str(archive), str(output / "result"))
    assert b.tick()["dispatched"]
    wait(lambda: len(list(journal.glob("*.intent"))) == 2)
    assert b.status(task["task_id"])["state"] == "succeeded"
    assert len(list(journal.glob("*.settled"))) == 2
    failed, _ = handoff("exit 9\n")
    wait(lambda: failed.with_suffix(".start").exists())
    unit = json.loads(failed.read_bytes())["unit"]
    wait(lambda: subprocess.run(["systemctl", "--user", "show", "-p", "ActiveState", "--value", unit],
                                capture_output=True, text=True).stdout.strip() == "inactive")
    assert failed.exists() and not failed.with_suffix(".settled").exists()
    # A fresh offline destination accepts the next authorized handoff
    # without importing a request, reservation, or old unit receipt.
    from unittest.mock import patch
    from gway_agent_ops.dispatch import timestamp
    from gway_agent_ops.restore_issue import initialize
    fresh = requests.parent.parent / "fresh-dispatch"
    fresh.mkdir(mode=0o700)
    before = timestamp()
    initialize(fresh)
    effect = fresh / "executed"
    launcher = fresh / "fixture"
    launcher.write_text(f"#!/bin/sh\nprintf x >> '{effect}'\n")
    launcher.chmod(0o700)
    with patch.object(n, "resolve", return_value={"labels": []}), \
            patch.object(n, "_launch_prerequisites", return_value=str(launcher)):
        assert n.submit("demo/repo#42", before, state_dir=fresh)["state"] == "discarded"
        after = timestamp()
        assert n.submit("demo/repo#42", after, state_dir=fresh)["state"] == "requested"
        wait(lambda: list((fresh / "requests/unit-effects").glob("*.settled")))
        assert n.submit("demo/repo#42", after, state_dir=fresh)["state"] == "already_requested"
        assert effect.read_bytes() == b"x"
    print("Fresh dispatch after cutoff executed exactly once")
    print("Real issue handoff, detached child, archive worker and failed unit verified")
except Exception:
    subprocess.run(["journalctl", "--user", "-u", "gway-agent-*", "-u", "gway-background-*", "-n", "35"])
    raise
