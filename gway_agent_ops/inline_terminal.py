#!/usr/bin/env python3
"""Experimental PTY relay. Not a replacement for agent terminal."""
import argparse
import fcntl
import json
import os
import pty
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import termios
import time
import tty
import uuid
from pathlib import Path

ROOT = Path(os.environ.get('XDG_RUNTIME_DIR', f'/tmp/inline-terminal-{os.getuid()}')) / 'inline-terminal-prototype'
NAME = re.compile(r'[A-Za-z0-9_-]{1,48}\Z')
MAX_BACKLOG = 1024 * 1024


def path_for(name):
    if not NAME.fullmatch(name):
        raise ValueError('invalid session name')
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = ROOT.lstat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077 or not ROOT.is_dir():
        raise ValueError('unsafe runtime directory')
    return ROOT / (name + '.sock')


def connect_request(path, payload):
    connection = socket.socket(socket.AF_UNIX)
    connection.settimeout(3)
    try:
        connection.connect(str(path))
        connection.sendall(json.dumps(payload).encode() + b'\n')
        reply = bytearray()
        while not reply.endswith(b'\n'):
            part = connection.recv(1)
            if not part:
                raise RuntimeError('broker disconnected')
            reply.extend(part)
        response = json.loads(reply)
        if not response.get('ok'):
            raise RuntimeError(response.get('error', 'broker error'))
        connection.settimeout(None)
        return connection, response
    except BaseException:
        connection.close()
        raise


def request(path, payload):
    connection, _ = connect_request(path, payload)
    return connection


def show_status():
    if not ROOT.exists():
        print('No inline sessions.')
        return
    sessions = sorted(path for path in ROOT.glob('*.sock') if NAME.fullmatch(path.stem))
    if not sessions:
        print('No inline sessions.')
        return
    print('SESSION\tATTACHMENTS\tMODE')
    for path in sessions:
        try:
            connection, response = connect_request(path_for(path.stem), {'action': 'status'})
            with connection:
                mode = 'exclusive' if response['exclusive'] else 'shared'
                print(f"{path.stem}\t{response['attachments']}\t{mode}")
        except (OSError, RuntimeError, ValueError, KeyError):
            print(f'{path.stem}\tunknown\tstatus unavailable')


def serve(path, command, rows, cols):
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(path))
    os.chmod(path, 0o600)
    listener.listen(8)
    pid, master = pty.fork()
    if pid == 0:
        termios.tcsetwinsize(sys.stdin.fileno(), (rows, cols))
        os.execvp(command[0], command)
    clients = {}
    exclusive = False
    backlog = bytearray()
    try:
        while True:
            ready, _, _ = select.select([listener, master, *clients], [], [], 1)
            controller = next(iter(clients), None)
            for client in list(clients):
                if client not in ready:
                    continue
                try:
                    data = client.recv(65536)
                except OSError:
                    data = b''
                if not data:
                    del clients[client]
                    client.close()
                elif client is controller:
                    os.write(master, data)
            if listener in ready:
                conn, _ = listener.accept()
                conn.settimeout(1)
                try:
                    data = b''
                    while not data.endswith(b'\n') and len(data) < 4096:
                        chunk = conn.recv(1)
                        if not chunk:
                            raise ValueError('incomplete request')
                        data += chunk
                    msg = json.loads(data)
                    action = msg.get('action')
                    if action == 'ping':
                        conn.sendall(b'{"ok":true}\n')
                        conn.close()
                    elif action == 'stop':
                        conn.sendall(b'{"ok":true}\n')
                        conn.close()
                        os.kill(pid, signal.SIGHUP)
                        break
                    elif action == 'status':
                        status = {'ok': True, 'attachments': len(clients),
                                  'exclusive': bool(clients) and exclusive}
                        conn.sendall(json.dumps(status).encode() + b'\n')
                        conn.close()
                    elif action == 'attach':
                        once = msg.get('once') is True
                        if clients and (exclusive or once):
                            conn.sendall(b'{"ok":false,"error":"session already attached"}\n')
                            conn.close()
                            continue
                        conn.sendall(b'{"ok":true}\n')
                        conn.sendall(backlog)
                        conn.settimeout(0.1)
                        if not clients:
                            exclusive = once
                        clients[conn] = msg.get('attachment')
                    elif action == 'resize':
                        if not clients or msg.get('attachment') != next(iter(clients.values())):
                            if not msg.get('no_reply'):
                                conn.sendall(b'{"ok":true}\n')
                            conn.close()
                            continue
                        rows, cols = int(msg['rows']), int(msg['cols'])
                        if not (1 <= rows <= 1000 and 1 <= cols <= 1000):
                            raise ValueError('invalid size')
                        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack('HHHH', rows, cols, 0, 0))
                        if not msg.get('no_reply'):
                            conn.sendall(b'{"ok":true}\n')
                        conn.close()
                    elif action == 'inject':
                        # Prototype only: caller is responsible for composer state.
                        text = msg['text']
                        if not isinstance(text, str) or len(text.encode()) > 1024:
                            raise ValueError('invalid input')
                        os.write(master, text.encode())
                        conn.sendall(b'{"ok":true}\n')
                        conn.close()
                    else:
                        raise ValueError('unknown action')
                except (ValueError, KeyError, OSError, json.JSONDecodeError):
                    try:
                        conn.sendall(b'{"ok":false,"error":"invalid request"}\n')
                    except OSError:
                        pass
                    conn.close()
            if master in ready:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    break
                if not data:
                    break
                backlog.extend(data)
                if len(backlog) > MAX_BACKLOG:
                    del backlog[:-MAX_BACKLOG]
                for client in list(clients):
                    try:
                        client.sendall(data)
                    except OSError:
                        del clients[client]
                        client.close()
            if os.waitpid(pid, os.WNOHANG)[0]:
                break
    finally:
        for client in clients:
            client.close()
        listener.close()
        os.close(master)
        path.unlink(missing_ok=True)


