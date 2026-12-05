"""Exercise login-origin filtering without a real RPi Connect session."""
import os
import pty
import subprocess
import sys
from pathlib import Path

from gway_agent_ops.terminal import RPI_PROFILE_BLOCK


def invoke(tmp_path, parent_name):
    home = tmp_path / parent_name
    binary = home / '.local/bin/agent'
    binary.parent.mkdir(parents=True)
    marker = home / 'called'
    binary.write_text('#!/bin/sh\nprintf invoked > "$HOME/called"\n')
    binary.chmod(0o755)
    profile = home / 'profile-test'
    profile.write_text(RPI_PROFILE_BLOCK)
    script = '''import ctypes, os, subprocess, sys
ctypes.CDLL(None).prctl(15, sys.argv[1].encode(), 0, 0, 0)
subprocess.run(['bash', '--noprofile', '--norc', '-ic', '. "$1"', 'bash', sys.argv[2]], check=True)
'''
    master, slave = pty.openpty()
    try:
        result = subprocess.run([sys.executable, '-c', script, parent_name, str(profile)],
                                stdin=slave, stdout=slave, stderr=slave,
                                env={**os.environ, 'HOME':str(home), 'TMUX':'', 'TERM':'xterm'},
                                timeout=5, check=False)
    finally:
        os.close(slave)
        os.close(master)
    assert result.returncode == 0
    return marker.exists()


def test_profile_only_auto_launches_for_rpi_connect(tmp_path):
    assert invoke(tmp_path, 'rpi-connectd')
    assert not invoke(tmp_path, 'sshd')
