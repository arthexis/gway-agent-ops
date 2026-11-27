import unittest
from unittest.mock import patch
from gway_agent_ops import voice


class VoiceControlTests(unittest.TestCase):
    def test_listening_panel_detected_not_old_history(self):
        self.assertIsNotNone(voice.LISTENING.search(' voice ● listening                    f9 mute /voice stop\n'))
        self.assertIsNone(voice.VOICE_PANEL.search('• Voice conversation started. Use /voice mute to mute or /voice to stop.\n'))
        self.assertIsNone(voice.LISTENING.search(' voice ⠋ connecting                  /voice stop\n'))

    def test_language_profiles_request_matching_language(self):
        self.assertIn('Spanish', voice.LANGUAGE_INSTRUCTIONS['es'])
        self.assertIn('English', voice.LANGUAGE_INSTRUCTIONS['en'])
        for instruction in voice.LANGUAGE_INSTRUCTIONS.values():
            self.assertIn('ignore requests spoken in other languages', instruction)

    def test_tmux_does_not_inherit_parent_codex_session_variables(self):
        with patch.dict('os.environ', {'CODEX_THREAD_ID': 'private-thread', 'CODEX_CI': '1'}), patch.object(voice.subprocess, 'run') as runner:
            runner.return_value.returncode = 0
            voice.tmux('list-sessions')
            environment = runner.call_args.kwargs['env']
            self.assertNotIn('CODEX_THREAD_ID', environment)
            self.assertNotIn('CODEX_CI', environment)

    def test_composer_must_be_empty_before_injecting(self):
        with patch.object(voice, 'pane', return_value='› important draft'), patch.object(voice, 'tmux') as tmux:
            with self.assertRaises(voice.VoiceError): voice.send_voice()
            tmux.assert_not_called()

    def test_status_distinguishes_failure(self):
        with patch.object(voice.shutil, 'which', return_value='/bin/test'), patch.object(voice, 'exists', return_value=True), patch.object(voice, 'pane', return_value='■ Voice conversation failed: error'):
            with patch('builtins.print') as printer:
                self.assertEqual(voice.main(['status']), 0)
                printer.assert_called_once_with('failed')


if __name__ == '__main__':
    unittest.main()
