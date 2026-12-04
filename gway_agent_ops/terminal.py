"""Launch and target a named interactive Codex terminal through tmux."""
from __future__ import annotations

import argparse
import fcntl
import os
from pathlib import Path
import re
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


def main(argv=None):
    p = argparse.ArgumentParser(prog='agent terminal')
    sp = p.add_subparsers(dest='action', required=True)
    op = sp.add_parser('open', help='open or attach an interactive Codex terminal')
    op.add_argument('name')
    op.add_argument('--thread', help='resume this Codex thread UUID when creating a session')
    sp_send = sp.add_parser('send', help='send one slash command to a named terminal')
    sp.add_parser('active', help='show the most recently active attached terminal')
    sp_send.add_argument('name', nargs='?', help='session name; omit to use latest active')
    sp_send.add_argument('command')
    args = p.parse_args(argv)
    try:
        if args.action == 'active':
            print(latest_active())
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
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print('agent terminal: ' + str(exc), file=sys.stderr)
        return 1
