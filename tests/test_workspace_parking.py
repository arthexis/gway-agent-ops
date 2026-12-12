import subprocess

import pytest

from gway_agent_ops import background as b, workspace_parking as p
from gway_agent_ops import coordination, observation, nonblocking
from gway_agent_ops.dispatch import admission, timestamp
from gway_agent_ops.reporting import _key
from test_stale_recovery import ABSENT

REF = "arthexis/example#19"
AT = "2026-10-13T01:00:00.000000Z"


@pytest.fixture
def managed(tmp_path, monkeypatch):
    base = tmp_path / "workspaces"
    base.mkdir(mode=0o700)
    path = base / "arthexis" / "example"
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    def git(*args):
        return subprocess.run(["git", "-C", str(path), *args], check=True,
                              capture_output=True, text=True).stdout.strip()
    git("remote", "add", "origin", "https://github.com/arthexis/example.git")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (path / ".gitignore").write_text("ignored\n")
    (path / "tracked").write_text("initial\n")
    git("add", ".")
    git("commit", "-qm", "initial")
    (path / "tracked").write_text("staged\n")
    git("add", "tracked")
    (path / "tracked").write_text("unstaged\n")
    (path / "new").write_text("untracked\n")
    (path / "ignored").write_text("ignored\n")
    state = tmp_path / "state"
    monkeypatch.setattr(p, "_configured_root", lambda: base)
    monkeypatch.setattr(p, "check_processes", lambda path: None)
    monkeypatch.setattr(b, "STATE", tmp_path / "background")
    monkeypatch.setattr(coordination, "configured", lambda *a, **kw: None)
    return base, path, state, git


def bind(managed):
    base, path, state, git = managed
    p.mark_created(path, "arthexis/example")
    assert p.bind(REF, AT, checkout=path, initial=p.snapshot(path, "arthexis/example"), root=state)
    return p.binding(REF, AT, state)


def test_preserve_complete_git_checkout_and_idempotent_retry(managed):
    _, path, state, git = managed
    bind(managed)
    head = git("rev-parse", "HEAD")
    index = (path / ".git/index").read_bytes()
    result = p.park(REF, AT, root=state)
    archive = path.parent / result["archive"]
    assert not path.exists()
    assert (archive / "tracked").read_text() == "unstaged\n"
    assert (archive / "new").read_text() == "untracked\n"
    assert (archive / "ignored").read_text() == "ignored\n"
    assert (archive / ".git/index").read_bytes() == index
    assert subprocess.check_output(["git", "-C", str(archive), "rev-parse", "HEAD"], text=True).strip() == head
    path.mkdir()
    (path / "successor").write_text("untouched")
    assert p.park(REF, AT, root=state) == result
    assert (path / "successor").read_text() == "untouched"


def test_legacy_and_replaced_checkout_not_parked(managed):
    _, path, state, git = managed
    assert not p.bind(REF, AT, checkout=path, initial=p.snapshot(path, "arthexis/example"), root=state)
    with pytest.raises(ValueError, match="provenance_missing"):
        p.park(REF, AT, root=state)
    assert path.exists()
    bind(managed)
    path.rename(path.with_name("original"))
    path.mkdir()
    with pytest.raises(ValueError, match="binding_changed"):
        p.park(REF, AT, root=state)
    assert path.exists() and path.with_name("original").exists()


def test_background_writer_blocks_before_rename(managed):
    _, path, state, git = managed
    bind(managed)
    task = b._root() / ("a"*32)
    task.mkdir(mode=0o700)
    b._atomic(task / "record.json", {"state": "queued", "target": str(path / "target")})
    with pytest.raises(ValueError, match="background_active"):
        p.park(REF, AT, root=state)
    assert path.exists()


def test_crash_after_rename_recovers_by_inode(managed, monkeypatch):
    _, path, state, git = managed
    bind(managed)
    original = b._atomic
    def fail(path, row):
        if row.get("phase") == "parked":
            raise OSError("simulated crash")
        original(path, row)
    with monkeypatch.context() as mp:
        mp.setattr(b, "_atomic", fail)
        with pytest.raises(OSError):
            p.park(REF, AT, root=state)
    assert not path.exists()
    result = p.park(REF, AT, root=state)
    assert (path.parent / result["archive"] / "new").exists()


def test_stale_release_preserves_before_terminal(managed, monkeypatch):
    _, path, state, git = managed
    with admission(REF, AT, state_dir=state):
        bind(managed)
    b._atomic(state / "requests" / (_key(REF, AT)+".json"),
              {"issue": REF, "at": AT, "state": "requested"})
    monkeypatch.setattr("gway_agent_ops.stale_recovery.systemd_user_environment", lambda: {})
    def runner(argv, **kw):
        assert argv[2] == "show"
        return subprocess.CompletedProcess(argv, 0, ABSENT, "")
    result = nonblocking.release(REF, AT, state_dir=state, runner=runner, automatic_absent=True)
    assert result["workspace"]["state"] == "workspace_parked"
    assert observation.observe(REF, AT, state_dir=state)["state"] == "released"
    assert not path.exists()


def test_failed_park_retains_accepted_reservation(managed, monkeypatch):
    _, path, state, git = managed
    with admission(REF, AT, state_dir=state):
        bind(managed)
    b._atomic(state / "requests" / (_key(REF, AT)+".json"),
              {"issue": REF, "at": AT, "state": "requested"})
    monkeypatch.setattr("gway_agent_ops.stale_recovery.systemd_user_environment", lambda: {})
    monkeypatch.setattr(p, "check_processes", lambda path: (_ for _ in ()).throw(ValueError("writer")))
    def runner(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, ABSENT, "")
    with pytest.raises(ValueError, match="writer"):
        nonblocking.release(REF, AT, state_dir=state, runner=runner, automatic_absent=True)
    assert observation.observe(REF, AT, state_dir=state)["state"] == "accepted"
    assert path.exists()


def test_enroll_idle_existing_checkout_for_future_dispatches(managed):
    from gway_agent_ops.workspace_access import writer
    _, path, state, _ = managed
    assert p.binding(REF, AT, state) is None
    assert p.enroll("arthexis/example", root=state)["state"] == "enrolled"
    assert p.enroll("arthexis/example", root=state)["state"] == "enrolled"
    assert p.binding(REF, AT, state) is None
    initial = p.snapshot(path, "arthexis/example")
    assert initial["provenance"]["origin"] == "enrolled"
    with writer("arthexis/example", actor="remote", root=state):
        with pytest.raises(BlockingIOError):
            p.enroll("arthexis/example", root=state)


def test_unreadable_same_uid_process_is_not_inactivity(monkeypatch, tmp_path):
    from pathlib import Path
    from types import SimpleNamespace
    import os
    proc = Path("/proc/123")
    original_iterdir = Path.iterdir
    original_stat = Path.stat

    def iterdir(path):
        if path == Path("/proc"):
            return iter([proc])
        if path == proc / "fd":
            raise PermissionError("private process detail")
        return original_iterdir(path)

    def stat_path(path, *args, **kwargs):
        if path == proc:
            return SimpleNamespace(st_uid=os.getuid())
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    monkeypatch.setattr(Path, "stat", stat_path)
    with pytest.raises(ValueError, match="^workspace_process_scan_unavailable$"):
        p.check_processes(tmp_path)
