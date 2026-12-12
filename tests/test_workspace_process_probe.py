"""No privileged installation or live workspace mutation in CI."""
import importlib.util
import os
from pathlib import Path
import subprocess
from unittest.mock import Mock
import pytest
from gway_agent_ops import workspace_parking as p

spec = importlib.util.spec_from_file_location("process_probe", Path(__file__).resolve().parents[1] / "scripts/workspace_process_probe.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def test_nondumpable_process_requires_protected_scan(monkeypatch, tmp_path):
    monkeypatch.setattr(p, "_check_processes", Mock(side_effect=PermissionError()))
    protected = Mock()
    monkeypatch.setattr(p, "_protected_process_probe", protected)
    p.check_processes(tmp_path)
    protected.assert_called_once_with(tmp_path)
    protected.side_effect = ValueError("workspace_process_scan_unavailable")
    with pytest.raises(ValueError, match="scan_unavailable"):
        p.check_processes(tmp_path)
    protected.side_effect = ValueError("workspace_process_active")
    with pytest.raises(ValueError, match="process_active"):
        p.check_processes(tmp_path)


def test_probe_does_not_skip_live_process_with_missing_metadata(tmp_path):
    proc = tmp_path / "proc"
    proc.mkdir()
    pid = proc / "123"
    pid.mkdir()
    (pid / "status").write_text("Uid:\t1000\t1000\t1000\t1000\n")
    with pytest.raises(ValueError, match="evidence unavailable"):
        probe.scan(tmp_path / "workspace", 1000, proc)


@pytest.mark.parametrize("location", ["cwd", "fd/3"])
def test_probe_detects_workspace_cwd_and_open_descriptor(tmp_path, location):
    proc = tmp_path / "proc"
    (proc / "123/fd").mkdir(parents=True)
    pid = proc / "123"
    (pid / "status").write_text("Uid:\t1001\t1000\t1001\t1001\n")
    path = tmp_path / "workspace"
    path.mkdir()
    (pid / location).symlink_to(path / "file")
    assert probe.scan(path, 1000, proc) == "active"
    assert probe.scan(path, 2000, proc) == "clear"
    (pid / location).unlink()
    assert probe.scan(path, 1000, proc) == "clear"


def test_helper_protocol_fail_closed(monkeypatch, tmp_path):
    from types import SimpleNamespace
    import stat
    helper = Path("/usr/local/libexec/gway-agentops-workspace-probe")
    monkeypatch.setattr(p, "PROCESS_PROBE", helper)
    def fake_stat(path):
        return SimpleNamespace(st_uid=0, st_mode=(stat.S_IFREG if path==helper else stat.S_IFDIR)|0o755)
    monkeypatch.setattr(Path, "lstat", fake_stat)
    run = Mock(return_value=subprocess.CompletedProcess([],0,"clear\n",""))
    monkeypatch.setattr(p.subprocess, "run", run)
    p._protected_process_probe(tmp_path)
    assert run.call_args.args[0] == ["/usr/bin/sudo","-n",str(helper)]
    assert run.call_args.kwargs["input"] == str(tmp_path)+"\n"
    for rc, out in ((0,"active\n"),(0,"clear\nextra"),(1,"clear\n"),(0,"unavailable\n")):
        run.return_value = subprocess.CompletedProcess([],rc,out,"")
        with pytest.raises(ValueError):
            p._protected_process_probe(tmp_path)
    run.reset_mock()
    monkeypatch.setattr(Path, "lstat", lambda path:SimpleNamespace(st_uid=1000,st_mode=stat.S_IFREG|0o755))
    with pytest.raises(ValueError):
        p._protected_process_probe(tmp_path)
    run.assert_not_called()
