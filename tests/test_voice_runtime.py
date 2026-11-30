import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from gway_agent_ops import voice, voice_runtime


class VoiceRuntimeTests(unittest.TestCase):
    def test_rejects_changed_installed_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'source'
            for name in ('bin/codex', 'codex-resources/voice/bin/codex-voice-host'):
                path = source / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('original')
            runtime = root / 'runtime'
            for name in ('package/bin/codex', 'modules/libasound_module_pcm_pulse.so'):
                path = runtime / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('installed')
            (runtime / 'manifest.json').write_text(json.dumps({'source': str(source), 'fingerprint': voice_runtime.fingerprint(source), 'alsa_package': '1.2.7.1-1'}))
            with patch.object(voice_runtime, 'data_root', return_value=runtime), patch.object(voice_runtime, 'source_package', return_value=source), patch.object(voice_runtime, 'alsa_package_version', return_value='1.2.7.1-1'):
                self.assertEqual(voice_runtime.runtime_binary(), runtime / 'package/bin/codex')
                (source / 'bin/codex').write_text('different release')
                with self.assertRaises(voice_runtime.RuntimeError_):
                    voice_runtime.runtime_binary()

    def test_waits_for_codex_startup_not_only_empty_prompt(self):
        self.assertFalse(voice.ready('› Ask Codex to do anything\n Waiting for startup'))
        self.assertTrue(voice.ready('› Ask Codex to do anything\n GPT model'))


if __name__ == '__main__':
    unittest.main()
