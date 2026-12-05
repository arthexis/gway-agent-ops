"""Run the documented entrypoint against a synthetic configured operator home."""
from pathlib import Path
import os
import subprocess
import sys


def test_pytest_ignores_ambient_opt_in_and_credentials(tmp_path):
    checkout = Path(__file__).resolve().parents[1]
    home = tmp_path / "configured-home"
    config = home / ".config" / "gway-agent-ops"
    config.mkdir(parents=True)
    for name, contents in (("lcd-notifications.enabled", "enabled"),
                           ("activity-feed.enabled", "enabled"),
                           ("activity-feed.repositories", "arthexis/example\n")):
        path = config / name
        path.write_text(contents)
        path.chmod(0o600)
    binary = home / ".local" / "bin"
    binary.mkdir(parents=True)
    marker = tmp_path / "unexpected-host-operation"
    for name in ("lcd", "sound", "gh", "codex", "gway-remote"):
        path = binary / name
        path.write_text(f"#!/bin/sh\nprintf attempted > '{marker}'\nexit 1\n")
        path.chmod(0o700)
    seed = home / "seed"
    seed.mkdir(mode=0o700)
    (seed / "auth.json").write_text('{"fixture":true}')
    env = {k: v for k, v in os.environ.items() if not k.startswith("_AGENTOPS_TEST_")}
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"),
               PATH=os.pathsep.join((str(binary), os.defpath)),
               PYTHONPATH=str(checkout), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
               GWAY_AGENTOPS_LCD_NOTIFICATIONS="1", GWAY_AGENTOPS_ACTIVITY_FEED="1",
               GWAY_AGENT_SEED_CODEX_HOME=str(seed), GH_TOKEN="fixture-not-a-secret")
    run = subprocess.run([sys.executable, "-m", "pytest", "-q",
                          str(checkout / "tests" / "host_guard" / "probe_suite.py")],
                         cwd=checkout, env=env, text=True, capture_output=True, timeout=30)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "1 passed" in run.stdout
    assert not marker.exists()
    assert not (home / ".local" / "share" / "gway-agent-ops").exists()
    assert (seed / "auth.json").read_text() == '{"fixture":true}'
