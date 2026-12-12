"""Single-attempt submission and durable release semantics."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from gway_agent_ops.nonblocking import submit, release, _launch_prerequisites
from gway_agent_ops.observation import observe
from gway_agent_ops.reporting import _key

REF = "owner/repo#1"
AT = "2026-10-13T15:00:00Z"
REPOS = ("owner/repo",)


class NonblockingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.gate = patch("gway_agent_ops.nonblocking.resolve", return_value={"labels": ["gway-001"]})
        self.gate.start()
        self.addCleanup(self.gate.stop)
        bus = patch("gway_agent_ops.nonblocking.systemd_user_environment",
                    return_value={"XDG_RUNTIME_DIR": "/run/user/1000"})
        bus.start()
        self.addCleanup(bus.stop)

    def send(self, ref=REF, at=AT, *, exit_code=0):
        with patch("gway_agent_ops.nonblocking._launch_prerequisites",
                   return_value="/usr/bin/agent"):
            return submit(ref, at, allowed_repositories=REPOS, state_dir=self.root,
                          runner=Mock(return_value=Mock(returncode=exit_code)))

    def test_once_only_and_observable(self):
        self.assertEqual(self.send()["state"], "requested")
        first = observe(REF, AT, state_dir=self.root)
        self.assertEqual(first["state"], "requested")
        self.assertEqual(first["source"], "direct-cli")
        self.assertEqual(first["trigger"], "cli-submit")
        self.assertGreater(first["submitted_at"], first["at"])
        self.assertEqual(self.send()["state"], "already_requested")
        self.assertEqual(observe(REF, AT, state_dir=self.root)["submitted_at"], first["submitted_at"])
        self.assertEqual(len(list((self.root / "requests").glob("*.json"))), 1)

    def test_preflight_failure_does_not_write_request(self):
        for failure in ("agent_workspace_not_configured", "agent_cli_not_found",
                        "agent_workspace_unsafe", "agent_user_bus_unavailable"):
            with self.subTest(failure=failure), patch(
                    "gway_agent_ops.nonblocking._launch_prerequisites",
                    side_effect=ValueError(failure)):
                with self.assertRaisesRegex(ValueError, failure):
                    submit(REF, AT, allowed_repositories=REPOS, state_dir=self.root,
                           runner=Mock())
                self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "unknown")
                self.assertFalse(list((self.root / "requests").glob("*.json")))

    def test_launch_failure_keeps_marker_and_blocks_other_issue(self):
        self.assertEqual(self.send(exit_code=1)["state"], "launch_unconfirmed")
        self.assertEqual(self.send("owner/repo#2")["state"], "busy")
        self.assertEqual(self.send()["state"], "already_requested")

    def test_trust_rejection_does_not_launch_or_write(self):
        with patch("gway_agent_ops.nonblocking.resolve", side_effect=ValueError("rejected")):
            with self.assertRaisesRegex(ValueError, "rejected"):
                self.send()
        self.assertFalse(list((self.root / "requests").glob("*.json")))

    def test_unlabeled_issue_can_be_submitted(self):
        with patch("gway_agent_ops.nonblocking.resolve", return_value={"labels": []}):
            self.assertEqual(self.send()["state"], "requested")
        self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "requested")

    def test_automatic_preflight_rejection_never_launches_or_reserves(self):
        from gway_agent_ops.capacity import locked
        runner = Mock()
        def gate(fresh, root):
            self.assertTrue(locked(root / "requests/submission.lock"))
            return "on_hold"
        result = submit(REF, AT, state_dir=self.root, runner=runner,
                        pickup_preflight=gate)
        self.assertEqual(result["state"], "on_hold")
        self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "unknown")
        self.assertFalse(list((self.root / "requests").glob("*.json")))
        runner.assert_not_called()
        self.assertEqual(self.send()["state"], "requested")

    def test_terminal_request_allows_next_issue(self):
        self.send()
        normalized = "2026-10-13T15:00:00.000000Z"
        (self.root / "accepted.jsonl").write_text(json.dumps({
            "issue": REF, "at": normalized}) + "\n")
        (self.root / "delivered").mkdir()
        (self.root / "delivered" / (_key(REF, normalized) + ".json")).write_text(
            json.dumps({"status": "finished", "exit_code": 0,
                        "marker": "agent-dispatch:" + _key(REF, normalized)}))
        self.assertEqual(self.send("owner/repo#2")["state"], "requested")

    def test_release_requires_inactive_unit_and_preserves_identity(self):
        self.send(exit_code=1)
        failed = Mock(return_value=Mock(returncode=1, stdout=""))
        with self.assertRaisesRegex(ValueError, "unit_stop_unconfirmed"):
            release(REF, AT, state_dir=self.root, runner=failed)
        self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "launch_unconfirmed")
        good = Mock(side_effect=[Mock(returncode=0, stdout=""),
                                 Mock(returncode=3, stdout="inactive\n")])
        self.assertEqual(release(REF, AT, state_dir=self.root, runner=good)["state"], "released")
        self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "released")
        self.assertEqual(self.send()["state"], "already_requested")
        self.assertEqual(self.send("owner/repo#2")["state"], "requested")

    def test_pending_only_cancellation_reuses_stop_and_keeps_identity(self):
        self.assertEqual(self.send()["state"], "requested")
        stopped = Mock(side_effect=[
            Mock(returncode=0, stdout=""),
            Mock(returncode=3, stdout="inactive\n")])
        result = release(REF, AT, state_dir=self.root,
                         runner=stopped, pending_only=True)
        self.assertEqual(result["state"], "released")
        self.assertEqual(stopped.call_count, 2)
        self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "released")
        self.assertEqual(self.send()["state"], "already_requested")

    def test_pending_only_cannot_cancel_accepted_worker(self):
        self.send()
        normalized = "2026-10-13T15:00:00.000000Z"
        (self.root / "accepted.jsonl").write_text(
            json.dumps({"issue": REF, "at": normalized}) + "\n")
        runner = Mock()
        with self.assertRaisesRegex(ValueError, "reservation_already_accepted"):
            release(REF, AT, state_dir=self.root, runner=runner,
                    pending_only=True)
        runner.assert_not_called()
        self.assertEqual(observe(REF, AT, state_dir=self.root)["state"],
                         "accepted")
        self.assertFalse((self.root / "released").exists())

    def test_pending_only_ambiguous_stop_never_cancels(self):
        self.send()
        runner = Mock(return_value=Mock(returncode=1, stdout=""))
        with self.assertRaisesRegex(ValueError, "unit_stop_unconfirmed"):
            release(REF, AT, state_dir=self.root, runner=runner,
                    pending_only=True)
        self.assertEqual(observe(REF, AT, state_dir=self.root)["state"],
                         "requested")
        self.assertFalse((self.root / "released").exists())

    def test_operator_release_uses_verified_same_user_bus(self):
        self.send(exit_code=1)
        runner = Mock(side_effect=[Mock(returncode=0, stdout=""),
                                   Mock(returncode=3, stdout="inactive\n")])
        self.assertEqual(release(REF, AT, state_dir=self.root,
                                 runner=runner)["state"], "released")
        for call in runner.call_args_list:
            self.assertEqual(call.kwargs["env"]["XDG_RUNTIME_DIR"], "/run/user/1000")

    def test_operator_release_without_bus_fails_closed(self):
        self.send(exit_code=1)
        runner = Mock()
        with patch("gway_agent_ops.nonblocking.systemd_user_environment",
                   side_effect=ValueError("agent_user_bus_unavailable")):
            with self.assertRaisesRegex(ValueError, "agent_user_bus_unavailable"):
                release(REF, AT, state_dir=self.root, runner=runner)
        runner.assert_not_called()
        self.assertEqual(observe(REF, AT, state_dir=self.root)["state"], "launch_unconfirmed")
        self.assertFalse((self.root / "released").exists())
        self.assertFalse((self.root / "outbox").exists())

    def test_release_rechecks_terminal_state_after_execution_lock(self):
        self.send(exit_code=1)
        runner = Mock()
        with patch("gway_agent_ops.nonblocking.observe",
                   side_effect=[{"state": "launch_unconfirmed"},
                                {"state": "finished"}]):
            result = release(REF, AT, state_dir=self.root, runner=runner)
        self.assertEqual(result["state"], "already_terminal")
        runner.assert_not_called()
        self.assertFalse((self.root / "released").exists())
        self.assertFalse((self.root / "outbox").exists())

    def test_real_prerequisite_validates_workspace_without_secrets(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            os.chmod(workspace, 0o700)
            env = {"GWAY_AGENT_WORKSPACE_ROOT": str(workspace), "XDG_RUNTIME_DIR": "/run/user/1000"}
            with patch.dict(os.environ, env), patch("gway_agent_ops.nonblocking.sys.prefix", sys.base_prefix), patch("gway_agent_ops.nonblocking.shutil.which",
                    side_effect=lambda name: "/bin/true"), patch(
                    "gway_agent_ops.nonblocking.Path.is_file", return_value=True), patch(
                    "gway_agent_ops.nonblocking._same_user_runtime_dir",
                    return_value="/run/user/1000"), patch("gway_agent_ops.runtime.runtime_context", return_value={"authentication_available": True}), patch("gway_agent_ops.noninteractive.validate"):
                self.assertEqual(_launch_prerequisites(), "/bin/true")
                os.chmod(workspace, 0o755)
                with self.assertRaisesRegex(ValueError, "agent_workspace_unsafe"):
                    _launch_prerequisites()
            os.chmod(workspace, 0o700)

    def test_provider_virtualenv_pins_worker_ignoring_stale_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release = root / "releases" / "pinned"
            (release / "bin").mkdir(parents=True)
            executable = release / "bin" / "agent"
            executable.write_text("#!/bin/sh\\nexit 0\\n")
            executable.chmod(0o700)
            current = root / "current"
            current.symlink_to(release, target_is_directory=True)
            workspace = root / "workspaces"
            workspace.mkdir(mode=0o700)
            env = {"GWAY_AGENT_WORKSPACE_ROOT": str(workspace)}
            with patch("gway_agent_ops.nonblocking.sys.prefix", str(current)), \
                 patch("gway_agent_ops.nonblocking.sys.base_prefix", "/usr"), \
                 patch.dict(os.environ, env), \
                 patch("gway_agent_ops.nonblocking.shutil.which",
                       side_effect=lambda name: "/old/release/bin/agent" if name == "agent"
                                      else "/usr/bin/systemd-run") as lookup, \
                 patch("gway_agent_ops.nonblocking._same_user_runtime_dir",
                       return_value="/run/user/1000"), patch("gway_agent_ops.runtime.runtime_context", return_value={"authentication_available": True}), patch("gway_agent_ops.noninteractive.validate"):
                self.assertEqual(_launch_prerequisites(), str(executable))
                lookup.assert_called_once_with("systemd-run")

    def test_missing_provider_virtualenv_worker_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "bin").mkdir()
            with patch("gway_agent_ops.nonblocking.sys.prefix", str(root)), \
                 patch("gway_agent_ops.nonblocking.sys.base_prefix", "/usr"), \
                 patch("gway_agent_ops.nonblocking.shutil.which",
                       return_value="/old/release/bin/agent") as lookup:
                with self.assertRaisesRegex(ValueError, "agent_cli_not_found"):
                    _launch_prerequisites()
                lookup.assert_not_called()

    def test_nonlogin_submit_uses_verified_same_user_bus(self):
        # Simulate the node's non-login MCP executor: its own systemd bus is
        # available, but ambient XDG_RUNTIME_DIR may be absent or untrusted.
        runner = Mock(return_value=Mock(returncode=0))
        with patch("gway_agent_ops.nonblocking._launch_prerequisites",
                   return_value="/usr/bin/agent"), patch(
                   "gway_agent_ops.nonblocking._same_user_runtime_dir",
                   return_value="/run/user/1000"), patch.dict(
                   os.environ, {"XDG_RUNTIME_DIR": "/tmp/untrusted",
                                "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/untrusted/bus"}):
            response = submit(REF, AT, allowed_repositories=REPOS,
                              state_dir=self.root, runner=runner)
        self.assertEqual(response["state"], "requested")
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(runner.call_args.kwargs["env"]["XDG_RUNTIME_DIR"],
                         "/run/user/1000")
        self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", runner.call_args.kwargs["env"])
        self.assertEqual(self.send()["state"], "already_requested")

    def test_detached_worker_preserves_provider_path_without_tokens(self):
        # The user-systemd manager defaults to /usr/bin:/bin and cannot find
        # user-local Codex unless the provider supplies PATH explicitly.
        runner = Mock(return_value=Mock(returncode=0))
        with (patch("gway_agent_ops.nonblocking._launch_prerequisites",
                    return_value="/usr/bin/agent"),
              patch("gway_agent_ops.nonblocking._same_user_runtime_dir",
                    return_value="/run/user/1000"),
              patch.dict(os.environ, {
                  "PATH": "/home/test/.local/bin:/usr/bin:/bin",
                  "OPENAI_API_KEY": "DO_NOT_PROPAGATE",
                  "GITHUB_TOKEN": "DO_NOT_PROPAGATE",
              })):
            response = submit(REF, AT, allowed_repositories=REPOS,
                              state_dir=self.root, runner=runner)
        self.assertEqual(response["state"], "requested")
        argv = runner.call_args.args[0]
        self.assertIn("--setenv=PATH=/home/test/.local/bin:/usr/bin:/bin", argv)
        self.assertEqual(sum(arg.startswith("--setenv=PATH=") for arg in argv), 1)
        self.assertNotIn("DO_NOT_PROPAGATE", "\\n".join(argv))
        self.assertNotIn("OPENAI_API_KEY", "\\n".join(argv))
        self.assertNotIn("GITHUB_TOKEN", "\\n".join(argv))

    def test_no_valid_same_user_bus_blocks_preflight_even_with_forged_env(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            workspace.chmod(0o700)
            with patch.dict(os.environ, {
                     "GWAY_AGENT_WORKSPACE_ROOT": str(workspace),
                     "XDG_RUNTIME_DIR": "/tmp/forged"}), patch(
                     "gway_agent_ops.nonblocking.shutil.which",
                     side_effect=lambda name: "/bin/true"), patch(
                     "gway_agent_ops.nonblocking.Path.is_file",
                     return_value=True), patch(
                     "gway_agent_ops.nonblocking._same_user_runtime_dir",
                     return_value=None):
                with self.assertRaisesRegex(ValueError, "agent_user_bus_unavailable"):
                    _launch_prerequisites()

    def test_missing_workspace_is_specific(self):
        with patch.dict(os.environ, {"GWAY_AGENT_WORKSPACE_ROOT": ""}), patch(
                "gway_agent_ops.nonblocking.shutil.which", return_value="/bin/true"), patch(
                "gway_agent_ops.nonblocking.Path.is_file", return_value=True):
            with self.assertRaisesRegex(ValueError, "agent_workspace_not_configured"):
                _launch_prerequisites()


if __name__ == "__main__":
    unittest.main()
