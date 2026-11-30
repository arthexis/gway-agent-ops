# Codex voice on ALSA PulseAudio

On gway-001, Codex CLI 0.172.0 `/voice` connected and then its voice helper
exited at the device stage with code 37. PipeWire logged audio underruns.
Ordinary capture and simultaneous capture/playback worked, and the failure
also occurred with the LCD voice monitor stopped. Those observations do not
identify the failing stream or prove the underlying ALSA error.

The host's Debian `libasound2-plugins` 1.2.7.1-1 includes a PulseAudio plugin
error-sign bug described in [alsa-plugins #65](https://github.com/alsa-project/alsa-plugins/issues/65)
and [the upstream fix](https://github.com/alsa-project/alsa-plugins/pull/67).
In a separate report, this defect produced the same Codex device exit even
though simple audio tests passed. A private build containing the one-line
correction was selected locally on gway-001; a subsequent `/voice` session
transcribed a spoken phrase and generated a reply. This is a local workaround,
not proof that every device exit 37 has the same cause.

## Rebuild the private plugin

Use only when the installed distribution plugin is affected and the source
version matches. The following requires Git, a C compiler, pkg-config, and the
ALSA and PulseAudio development headers. Do not install packages or restart
audio services as part of this procedure without checking host impact.

```sh
git clone https://github.com/alsa-project/alsa-plugins.git alsa-plugins-voice
cd alsa-plugins-voice
git checkout --detach a92944bf60f7d577c730a2856881e1ff5cbfeb88
python3 - <<'PY'
from pathlib import Path
p = Path('pulse/pcm_pulse.c')
source = p.read_text()
old = 'if (err != PA_ERR_NODATA) {'
assert source.count(old) == 1, 'Review source version before patching'
p.write_text(source.replace(old, 'if (err != -PA_ERR_NODATA) {'))
PY
git diff --check
mkdir -p "$HOME/.local/lib/codex-voice-alsa"
cc -shared -fPIC -O2 -D_GNU_SOURCE -DPIC -Wall \
  $(pkg-config --cflags alsa libpulse) pulse/pcm_pulse.c pulse/pulse.c \
  -o "$HOME/.local/lib/codex-voice-alsa/libasound_module_pcm_pulse.so" \
  $(pkg-config --libs alsa libpulse) -lpthread
```

The checkout is upstream tag `v1.2.7.1`; review its license and local source
changes. The binary is host-specific and is not a system package. On gway-001,
the selected path is `$HOME/.local/lib/codex-voice-alsa/libasound_module_pcm_pulse.so`.

## Select, verify and remove

The user's `~/.asoundrc` selects this library with a `pcm_type.pulse` entry;
use an absolute path in the `lib` value. Inspect and back up any existing
configuration before adding or changing an entry; never overwrite unrelated
ALSA settings. This affects **all newly opened ALSA PulseAudio streams for that
user**, not just Codex. It does not change already-open streams or the system
plugin. Keep the configuration and private library user-owned.

```text
pcm_type.pulse {
    lib "/absolute/path/to/.local/lib/codex-voice-alsa/libasound_module_pcm_pulse.so"
}
```

Verify a new default ALSA capture opens without storing samples, and inspect
that process's loaded libraries to confirm it uses the intended private
plugin. Then start `/voice`, speak, hear a response, and stop it. Check the
Codex logs for a fresh device-stage failure; a successful basic capture does
not by itself verify a conversation. Do not store raw audio, credentials,
session identifiers, or unredacted debug logs in a receipt.

After the distribution plugin contains the upstream correction, test a real
conversation with the override removed. For rollback, remove only the
`pcm_type.pulse` entry introduced for this workaround, preserving any other
user ALSA configuration; new streams will use the system plugin. Restore the
entry if the real conversation fails, and retain the private library until the
unmodified path has passed. No daemon restart is needed merely to change which
plugin newly opened streams load.
