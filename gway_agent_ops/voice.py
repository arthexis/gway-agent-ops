"""Toggle Codex's own voice conversation in a dedicated local tmux session."""
from __future__ import annotations

import argparse
import fcntl
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

SOCKET = 'gway-agent-voice'
SESSION = 'voice'
LANGUAGE_INSTRUCTIONS = {
    'es': 'Respond exclusively in Spanish. Only act on spoken requests made in Spanish; ignore requests spoken in other languages. If the language is unclear, ask for clarification in Spanish. Do not translate this instruction into operating system commands.',
    'en': 'Respond exclusively in English. Only act on spoken requests made in English; ignore requests spoken in other languages. If the language is unclear, ask for clarification in English. Do not translate this instruction into operating system commands.',
}
LISTENING = re.compile(r'^\s*voice\s+.*?listening.*?/voice stop\s*$', re.MULTILINE)
VOICE_PANEL = re.compile(r'^\s*voice\s+.*?/voice stop\s*$', re.MULTILINE)
EMPTY_COMPOSER = re.compile(r'^\s*›\s+Ask Codex to do anything\s*$', re.MULTILINE)


class VoiceError(Exception):
    pass


def tmux(*args, check=True):
    env = os.environ.copy()
    for name in ('CODEX_CI', 'CODEX_SESSION_ID', 'CODEX_TOOL_CALL_ID',
                 'CODEX_THREAD_ID', 'CODEX_VERSION'):
        env.pop(name, None)
    result = subprocess.run(['tmux', '-L', SOCKET, *args], text=True, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and result.returncode:
        raise VoiceError('tmux no pudo controlar la sesión de voz')
    return result


def exists():
    return tmux('has-session', '-t', '='+SESSION, check=False).returncode == 0


def pane():
    command = tmux('display-message', '-p', '-t', SESSION+':0.0', '#{pane_current_command}').stdout.strip()
    if command != 'codex':
        raise VoiceError('la terminal de voz no está ejecutando Codex')
    from .voice_runtime import runtime_binary
    pid = tmux('display-message', '-p', '-t', SESSION+':0.0', '#{pane_pid}').stdout.strip()
    try:
        executable = (Path('/proc') / pid / 'exe').resolve(strict=True)
    except OSError as exc:
        raise VoiceError('no se pudo comprobar el proceso de voz') from exc
    if executable != runtime_binary().resolve():
        raise VoiceError('la sesión existente no usa el runtime corregido')
    return tmux('capture-pane', '-p', '-t', SESSION+':0.0').stdout


def wait_until(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            current = pane()
        except VoiceError:
            time.sleep(.2)
            continue
        if predicate(current): return current
        time.sleep(.2)
    raise VoiceError('Codex no confirmó el cambio de voz; revise la terminal')


def ready(text):
    return bool(EMPTY_COMPOSER.search(text)) and 'Waiting for startup' not in text


def send_voice():
    current = pane()
    if not EMPTY_COMPOSER.search(current):
        raise VoiceError('el editor de Codex no está vacío; no se envió /voice')
    tmux('send-keys', '-t', SESSION+':0.0', '-l', '/voice')
    # Separate typing and Enter so the TUI does not interpret the input as paste.
    time.sleep(.4)
    tmux('send-keys', '-t', SESSION+':0.0', 'Enter')


def main(argv=None):
    global SESSION
    parser = argparse.ArgumentParser(prog='agent voice', description='Controlar la voz integrada de Codex')
    parser.add_argument('action', choices=('setup', 'start', 'stop', 'toggle', 'status'))
    parser.add_argument('--thread', help='UUID de una sesión Codex que se desea reanudar')
    parser.add_argument('--language', choices=('es', 'en'), help='Contexto de idioma asociado a la tarjeta')
    parser.add_argument('--refresh', action='store_true', help='Actualizar un runtime instalado; solo con setup')
    args = parser.parse_args(argv)
    SESSION = 'voice-' + args.language if args.language else 'voice'
    if args.thread:
        try: args.thread = str(uuid.UUID(args.thread))
        except ValueError: parser.error('--thread requiere un UUID')
    if args.refresh and args.action != 'setup':
        parser.error('--refresh solo se usa con setup')
    if args.action == 'setup':
        try:
            from .voice_runtime import setup
            print('Runtime de voz listo:', setup(refresh=args.refresh))
            return 0
        except Exception as exc:
            print('agent voice:', exc, file=sys.stderr)
            return 1
    if not shutil.which('tmux') or not shutil.which('codex'):
        print('agent voice: se requieren tmux y codex', file=sys.stderr); return 1
    runtime = Path(os.environ.get('XDG_RUNTIME_DIR', f'/tmp/gway-voice-{os.getuid()}'))
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (runtime / 'gway-agent-voice.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            active = exists()
            if args.action == 'status':
                if not active: print('inactive'); return 0
                current = pane()
                if VOICE_PANEL.search(current):
                    print('listening' if LISTENING.search(current) else 'connecting')
                else:
                    events = re.findall(r'Voice conversation (started|ended|failed)|(?P<connect>Failed to connect voice mode)', current)
                    print('failed' if events and (events[-1][0] == 'failed' or events[-1][1]) else 'stopped')
                return 0
            if not active:
                if args.action == 'stop':
                    print('La voz ya está detenida.'); return 0
                thread = args.thread or os.environ.get('CODEX_THREAD_ID')
                from .voice_runtime import runtime_binary
                command = [str(runtime_binary()), '--no-daemon']
                if args.language:
                    import json
                    command += ['-c', 'developer_instructions=' + json.dumps(LANGUAGE_INSTRUCTIONS[args.language])]
                if thread:
                    command += ['resume', thread]
                tmux('new-session', '-d', '-c', str(Path.home()), '-s', SESSION, '-x', '120', '-y', '35', *command)
                wait_until(ready, 45)
            elif args.thread:
                raise VoiceError('la sesión ya existe; --thread solo se acepta al crearla')
            is_listening = bool(VOICE_PANEL.search(pane()))
            if not is_listening and args.action in ('start', 'toggle'):
                for other in ('voice', 'voice-es', 'voice-en'):
                    if other == SESSION or tmux('has-session', '-t', '='+other, check=False).returncode:
                        continue
                    other_pane = tmux('capture-pane', '-p', '-t', other+':0.0').stdout
                    if VOICE_PANEL.search(other_pane):
                        raise VoiceError('otra sesión de voz está activa; deténgala primero')
            if (args.action == 'start' and is_listening) or (args.action == 'stop' and not is_listening):
                print('La voz ya está ' + ('activa.' if is_listening else 'detenida.')); return 0
            send_voice()
            if is_listening:
                wait_until(lambda text: not VOICE_PANEL.search(text), 30)
            else:
                wait_until(lambda text: bool(LISTENING.search(text)), 30)
                time.sleep(3)
                if not LISTENING.search(pane()):
                    raise VoiceError('la sesión de audio se detuvo después de conectar')
            print('Voz detenida.' if is_listening else 'Voz iniciada; Codex puede responder mientras escucha.')
            print('Terminal: tmux -L gway-agent-voice attach -t ' + SESSION)
            return 0
        except (VoiceError, OSError, RuntimeError) as exc:
            print('agent voice:', exc, file=sys.stderr); return 1
