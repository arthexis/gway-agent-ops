"""Contract tests for owner-side publication, diagnostics and independent probes."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

from gway_agent_ops.mcp_manifest import manifest
from gway_agent_ops.release_publication import live_probe, publish_mcp


class PublicationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root = self.home / ".local/share/gway-agent-ops"
        self.active, self.target = "a" * 40, "b" * 40
        self.checkout = self.root / "checkouts" / self.target
        self.release = self.root / "releases" / self.active
        self.exe = self.release / "bin/agent-mcp"
        self.exe.parent.mkdir(parents=True)
        self.exe.touch(mode=0o755)

    def test_diagnostic_modes(self):
        self.assertEqual(manifest(self.release)["argv"], [str(self.exe)])
        link = self.root / "current"
        with self.assertRaises(ValueError):
            manifest(self.release, active=True)
        link.symlink_to(self.release)
        launcher = str(link / "bin/agent-mcp")
        self.assertEqual(manifest(self.release, active=True), {
            "source_id": "agentops", "revision": self.active,
            "executable": launcher, "argv": [launcher]})
        link.unlink()
        self.checkout.mkdir(parents=True)
        link.symlink_to(self.checkout)
        with self.assertRaises(ValueError):
            manifest(self.release, active=True)

    def test_refresh_keeps_active_and_target_separate(self):
        run = Mock()
        publish_mcp(self.checkout, self.home, self.active, run=run, verify_live=True,
                    target_sha=self.target, expected_manifest_sha256="d" * 64)
        run.assert_called_once()
        argv = run.call_args.args[0]
        self.assertIn("agentops_revision=" + self.active, argv)
        self.assertIn("agentops_deployment_revision=" + self.target, argv)
        self.assertIn("agentops_deployment_checkout=" + str(self.checkout), argv)
        self.assertIn("agentops_expected_manifest_sha256=" + "d" * 64, argv)
        self.assertIn("agentops_verify_live_mcp=true", argv)
        self.assertIs(run.call_args.kwargs["stdout"], sys.stderr)

    def test_partial_refresh_never_publishes(self):
        run = Mock()
        for source, target, digest, live in (
            (self.home, self.target, "d" * 64, True),
            (self.checkout, None, "d" * 64, True),
            (self.checkout, self.target, None, True),
            (self.checkout, self.target, "bad", True),
            (self.checkout, self.target, "d" * 64, False),
        ):
            with self.assertRaises(ValueError):
                publish_mcp(source, self.home, self.active, run=run, verify_live=live,
                            target_sha=target, expected_manifest_sha256=digest)
        run.assert_not_called()

    def test_invalid_live_responses(self):
        hello = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-03-26",
                 "serverInfo": {"name": "gway-agent-ops", "releaseSha": self.active}}}
        ping = {"jsonrpc": "2.0", "id": 2, "result": {}}
        for rows in ([hello], [hello, ping, ping], [None, ping], [dict(hello, id=True), ping],
                     [dict(hello, result=None), ping], [dict(hello, error={}), ping],
                     [hello, dict(ping, error={})], [hello, dict(ping, id=2.0)]):
            run = Mock(return_value=subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, rows))))
            with self.assertRaises(ValueError):
                live_probe(self.exe, self.active, run=run)
        run = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(hello)+"\n"+json.dumps(ping)))
        with self.assertRaises(ValueError):
            live_probe(self.exe, self.target, run=run)
