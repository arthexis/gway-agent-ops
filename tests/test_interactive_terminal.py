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

    def test_voice_f8_does_not_submit_or_edit_composer(self):
        from subprocess import CompletedProcess
        screens = iter(['question form with draft', 'voice ● listening f9 mute /voice stop'])
        def fake(*args, **kwargs):
            if args[0] == 'display-message': return CompletedProcess(args, 0, 'codex\n', '')
            if args[0] == 'capture-pane': return CompletedProcess(args, 0, next(screens), '')
            return CompletedProcess(args, 0, '', '')
        with patch.object(terminal, 'tmux', side_effect=fake) as t:
            terminal.start_voice('desk')
            self.assertIn(('send-keys', '-t', '=desk:0.0', 'F8'), [c.args for c in t.call_args_list])
            self.assertFalse(any('Enter' in c.args for c in t.call_args_list))

    def test_voice_does_not_toggle_existing_call(self):
        from subprocess import CompletedProcess
        def fake(*args, **kwargs):
            text = 'codex\n' if args[0] == 'display-message' else 'voice ● listening f9 mute /voice stop'
            return CompletedProcess(args, 0, text, '')
        with patch.object(terminal, 'tmux', side_effect=fake) as t:
            with self.assertRaisesRegex(ValueError, 'already active'): terminal.start_voice('desk')
            self.assertFalse(any(c.args[0] == 'send-keys' for c in t.call_args_list))

    def test_rpi_auto_only_when_parent_shell_is_connect(self):
        with patch.object(terminal.sys.stdin, 'isatty', return_value=True), patch.object(terminal.sys.stdout, 'isatty', return_value=True), patch.dict(os.environ, {'TMUX':'', 'GWAY_RPI_TERMINAL_SKIP':''}), patch.object(terminal, 'is_rpi_connect_shell', return_value=False), patch.object(terminal, 'tmux') as tmux:
            self.assertEqual(terminal.main(['rpi-auto']), 0)
            tmux.assert_not_called()

    def test_rpi_parent_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = terminal.Path(tmp)
            (root/'101').mkdir(); (root/'202').mkdir()
            (root/'101'/'comm').write_text('bash\n')
            (root/'101'/'status').write_text('Name:\tbash\nPPid:\t202\n')
            (root/'202'/'comm').write_text('rpi-connectd\n')
            with patch.object(terminal.os, 'getppid', return_value=101):
                self.assertTrue(terminal.is_rpi_connect_shell(root))
                (root/'202'/'comm').write_text('sshd\n')
                self.assertFalse(terminal.is_rpi_connect_shell(root))

    def test_profile_install_is_idempotent_and_preserves_prior_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = terminal.Path(tmp) / '.profile'
            path.write_text('export EXAMPLE=value\n')
            backup = terminal.install_rpi_profile(path)
            self.assertEqual(backup.read_text(), 'export EXAMPLE=value\n')
            self.assertTrue(path.read_text().startswith('export EXAMPLE=value\n'))
            self.assertIn(terminal.RPI_PROFILE_BLOCK, path.read_text())
            self.assertIsNone(terminal.install_rpi_profile(path))

    def test_profile_install_rejects_partial_marker_and_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = terminal.Path(tmp)
            path = root / '.profile'
            path.write_text('# BEGIN GWAY RPI CONNECT TERMINAL\n')
            with self.assertRaises(ValueError): terminal.install_rpi_profile(path)
            link = root / 'link'
            link.symlink_to(path)
            with self.assertRaises(OSError): terminal.install_rpi_profile(link)
