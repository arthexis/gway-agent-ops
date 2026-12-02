from pathlib import Path
from types import SimpleNamespace

import pytest

from gway_agent_ops import background, slow_mode, background_cli


def test_properties():
    assert slow_mode.resource_properties(50) == [
        "--property=CPUQuota=50%", "--property=CPUWeight=10", "--property=IOWeight=10"]
    assert "--property=Nice=19" in slow_mode.resource_properties(75, service=True)
    assert "--property=IOSchedulingClass=idle" in slow_mode.resource_properties(75, service=True)
    for bad in (0, 101, True, 25.5):
        with pytest.raises(ValueError):
            slow_mode.resource_properties(bad)


def test_actual_quota_required(tmp_path, capsys):
    membership = tmp_path / "membership"
    membership.write_text("0::/scope\n")
    root = tmp_path / "cgroup"
    scope = root / "scope"
    scope.mkdir(parents=True)
    (scope / "cpu.max").write_text("50000 100000\n")
    (scope / "cpu.weight").write_text("10\n")
    slow_mode.verify_cpu_limit(50, root=root, membership=membership)
    assert "io.weight unavailable" in capsys.readouterr().err
    for quota,weight in (("max 100000","10"),("75000 100000","10"),("50000 100000","100")):
        (scope/"cpu.max").write_text(quota)
        (scope/"cpu.weight").write_text(weight)
        with pytest.raises(RuntimeError, match="cpu_limit_unverified"):
            slow_mode.verify_cpu_limit(50, root=root, membership=membership)


def test_local_scope_respects_policy(monkeypatch):
    monkeypatch.setattr(background, "_config", lambda: {"policy":{"worker_cpu_percent":40}})
    monkeypatch.setattr(background, "_root", lambda: None)
    monkeypatch.setattr(background, "_pressure", lambda *args: None)
    monkeypatch.setattr(slow_mode, "systemd_user_environment", lambda: {"HOME":"/home/test"})
    seen = []
    def run(argv,env):
        seen.append(argv)
        return SimpleNamespace(returncode=7)
    monkeypatch.setattr(slow_mode.subprocess, "run", run)
    assert slow_mode.run_local(["echo","$HOME","a b"]) == 7
    assert "--property=CPUQuota=40%" in seen[0]
    assert "--scope" in seen[0]
    assert seen[0][-3:] == ["echo","$HOME","a b"]
    with pytest.raises(ValueError):
        slow_mode.run_local(["echo"],cpu_percent=50)
    assert len(seen)==1
    monkeypatch.setattr(background, "_pressure", lambda *args: "load")
    with pytest.raises(RuntimeError, match="resource_pressure:load"):
        slow_mode.run_local(["echo"])
    assert len(seen)==1


def test_cli_preserves_payload_arguments(monkeypatch):
    import argparse
    parser = argparse.ArgumentParser()
    background_cli.add_arguments(parser)
    args = parser.parse_args(["slow-run","--cpu-percent","35","--","echo","--hello","a b"])
    monkeypatch.setattr(slow_mode,"run_local",lambda argv,**kw: 0 if argv==["echo","--hello","a b"] and kw=={"cpu_percent":35,"wait_resources":0} else 1)
    assert background_cli.run(args)==0
