"""Launch and target a named interactive Codex terminal through tmux."""
from __future__ import annotations

import argparse
import fcntl
import os
from pathlib import Path
import re
import stat
import tempfile
import subprocess
import sys
import time
import uuid

SOCKET = 'gway-codex-terminal'
NAME = re.compile(r'[a-zA-Z0-9_-]{1,48}\Z')
SLASH = re.compile(r'/[a-zA-Z][a-zA-Z0-9_-]*(?: [a-zA-Z0-9_-]+)*\Z')
EMPTY = re.compile(r'^\s*›\s+Ask Codex to do anything\s*$', re.MULTILINE)


def tmux(*args, check=True):
    return subprocess.run(['tmux', '-L', SOCKET, *args], text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=check)


def target(name):
    if not NAME.fullmatch(name):
        raise ValueError('name must contain only letters, digits, underscores or hyphens')
    return '=' + name + ':0.0'


def latest_active():
    """Find the uniquely most recently active attached managed session."""
    result = tmux('list-clients', '-F', '#{client_session}\t#{client_activity}', check=False)
    if result.returncode:
        raise ValueError('no attached managed terminal')
    by_session = {}
    for line in result.stdout.splitlines():
        parts = line.split('\t')
        if len(parts) != 2 or not NAME.fullmatch(parts[0]) or not parts[1].isdigit():
            continue
        name, activity = parts[0], int(parts[1])
        by_session[name] = max(activity, by_session.get(name, 0))
    if not by_session:
        raise ValueError('no attached managed terminal')
    latest = max(by_session.values())
    names = sorted(name for name, activity in by_session.items() if activity == latest)
    if len(names) != 1:
        raise ValueError('multiple terminals share the latest activity time; specify a name')
    return names[0]


def send(name, command):
    pane = target(name)
    if not SLASH.fullmatch(command):
        raise ValueError('expected one slash command with simple arguments')
    runtime = Path(os.environ.get('XDG_RUNTIME_DIR', '/tmp'))
    lock = runtime / ('gway-codex-terminal-' + str(os.getuid()) + '-' + name + '.lock')
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'r+') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            info = tmux('display-message', '-p', '-t', pane, '#{pane_current_command}').stdout.strip()
            if info != 'codex':
                raise ValueError('target pane is not running Codex')
            screen = tmux('capture-pane', '-p', '-t', pane).stdout
            if re.search(r'^\s*[◦•]\s+Working\s*\(', screen, re.MULTILINE):
                raise ValueError('Codex is working; command was not sent')
            if not EMPTY.search(screen):
                raise ValueError('composer is not visibly empty; command was not sent')
            tmux('send-keys', '-t', pane, '-l', '--', command)
            time.sleep(.4)
            # Do not press Enter if the composer changed during typing.
            screen = tmux('capture-pane', '-p', '-t', pane).stdout
            if not re.search(r'^\s*›\s*' + re.escape(command) + r'\s*$', screen, re.MULTILINE):
                raise ValueError('composer changed; command was not submitted')
            tmux('send-keys', '-t', pane, 'Enter')
    except subprocess.CalledProcessError as exc:
        raise ValueError('tmux target unavailable') from exc


def start_voice(name, *, timeout=15):
    """Use Codex's native F8 voice binding without editing its composer."""
    pane = target(name)
    try:
        info = tmux('display-message', '-p', '-t', pane, '#{pane_current_command}').stdout.strip()
        if info != 'codex':
            raise ValueError('target pane is not running Codex')
        screen = tmux('capture-pane', '-p', '-t', pane).stdout
        panel = re.compile(r'^\s*voice\s+.*?/voice stop\s*$', re.MULTILINE)
        footer = '\n'.join(screen.splitlines()[-10:])
        if panel.search(footer):
            raise ValueError('voice is already active or starting')
        failures = screen.count('Voice conversation failed:')
        tmux('send-keys', '-t', pane, 'F8')
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            screen = tmux('capture-pane', '-p', '-t', pane).stdout
            footer = '\n'.join(screen.splitlines()[-10:])
            match = panel.search(footer)
            if match and 'listening' in match.group().lower():
                return
            if screen.count('Voice conversation failed:') > failures:
                raise ValueError('voice failed; inspect the target terminal')
            time.sleep(.2)
        raise ValueError('voice start not confirmed; inspect the target terminal')
    except subprocess.CalledProcessError as exc:
        raise ValueError('tmux target unavailable') from exc


def is_rpi_connect_shell(proc=Path('/proc')):
    """Confirm our parent is a shell directly spawned by rpi-connectd."""
    try:
        shell = os.getppid()
        comm = (proc / str(shell) / 'comm').read_text().strip()
        status = (proc / str(shell) / 'status').read_text()
        match = re.search(r'^PPid:\s*(\d+)\s*$', status, re.MULTILINE)
        if comm not in ('bash', 'sh') or not match:
            return False
        return (proc / match.group(1) / 'comm').read_text().strip() == 'rpi-connectd'
    except (OSError, ValueError):
        return False