def attach(path, once=False):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError('attach requires a terminal')
    s = None
    attachment = uuid.uuid4().hex
    old = termios.tcgetattr(sys.stdin)
    def resize(*_):
        size = os.get_terminal_size(sys.stdin.fileno())
        if not size.lines or not size.columns:
            return
        try:
            payload = {
                'action': 'resize', 'attachment': attachment,
                'rows': size.lines, 'cols': size.columns,
                'no_reply': True,
            }
            # The broker may still be writing replay output to the attach
            # socket. Keep draining it while the resize request is queued.
            with socket.socket(socket.AF_UNIX) as connection:
                connection.settimeout(0.1)
                connection.connect(str(path))
                connection.sendall(json.dumps(payload).encode() + b'\n')
        except OSError:
            pass
    previous = signal.signal(signal.SIGWINCH, resize)
    try:
        tty.setraw(sys.stdin.fileno())
        s = request(path, {'action': 'attach', 'attachment': attachment, 'once': once})
        resize()
        while True:
            ready, _, _ = select.select([sys.stdin, s], [], [])
            if s in ready:
                data = s.recv(65536)
                if not data:
                    break
                os.write(sys.stdout.fileno(), data)
            if sys.stdin in ready:
                data = os.read(sys.stdin.fileno(), 65536)
                if not data:
                    break
                # Ctrl-] detaches. It is intentionally reserved by the prototype.
                if b'\x1d' in data:
                    before, _, _ = data.partition(b'\x1d')
                    if before:
                        s.sendall(before)
                    break
                s.sendall(data)
    finally:
        termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old)
        signal.signal(signal.SIGWINCH, previous)
        if s is not None:
            s.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    start = sub.add_parser('start')
    start.add_argument('name')
    start.add_argument('command', nargs=argparse.REMAINDER)
    sub.add_parser('status', help='list inline sessions and attachment counts')
    for action in ('attach', 'inject', 'stop'):
        p = sub.add_parser(action)
        p.add_argument('name')
        if action == 'attach':
            p.add_argument('--once', action='store_true', help='require exclusive attachment')
        elif action == 'inject':
            p.add_argument('text')
    args = parser.parse_args(argv)
    if args.action == 'status':
        show_status()
        return
    path = path_for(args.name)
    if args.action == 'start':
        if path.exists():
            raise RuntimeError('session socket already exists; inspect it before removal')
        command = args.command or ['codex', '--no-alt-screen']
        try:
            size = os.get_terminal_size(sys.stdin.fileno())
            rows, cols = size.lines or 24, size.columns or 80
        except OSError:
            rows, cols = 24, 80
        process = subprocess.Popen(
            [sys.executable, __file__, '_serve', args.name, str(rows), str(cols), *command],
            start_new_session=True, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(100):
            if process.poll() is not None:
                raise RuntimeError('broker failed to start (session may already exist)')
            try:
                request(path, {'action': 'ping'}).close()
                break
            except OSError:
                time.sleep(.02)
        else:
            raise RuntimeError('broker did not become ready')
        print(f'Broker started; attach with: agent terminal inline attach {args.name}')
    elif args.action == 'attach':
        attach(path, once=args.once)
    elif args.action == 'inject':
        request(path, {'action': 'inject', 'text': args.text}).close()
    else:
        request(path, {'action': 'stop'}).close()


if __name__ == '__main__':
    try:
        if len(sys.argv) >= 6 and sys.argv[1] == '_serve':
            serve(path_for(sys.argv[2]), sys.argv[5:], int(sys.argv[3]), int(sys.argv[4]))
        else:
            main()
    except (ValueError, OSError, RuntimeError) as exc:
        print('inline-terminal:', exc, file=sys.stderr)
        sys.exit(1)
