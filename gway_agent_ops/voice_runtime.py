"""Build a private Codex voice runtime with a scoped ALSA Pulse fix."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import urllib.request
import uuid

SOURCE_BASE = 'https://raw.githubusercontent.com/alsa-project/alsa-plugins/v1.2.7.1/pulse/'
SOURCE_HASHES = {
    'pcm_pulse.c': 'b3b965a7e4f62f5c56298617984bf999eb83110242fc40b3653437ef56e286b9',
    'pulse.c': '2072bf67c3ced88c78ab813f70126493b475b9b02ee9d5789ad476e57c0b9d5e',
    'pulse.h': 'd2817d6e6a9a85c21859b9395ff2c00f1fe1dec4d21c66e2cef248875617de6d',
}


class RuntimeError_(RuntimeError):
    pass


def data_root():
    return Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local/share')) / 'gway-agent-ops' / 'voice-runtime'


def source_package():
    binary = shutil.which('codex')
    if not binary:
        raise RuntimeError_('codex no está disponible')
    binary = Path(binary).resolve()
    root = binary.parent.parent
    host = root / 'codex-resources/voice/bin/codex-voice-host'
    if binary.name != 'codex' or binary.parent.name != 'bin' or not host.is_file():
        raise RuntimeError_('no se encontró el paquete standalone de voz de Codex')
    return root


def alsa_package_version():
    result = subprocess.run(['dpkg-query', '-W', '-f=${Version}', 'libasound2-plugins'],
                            capture_output=True, text=True)
    if result.returncode or not result.stdout.strip().startswith('1.2.7.1-'):
        raise RuntimeError_('la versión instalada de ALSA no coincide con la corrección probada')
    return result.stdout.strip()


def fingerprint(root):
    return {str(p.relative_to(root)): [p.stat().st_size, p.stat().st_mtime_ns]
            for p in (root / 'bin/codex', root / 'codex-resources/voice/bin/codex-voice-host')}


def runtime_binary():
    root = data_root()
    try:
        metadata = json.loads((root / 'manifest.json').read_text())
        source = source_package()
        if (metadata['source'] != str(source) or metadata['fingerprint'] != fingerprint(source)
                or metadata['alsa_package'] != alsa_package_version()):
            raise RuntimeError_('Codex cambió; actualice el runtime con agent voice setup --refresh')
        binary = root / 'package/bin/codex'
        if not binary.is_file() or not (root / 'modules/libasound_module_pcm_pulse.so').is_file():
            raise RuntimeError_('el runtime de voz está incompleto')
        return binary
    except (OSError, ValueError, KeyError) as exc:
        raise RuntimeError_('prepare el runtime con agent voice setup') from exc


def setup(*, refresh=False):
    root = data_root()
    if root.exists() and not refresh:
        runtime_binary()
        return root
    if root.exists() and refresh:
        sessions = subprocess.run(['tmux', '-L', 'gway-agent-voice', 'list-sessions'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if sessions.returncode == 0:
            raise RuntimeError_('cierre las sesiones tmux de voz antes de actualizar el runtime')
    package = source_package()
    alsa_version = alsa_package_version()
    module_dir = Path('/usr/lib/aarch64-linux-gnu/alsa-lib')
    if not module_dir.is_dir():
        raise RuntimeError_('no se encontró el directorio ALSA aarch64 requerido')
    if not shutil.which('cc'):
        raise RuntimeError_('se requiere un compilador C y cabeceras ALSA/PulseAudio')
    root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.voice-build-', dir=root.parent) as temp:
        temp = Path(temp)
        modules = temp / 'modules'
        modules.mkdir()
        for module in module_dir.iterdir():
            if module.name != 'libasound_module_pcm_pulse.so':
                (modules / module.name).symlink_to(module)
        for name, expected in SOURCE_HASHES.items():
            with urllib.request.urlopen(SOURCE_BASE + name, timeout=20) as response:
                data = response.read(100_000)
            if hashlib.sha256(data).hexdigest() != expected:
                raise RuntimeError_('la verificación de fuentes ALSA falló')
            (temp / name).write_bytes(data)
        pcm = temp / 'pcm_pulse.c'
        source = pcm.read_text()
        if source.count('err != PA_ERR_NODATA') != 1:
            raise RuntimeError_('no se reconoció la versión de la fuente ALSA')
        pcm.write_text(source.replace('err != PA_ERR_NODATA', 'err != -PA_ERR_NODATA'))
        plugin = modules / 'libasound_module_pcm_pulse.so'
        result = subprocess.run(['cc', '-shared', '-fPIC', '-DPIC', '-o', str(plugin),
                                 str(pcm), str(temp / 'pulse.c'), '-lasound', '-lpulse'],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        if result.returncode:
            raise RuntimeError_('no se pudo compilar el complemento ALSA; revise las cabeceras de desarrollo')
        shutil.copytree(package, temp / 'package', symlinks=True)
        host = temp / 'package/codex-resources/voice/bin/codex-voice-host'
        original = host.with_name('codex-voice-host.original')
        host.rename(original)
        # Use the final location, not the temporary build path.
        final_modules = root / 'modules'
        host.write_text('#!/bin/sh\nexport ALSA_PLUGIN_DIR=' + shlex.quote(str(final_modules)) +
                        '\nexec "$(dirname "$0")/codex-voice-host.original" "$@"\n')
        host.chmod(0o755)
        metadata = {'source': str(package), 'fingerprint': fingerprint(package),
                    'alsa_plugins_version': '1.2.7.1', 'alsa_package': alsa_version, 'fix': 'negative_PA_ERR_NODATA'}
        (temp / 'manifest.json').write_text(json.dumps(metadata, sort_keys=True))
        # Publish only after all compilation and verification succeeded.
        backup = None
        if root.exists():
            backup = root.with_name(root.name + '-backup-' + uuid.uuid4().hex[:12])
            os.rename(root, backup)
        try:
            os.rename(temp, root)
        except OSError:
            if backup is not None:
                os.rename(backup, root)
            raise
    return root
