import os
import tempfile
import unittest
from unittest.mock import patch

from gway_agent_ops import terminal


class TerminalTests(unittest.TestCase):
    def test_latest_active_groups_clients_and_selects_latest_session(self):
        from subprocess import CompletedProcess
        result = CompletedProcess([], 0, 'ssh\t100\nrpi\t99\nrpi\t105\n', '')
        with patch.object(terminal, 'tmux', return_value=result):
            self.assertEqual(terminal.latest_active(), 'rpi')

    def test_latest_active_rejects_missing_or_ambiguous(self):
        from subprocess import CompletedProcess
        for data in ['', 'ssh\t105\nrpi\t105\n', 'bad:name\t999\n']:
            with self.subTest(data=data), patch.object(terminal, 'tmux', return_value=CompletedProcess([], 0, data, '')):
                with self.assertRaises(ValueError): terminal.latest_active()

    def test_send_uses_latest_if_name_omitted(self):
        with patch.object(terminal, 'latest_active', return_value='rpi'), patch.object(terminal, 'send') as send:
            self.assertEqual(terminal.main(['send', '/voice']), 0)
            send.assert_called_once_with('rpi', '/voice')

    def test_explicit_target_does_not_require_attached_client(self):
        with patch.object(terminal, 'latest_active') as active, patch.object(terminal, 'send') as send:
            self.assertEqual(terminal.main(['send', 'ssh', '/voice']), 0)
            active.assert_not_called()
            send.assert_called_once_with('ssh', '/voice')

    def test_invalid_inputs_never_send(self):
        with patch.object(terminal, 'tmux') as tmux:
            for name, command in [('wrong:name', '/voice'), ('ok', '/voice\n/exit'), ('ok', 'hello')]:
                with self.assertRaises(ValueError):
                    terminal.send(name, command)
            tmux.assert_not_called()

    def test_empty_composer_and_matching_command_are_required(self):
        for screen in ['› draft text', '› Ask Codex to do anything']:
            with self.subTest(screen=screen), tempfile.TemporaryDirectory() as tmp:
                def fake(*args, **kwargs):
                    from subprocess import CompletedProcess
                    if args[0] == 'display-message': return CompletedProcess(args, 0, 'codex\n', '')
                    if args[0] == 'capture-pane': return CompletedProcess(args, 0, screen, '')
                    return CompletedProcess(args, 0, '', '')
                with patch.dict(os.environ, {'XDG_RUNTIME_DIR': tmp}), patch.object(terminal, 'tmux', side_effect=fake) as t, patch.object(terminal.time, 'sleep'):
                    with self.assertRaises(ValueError): terminal.send('test', '/voice')
                    self.assertFalse(any(c.args[-1] == 'Enter' for c in t.call_args_list))

    def test_submits_after_visible_exact_match(self):
        from subprocess import CompletedProcess
        with tempfile.TemporaryDirectory() as tmp:
            screens = iter(['› Ask Codex to do anything', '› /voice'])
            def fake(*args, **kwargs):
                if args[0] == 'display-message': return CompletedProcess(args, 0, 'codex\n', '')
                if args[0] == 'capture-pane': return CompletedProcess(args, 0, next(screens), '')
                return CompletedProcess(args, 0, '', '')
            with patch.dict(os.environ, {'XDG_RUNTIME_DIR': tmp}), patch.object(terminal, 'tmux', side_effect=fake) as t, patch.object(terminal.time, 'sleep'):
                terminal.send('test', '/voice')
                self.assertEqual(t.call_args_list[-1].args, ('send-keys', '-t', '=test:0.0', 'Enter'))

    def test_rejects_working_turn(self):
        from subprocess import CompletedProcess
        with tempfile.TemporaryDirectory() as tmp:
            def fake(*args, **kwargs):
                text = 'codex\n' if args[0] == 'display-message' else '◦ Working (2s • esc to interrupt)\n› Ask Codex to do anything'
                return CompletedProcess(args, 0, text, '')
            with patch.dict(os.environ, {'XDG_RUNTIME_DIR': tmp}), patch.object(terminal, 'tmux', side_effect=fake) as t:
                with self.assertRaisesRegex(ValueError, 'working'): terminal.send('test', '/voice')
                self.assertFalse(any(c.args[0] == 'send-keys' for c in t.call_args_list))

    def test_rejects_other_program(self):
        from subprocess import CompletedProcess
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'XDG_RUNTIME_DIR': tmp}), patch.object(terminal, 'tmux', return_value=CompletedProcess([], 0, 'bash\n', '')):
            with self.assertRaisesRegex(ValueError, 'not running Codex'):
                terminal.send('test', '/voice')