RPI_BEGIN = '# BEGIN GWAY RPI CONNECT TERMINAL'
RPI_END = '# END GWAY RPI CONNECT TERMINAL'
RPI_PROFILE_BLOCK = """# BEGIN GWAY RPI CONNECT TERMINAL
case $- in
  *i*)
    if [ -t 0 ] && [ -z "${TMUX:-}" ] && [ "${GWAY_RPI_TERMINAL_SKIP:-0}" != 1 ] &&
       [ "$(ps -o comm= -p "$PPID" 2>/dev/null | tr -d ' ')" = rpi-connectd ] &&
       [ -x "$HOME/.local/bin/agent" ]; then
      "$HOME/.local/bin/agent" terminal rpi-auto || true
    fi
    ;;
esac
# END GWAY RPI CONNECT TERMINAL
"""


def install_rpi_profile(path):
    """Append a reversible, origin-gated profile block without replacing user content."""
    path = Path(path)
    if any((path.parent / name).exists() or (path.parent / name).is_symlink()
           for name in ('.bash_profile', '.bash_login')):
        raise ValueError('bash login profile takes precedence over .profile')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as f:
        info = os.fstat(f.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022 or info.st_size > 1024 * 1024):
            raise ValueError('unsafe shell profile')
        original = f.read()
    text = original.decode('utf-8')
    if RPI_BEGIN in text or RPI_END in text:
        if text.count(RPI_PROFILE_BLOCK) == 1:
            return None
        raise ValueError('existing profile block needs review')
    backup = path.with_name(path.name + '.gway-rpi-backup-' + uuid.uuid4().hex)
    backup_fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(backup_fd, 'wb') as f:
        f.write(original)
        f.flush()
        os.fsync(f.fileno())
    content = text + ('' if not text or text.endswith('\n') else '\n') + RPI_PROFILE_BLOCK
    fd, temp = tempfile.mkstemp(prefix='.gway-profile-', dir=path.parent)
    try:
        os.fchmod(fd, stat.S_IMODE(info.st_mode))
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp): os.unlink(temp)
    return backup


def main(argv=None):
    p = argparse.ArgumentParser(prog='agent terminal')
    sp = p.add_subparsers(dest='action', required=True)
    inline = sp.add_parser('inline', help='experimental inline PTY broker (separate from managed sessions)')
    inline.add_argument('arguments', nargs=argparse.REMAINDER)
    op = sp.add_parser('open', help='open or attach an interactive Codex terminal')
    op.add_argument('name')
    op.add_argument('--thread', help='resume this Codex thread UUID when creating a session')
    sp_send = sp.add_parser('send', help='send one slash command to a named terminal')
    sp.add_parser('active', help='show the most recently active attached terminal')
    sp.add_parser('rpi-auto', help='open the configured session only in an RPi Connect login shell')
    sp.add_parser('rpi-install', help='enable RPi Connect login startup for the managed terminal')
    voice = sp.add_parser('voice', help='start voice using the native F8 key')
    voice.add_argument('name', nargs='?', help='session name; omit to use latest active')
    sp_send.add_argument('name', nargs='?', help='session name; omit to use latest active')
    sp_send.add_argument('command')
    args = p.parse_args(argv)
    try:
        if args.action == 'inline':
            from . import inline_terminal
            inline_terminal.main(args.arguments)
            return 0
        if args.action == 'rpi-install':
            backup = install_rpi_profile(Path.home() / '.profile')
            print('RPi Connect login startup already configured.' if backup is None else f'RPi Connect login startup configured; backup: {backup}')
            return 0
        if args.action == 'rpi-auto':
            if (not sys.stdin.isatty() or not sys.stdout.isatty() or os.environ.get('TMUX')
                    or os.environ.get('GWAY_RPI_TERMINAL_SKIP') == '1' or not is_rpi_connect_shell()):
                return 0
            return main(['open', os.environ.get('GWAY_RPI_TERMINAL_NAME', 'desk')])
        if args.action == 'active':
            print(latest_active())
            return 0
        if args.action == 'voice':
            name = args.name or latest_active()
            start_voice(name)
            print(f'Voice listening in {name}.')
            return 0
        if args.action == 'send':
            name = args.name or latest_active()
            send(name, args.command)
            print(f'Command submitted to {name}; resulting behavior is not yet verified.')
            return 0
        target(args.name)
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise ValueError('open requires an interactive terminal')
        if args.thread:
            uuid.UUID(args.thread)
        exists = tmux('has-session', '-t', '=' + args.name, check=False).returncode == 0
        if not exists:
            cmd = ['codex'] + (['resume', args.thread] if args.thread else [])
            tmux('new-session', '-d', '-s', args.name, *cmd)
        elif args.thread:
            raise ValueError('session already exists; cannot verify requested thread')
        attach_env = os.environ.copy()
        attach_env.pop('TMUX', None)
        return subprocess.call(['tmux', '-L', SOCKET, 'attach-session', '-t', '=' + args.name], env=attach_env)
    except (ValueError, OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print('agent terminal: ' + str(exc), file=sys.stderr)
        return 1
