import os
import pty
import select
import socket
import subprocess
import sys
import termios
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


def test_child_has_terminal_size_before_first_attach(tmp_path):
    env = dict(os.environ, XDG_RUNTIME_DIR=str(tmp_path))
    base = [sys.executable, '-m', 'gway_agent_ops.cli', 'terminal', 'inline']
    size_file = tmp_path / 'initial-size'
    probe = '''
import os
import pathlib
import sys
import time

output = pathlib.Path(sys.argv[1])
pending = output.with_suffix('.pending')
pending.write_text(str(tuple(os.get_terminal_size())))
pending.replace(output)
time.sleep(10)
'''
    master, slave = pty.openpty()
    try:
        termios.tcsetwinsize(slave, (37, 113))
        subprocess.run(
            base + ['start', 'test', sys.executable, '-c', probe, str(size_file)],
            stdin=slave, env=env, check=True, capture_output=True, timeout=5,
        )
        deadline = time.monotonic() + 4
        while not size_file.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        assert size_file.read_text() == '(113, 37)'
    finally:
        os.close(master)
        os.close(slave)
        subprocess.run(base + ['stop', 'test'], env=env, capture_output=True, timeout=5)


def test_attach_stays_connected_after_large_replay(tmp_path):
    env = dict(os.environ, XDG_RUNTIME_DIR=str(tmp_path))
    base = [sys.executable, '-m', 'gway_agent_ops.cli', 'terminal', 'inline']
    ready = tmp_path / 'output-written'
    marker = b'end-of-replay'
    probe = (
        'import pathlib, sys, time; '
        'sys.stdout.buffer.write(b"x" * (768 * 1024) + b"end-of-replay"); '
        'sys.stdout.buffer.flush(); '
        'pathlib.Path(sys.argv[1]).touch(); '
        'time.sleep(30)'
    )
    subprocess.run(base + ['start', 'test', sys.executable, '-c', probe, str(ready)],
                   env=env, check=True, capture_output=True, timeout=5)
    try:
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        assert ready.exists()

        master, slave = pty.openpty()
        try:
            termios.tcsetwinsize(slave, (37, 113))
            with subprocess.Popen(base + ['attach', 'test'], env=env,
                                  stdin=slave, stdout=slave, stderr=slave) as child:
                try:
                    deadline = time.monotonic() + 5
                    output = bytearray()
                    while marker not in output and time.monotonic() < deadline:
                        if select.select([master], [], [], .1)[0]:
                            output.extend(os.read(master, 65536))
                        if child.poll() is not None:
                            break
                    assert marker in output
                    assert child.poll() is None
                    os.write(master, b'\x1d')
                    assert child.wait(timeout=5) == 0
                finally:
                    if child.poll() is None:
                        child.kill()
        finally:
            os.close(master)
            os.close(slave)
    finally:
        subprocess.run(base + ['stop', 'test'], env=env, check=True,
                       capture_output=True, timeout=5)


def test_inline_mirrors_output_and_promotes_viewer(tmp_path):
    from gway_agent_ops.inline_terminal import request

    env = dict(os.environ, XDG_RUNTIME_DIR=str(tmp_path))
    base = [sys.executable, '-m', 'gway_agent_ops.cli', 'terminal', 'inline']
    path = tmp_path / 'inline-terminal-prototype' / 'test.sock'

    def receive(client, expected):
        client.settimeout(4)
        data = b''
        while expected not in data:
            chunk = client.recv(4096)
            assert chunk
            data += chunk
        return data

    subprocess.run(base + ['start', 'test', '/bin/cat'], env=env,
                   check=True, capture_output=True, timeout=5)
    try:
        with request(path, {'action': 'attach', 'attachment': 'first'}) as first:
            first.sendall(b'initial output\n')
            receive(first, b'initial output')
            with request(path, {'action': 'attach', 'attachment': 'second'}) as second:
                receive(second, b'initial output')
                second.sendall(b'viewer input\n')
                first.sendall(b'live output\n')
                receive(first, b'live output')
                assert b'viewer input' not in receive(second, b'live output')
                request(path, {'action': 'inject', 'text': 'injected output\n'}).close()
                receive(first, b'injected output')
                receive(second, b'injected output')
                first.shutdown(socket.SHUT_WR)
                while first.recv(4096):
                    pass
                second.sendall(b'promoted output\n')
                receive(second, b'promoted output')
    finally:
        subprocess.run(base + ['stop', 'test'], env=env, check=True,
                       capture_output=True, timeout=5)


def test_exclusive_attachment_and_status(tmp_path):
    import pytest

    from gway_agent_ops.inline_terminal import request

    env = dict(os.environ, XDG_RUNTIME_DIR=str(tmp_path))
    base = [sys.executable, '-m', 'gway_agent_ops.cli', 'terminal', 'inline']
    path = tmp_path / 'inline-terminal-prototype' / 'test.sock'

    def run(*args):
        return subprocess.run(base + list(args), env=env, check=True,
                              capture_output=True, timeout=5).stdout

    assert run('status') == b'No inline sessions.\n'
    run('start', 'test', '/bin/cat')
    try:
        assert b'test\t0\tshared' in run('status')
        with request(path, {'action': 'attach', 'attachment': 'first', 'once': True}):
            assert b'test\t1\texclusive' in run('status')
            with pytest.raises(RuntimeError, match='already attached'):
                request(path, {'action': 'attach', 'attachment': 'second'})
        with request(path, {'action': 'attach', 'attachment': 'shared'}):
            assert b'test\t1\tshared' in run('status')
            with pytest.raises(RuntimeError, match='already attached'):
                request(path, {'action': 'attach', 'attachment': 'exclusive', 'once': True})
    finally:
        run('stop', 'test')
