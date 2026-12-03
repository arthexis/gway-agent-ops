from unittest.mock import patch

import pytest

from gway_agent_ops import background, capacity, repository_leases as r
from gway_agent_ops import workspace_parking as p, external_lease_recovery as recovery
from gway_agent_ops.dispatch import _private_directory, admission, Busy, timestamp
from gway_agent_ops.workspace_access import writer
from test_workspace_parking import managed

REAL_CHECK_PROCESSES = p.check_processes

REPO = "arthexis/example"
REF = REPO + "#19"


def acquire(managed):
    _, path, root, _ = managed
    p.mark_created(path, REPO)
    _private_directory(root)
    background._atomic(root/"repository-leases-enabled.json",
                       {"schema":1,"mode":"local-only","admission_migrated":True})
    with patch("gway_reserve.core.time.monotonic_ns", return_value=0):
        row = r.manage("acquire", REPO, owner="remote", ttl=1, root=root)
    return row["reservation"]


def expired():
    return patch("gway_reserve.core.time.monotonic_ns", return_value=2*10**9)


def test_park_then_release_preserves_dirty_checkout(managed):
    _, path, root, git = managed
    token = acquire(managed)
    head = git("rev-parse", "HEAD")
    index = (path/".git/index").read_bytes()
    with expired():
        result = r.manage("reconcile", REPO, root=root)
    assert result["reconciled"] and not r.present(root, REF)
    archive = path.parent / result["workspace"]["archive"]
    assert not path.exists()
    assert (archive/"tracked").read_text() == "unstaged\n"
    assert (archive/"new").read_text() == "untracked\n"
    assert (archive/"ignored").read_text() == "ignored\n"
    assert (archive/".git/index").read_bytes() == index
    import subprocess
    assert subprocess.check_output(["git","-C",str(archive),"rev-parse","HEAD"],text=True).strip() == head
    inventory = r.manage("archives", root=root)
    assert inventory == [{"repository":REPO,"archive":archive.name,"state":"parked"}]
    assert token not in str(inventory)
    with admission(REF,timestamp(),state_dir=root):
        pass


def test_active_lock_and_wrong_checkout_block(managed):
    _, path, root, _ = managed
    token = acquire(managed)
    with patch("gway_reserve.core.time.monotonic_ns",return_value=0):
        with pytest.raises(ValueError,match="checkout_changed"):
            with writer(REPO,actor="remote",root=root,token=token):
                pytest.fail("unbound writer")
        with writer(REPO,actor="remote",root=root,token=token,checkout=path):
            with expired():
                assert r.manage("reconcile",REPO,root=root)["state"] == "locked"
    assert r.present(root,REF) and path.exists()


def test_crash_after_rename_retry_preserves_successor(managed,monkeypatch):
    _, path, root, _ = managed
    acquire(managed)
    atomic = background._atomic
    def fail(target,row):
        if row.get("phase") == "parked":
            raise OSError("synthetic crash")
        atomic(target,row)
    with expired():
        with monkeypatch.context() as mp:
            mp.setattr(background,"_atomic",fail)
            with pytest.raises(OSError):
                r.manage("reconcile",REPO,root=root)
        assert r.present(root,REF) and not path.exists()
        path.mkdir()
        (path/"successor").write_text("untouched")
        result = r.manage("reconcile",REPO,root=root)
    assert result["reconciled"] and not r.present(root,REF)
    assert (path/"successor").read_text() == "untouched"


def test_background_writer_blocks_recovery(managed):
    _, path, root, _ = managed
    acquire(managed)
    task = background._root()/("a"*32)
    task.mkdir(mode=0o700)
    background._atomic(task/"record.json",{"state":"queued","target":str(path/"out")})
    with expired():
        with pytest.raises(ValueError,match="background_active"):
            r.manage("reconcile",REPO,root=root)
        assert recovery.sweep(root)["unresolved"] == [REPO]
    assert r.present(root,REF) and path.exists()


def test_reboot_and_replaced_checkout_remain_fenced(managed):
    _, path, root, _ = managed
    acquire(managed)
    with expired(), patch("gway_reserve.core._boot",return_value="different"):
        assert r.manage("reconcile",REPO,root=root)["state"] == "reconcile_required"
    path.rename(path.with_name("original"))
    path.mkdir()
    with expired():
        with pytest.raises(ValueError,match="binding_changed"):
            r.manage("reconcile",REPO,root=root)
    assert r.present(root,REF) and path.exists()


def test_sweep_recovers_expired_binding(managed):
    _, path, root, _ = managed
    acquire(managed)
    with expired():
        assert recovery.sweep(root)["recovered"] == [REPO]
    assert not r.present(root,REF) and not path.exists()


def test_live_unwrapped_process_with_checkout_cwd_blocks_recovery(managed, monkeypatch):
    import subprocess
    import sys
    _, path, root, _ = managed
    acquire(managed)
    # No reservation wrapper: the actual Linux process/cwd guard must detect
    # a terminal process independently of the cooperative kernel lock.
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=path)
    try:
        monkeypatch.setattr(p, "check_processes", REAL_CHECK_PROCESSES)
        with expired():
            with pytest.raises((ValueError, OSError)):
                r.manage("reconcile", REPO, root=root)
        assert r.present(root, REF) and path.exists()
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_sweep_cursor_advances_past_unresolved_lease(managed):
    _, path, root, _ = managed
    acquire(managed)
    # A second, deliberately unbound lease must not block the bounded sweep.
    with patch("gway_reserve.core.time.monotonic_ns", return_value=0):
        r.manage("acquire", "arthexis/unbound", owner="remote", ttl=1, root=root)
    with expired():
        first = recovery.sweep(root, limit=1)
        second = recovery.sweep(root, limit=1)
    assert first["recovered"] + second["recovered"] == [REPO]
    assert first["unresolved"] + second["unresolved"] == ["arthexis/unbound"]
    assert not path.exists()
