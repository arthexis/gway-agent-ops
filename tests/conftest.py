"""Isolate the documented pytest invocation before collecting AgentOps tests."""
import os
from pathlib import Path
import sys
import tempfile

from host_guard.guard import BLOCKED_COMMANDS, activate, redirect_system_defaults


def pytest_configure(config):
    old = dict(os.environ)
    real_home = Path.home()
    checkout = Path(__file__).resolve().parents[1]
    sandbox = tempfile.TemporaryDirectory(prefix="agentops-pytest-", dir="/tmp")
    root = Path(sandbox.name)
    for name in ("home", "config", "cache", "data", "state", "runtime", "codex", "bin"):
        (root / name).mkdir(mode=0o700)
    for name in BLOCKED_COMMANDS:
        helper = root / "bin" / name
        helper.write_text("#!/bin/sh\nexit 126\n")
        helper.chmod(0o700)

    def restore():
        os.environ.clear()
        os.environ.update(old)
        sandbox.cleanup()

    config.add_cleanup(restore)
    keep = {k: old[k] for k in ("LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ") if k in old}
    os.environ.clear()
    os.environ.update(keep, HOME=str(root / "home"), XDG_CONFIG_HOME=str(root / "config"),
                      XDG_CACHE_HOME=str(root / "cache"), XDG_DATA_HOME=str(root / "data"),
                      XDG_STATE_HOME=str(root / "state"), XDG_RUNTIME_DIR=str(root / "runtime"),
                      CODEX_HOME=str(root / "codex"), GH_CONFIG_DIR=str(root / "config" / "gh"),
                      PATH=os.pathsep.join((str(root / "bin"), str(Path(sys.executable).parent),
                                            "/usr/bin", "/bin")),
                      PYTHONPATH=os.pathsep.join((str(checkout / "tests" / "host_guard"), str(checkout))),
                      GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="file",
                      _AGENTOPS_TEST_ROOT=str(root), _AGENTOPS_TEST_OLD_HOME=str(real_home),
                      _AGENTOPS_TEST_CHECKOUT=str(checkout))
    config.add_cleanup(activate(root, real_home, checkout))
    config.add_cleanup(redirect_system_defaults(root))
