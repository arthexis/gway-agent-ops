import os
import pty
import select
import subprocess
import sys
import time


def test_broker_input_injection_and_detached_replay(tmp_path):
    env = dict(os.environ, XDG_RUNTIME_DIR=str(tmp_path))
    base = [sys.executable, '-m', 'gway_agent_ops.cli', 'terminal', 'inline']
    def run(*args):
        return subprocess.run(base + list(args), env=env, check=True, capture_output=True, timeout=5)
    def attach():
        master, slave = pty.openpty()
        child = subprocess.Popen(base + ['attach', 'test'], env=env,
                                 stdin=slave, stdout=slave, stderr=slave)
        os.close(slave)
        time.sleep(.3)
        return master, child
    def read(master):
        assert select.select([master], [], [], 4)[0]
        return os.read(master, 4096)
    run('start', 'test', '/bin/cat')
    try:
        master, child = attach()
        os.write(master, b'hello\n')
        assert b'hello' in read(master)
        run('inject', 'test', 'injected\n')
        assert b'injected' in read(master)
        os.write(master, b'\x1d')
        assert child.wait(timeout=4) == 0
        os.close(master)
        run('inject', 'test', 'detached\n')
        time.sleep(.2)
        master, child = attach()
        assert b'detached' in read(master)
        os.write(master, b'\x1d')
        assert child.wait(timeout=4) == 0
        os.close(master)
    finally:
        run('stop', 'test')
