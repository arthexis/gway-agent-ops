from pathlib import Path
import subprocess

import pytest

from gway_agent_ops import coordination, workspace_access as a, capacity, nonblocking
from gway_agent_ops.dispatch import admission, Busy, timestamp
from gway_agent_ops.admission_status import status

REF = "arthexis/example#19"


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(coordination, "configured", lambda *a, **kw: None)
    return tmp_path / "state"


@pytest.mark.parametrize("actor", ["terminal", "remote"])
def test_external_writer_excludes_same_repository_not_inference_capacity(state, actor):
    with a.writer("arthexis/example", actor=actor, root=state):
        assert capacity.locked(capacity.repo_lock(state, REF))
        view = status(state_dir=state)
        assert view["active_count"] == 0 and view["available"]
        assert view["external_writers"][0]["actor"] == actor
        assert nonblocking._local_admission(state, REF, timestamp(), "direct-cli")["reason"] == "repository_active"
        with pytest.raises(Busy):
            with admission(REF, timestamp(), state_dir=state):
                pytest.fail("same repo")
        with pytest.raises(BlockingIOError):
            with a.writer("ARTHEXIS/EXAMPLE", actor="terminal", root=state):
                pytest.fail("same repo")
        with admission("arthexis/other#1", timestamp(), state_dir=state):
            assert status(state_dir=state)["active_count"] == 1
    assert not a.active(state)
    assert not capacity.locked(capacity.repo_lock(state, REF))


def test_unresolved_dispatch_refuses_external_writer(state):
    with admission(REF, timestamp(), state_dir=state):
        pass
    with pytest.raises(ValueError, match="dispatch_reserved"):
        with a.writer("arthexis/example", actor="remote", root=state):
            pytest.fail("unresolved")


def test_child_owns_lock_and_return_code_is_preserved(state, tmp_path, monkeypatch):
    import os, sys
    monkeypatch.setattr(a.workspace, "_validate", lambda *args: None)
    command = [sys.executable, "-c",
        "import os,sys,fcntl; fd=int(sys.argv[1]); os.fstat(fd); sys.exit(7)"]
    def runner(argv, **kw):
        fd, result_fd = kw["pass_fds"]
        assert fd != result_fd
        assert capacity.locked(capacity.repo_lock(state, REF))
        return subprocess.run([*argv, str(fd)], **kw)
    assert a.run("arthexis/example", command, actor="terminal",
                 cwd=tmp_path, root=state, runner=runner) == 7
    assert not a.active(state)


def test_orphan_writer_record_never_overwritten(state):
    with pytest.raises(RuntimeError,match="fixture interrupted"):
        with a.writer("arthexis/example",actor="terminal",root=state):
            raise RuntimeError("fixture interrupted")
    record=state/"workspace-writers"/(capacity.repo_lock(state,REF).stem+".json")
    assert record.is_file()
    original=record.read_bytes()
    assert not capacity.locked(capacity.repo_lock(state,REF))
    with pytest.raises(ValueError,match="workspace_writer_reconciliation_required"):
        with a.writer("arthexis/example",actor="remote",root=state):
            pytest.fail("orphan evidence overwritten")
    assert record.read_bytes()==original
    assert not capacity.locked(capacity.repo_lock(state,REF))
    assert nonblocking._local_admission(state,REF,timestamp(),"direct-cli")["reason"]=="repository_active"
    with pytest.raises(Busy,match="writer reconciliation"):
        with admission(REF,timestamp(),state_dir=state):
            pytest.fail("dispatch crossed retained writer fence")
    with admission("arthexis/other#1",timestamp(),state_dir=state):
        pass
    assert record.read_bytes()==original


def test_inherited_description_blocks_writer_receipt_retirement(state):
    import os
    inherited=None
    try:
        with pytest.raises(BlockingIOError):
            with a.writer("arthexis/example",actor="terminal",root=state) as fd:
                inherited=os.dup(fd)
        record=state/"workspace-writers"/(capacity.repo_lock(state,REF).stem+".json")
        original=record.read_bytes()
        assert capacity.locked(capacity.repo_lock(state,REF))
        os.close(inherited)
        inherited=None
        assert not capacity.locked(capacity.repo_lock(state,REF))
        with pytest.raises(ValueError,match="workspace_writer_reconciliation_required"):
            with a.writer("arthexis/example",actor="remote",root=state):
                pytest.fail("inherited writer evidence lost")
        assert record.read_bytes()==original
    finally:
        if inherited is not None:
            os.close(inherited)


def _checkout(tmp_path):
    path = tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/arthexis/example.git"],
                   cwd=path, check=True)
    return path


def _descendant(seconds):
    import sys
    program = f"import time, pathlib; time.sleep({seconds}); pathlib.Path('done').touch()"
    return [sys.executable, "-c",
            "import subprocess,sys; subprocess.Popen([sys.executable,'-c',sys.argv[1]], "
            "close_fds=True,start_new_session=True); open('launched','w').close()", program]


def test_real_adopted_writer_holds_lock_until_last_write(state, tmp_path):
    path = _checkout(tmp_path)
    def observe(argv, **kwargs):
        import time
        kwargs.pop("check")
        with subprocess.Popen(argv, **kwargs) as proc:
            time.sleep(.15)
            assert not (path / "done").exists()
            assert capacity.locked(capacity.repo_lock(state, REF))
            assert list((state / "workspace-writers").iterdir())
            proc.wait(timeout=6)
            return proc
    assert a.run("arthexis/example", _descendant(.6), actor="remote",
                 cwd=path, root=state, runner=observe) == 0
    assert (path / "done").exists()
    assert not list((state / "workspace-writers").iterdir())


@pytest.mark.parametrize("cancel", [False, True])
def test_timeout_or_cancel_preserves_intent(state, tmp_path, cancel):
    import time
    path = _checkout(tmp_path)
    def supervise(argv, **kwargs):
        if not cancel:
            return subprocess.run(argv, **kwargs)
        kwargs.pop("check")
        with subprocess.Popen(argv, **kwargs) as proc:
            limit = time.monotonic() + 4
            while not (path / "launched").exists() and time.monotonic() < limit:
                time.sleep(.01)
            assert (path / "launched").exists()
            proc.terminate()
            proc.wait(timeout=3)
            return proc
    with pytest.raises(RuntimeError, match="descendants_unconfirmed"):
        a.run("arthexis/example", _descendant(.6 if cancel else 5.7),
              actor="remote", cwd=path, root=state, runner=supervise)
    assert not (path / "done").exists()
    assert list((state / "workspace-writers").iterdir())
    limit = time.monotonic() + 3
    while not (path / "done").exists() and time.monotonic() < limit:
        time.sleep(.02)
    assert (path / "done").exists()
    assert list((state / "workspace-writers").iterdir())
    with pytest.raises(ValueError, match="reconciliation_required"):
        with a.writer("arthexis/example", actor="remote", root=state):
            pytest.fail("unsettled writer admitted")
