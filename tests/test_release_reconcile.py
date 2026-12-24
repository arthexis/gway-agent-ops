"""Disposable fixtures for interrupted installer verification."""
from itertools import chain, repeat
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from gway_agent_ops import release_deploy as deploy, release_reconcile as repair


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root = self.home / ".local/share/gway-agent-ops"
        self.sha, self.old, self.target = "a"*40, "b"*40, "c"*40
        for sha in (self.sha, self.old):
            path = self.root / "releases" / sha / "bin"
            path.mkdir(parents=True)
            for name in ("agent", "agent-mcp"):
                exe = path / name
                exe.write_text("fixture")
                exe.chmod(0o700)
        for link, sha in (("current", self.sha), ("previous", self.old)):
            (self.root/link).symlink_to(self.root/"releases"/sha)
        self.entry = self.home/".local/bin/agent"
        self.entry.parent.mkdir()
        self.entry.symlink_to(self.root/"releases"/self.sha/"bin/agent")
        (self.root/deploy.LOCK).touch(mode=0o600)
        deploy._write_history(self.root, [{"sha": self.old,
            "identity": repair.identity(self.root/"releases"/self.old)}])
        self.manifest = self.home/"manifest.json"
        exe = str(self.root/"current/bin/agent-mcp")
        self.data = {"source_id": "agentops", "revision": self.sha,
                     "executable": exe, "argv": [exe],
                     "deployment": self.declaration(self.old)}
        self.save_manifest()
        for name, value in (("trusted_manifest", lambda path: path.read_bytes()),
                            ("require_idle", None)):
            context = patch.object(repair, name, side_effect=value)
            context.start()
            self.addCleanup(context.stop)
        self.calls = []

    def declaration(self, sha):
        checkout = self.root/"checkouts"/sha
        return {"schema": 1, "revision": sha, "checkout": str(checkout),
                "runner": str(checkout/"broker-deploy.sh")}

    def save_manifest(self):
        self.manifest.write_text(json.dumps(self.data))

    def runner(self, argv, **kwargs):
        self.calls.append(argv)
        if argv[0].endswith("agent-mcp"):
            hello = {"jsonrpc":"2.0", "id":1, "result":{
                "protocolVersion":"2025-03-26", "serverInfo":{
                    "name":"gway-agent-ops", "releaseSha":self.sha}}}
            ping = {"jsonrpc":"2.0", "id":2, "result":{}}
            return subprocess.CompletedProcess(argv, 0, json.dumps(hello)+"\n"+json.dumps(ping))
        return subprocess.CompletedProcess(argv, 0, "")

    def reconcile(self, **kwargs):
        return repair.reconcile(self.sha, self.old, home=self.home,
                manifest_path=self.manifest, run=self.runner, **kwargs)

    def test_preview_commit_and_idempotence(self):
        original = (self.root/deploy.HISTORY).read_bytes()
        preview = self.reconcile()
        self.assertEqual(preview["status"], "preview")
        self.assertEqual((self.root/deploy.HISTORY).read_bytes(), original)
        self.assertEqual(self.reconcile(commit_digest=preview["evidence_sha256"])["status"], "verified")
        self.assertEqual(deploy._read_history(self.root)[1]["verification"], "independent_reconciliation")
        updated = (self.root/deploy.HISTORY).read_bytes()
        self.assertEqual(self.reconcile(commit_digest=preview["evidence_sha256"])["status"], "verified")
        self.assertEqual((self.root/deploy.HISTORY).read_bytes(), updated)
        self.assertTrue(all(argv[0].endswith(("agent", "agent-mcp")) for argv in self.calls))

    def test_history_format_change_during_live_probe_invalidates_evidence(self):
        journal = self.root / deploy.HISTORY
        original = journal.read_bytes()
        digest = self.reconcile()["evidence_sha256"]
        with patch.object(repair, "live_probe", side_effect=lambda *a, **kw:
                          journal.write_bytes(original + b"\n")):
            with self.assertRaisesRegex(ValueError, "reconciliation evidence changed"):
                self.reconcile(commit_digest=digest)
        self.assertEqual(journal.read_bytes(), original + b"\n")

    def test_changed_manifest_rejects_commit(self):
        preview = self.reconcile()
        self.data["deployment"] = self.declaration(self.target)
        self.save_manifest()
        with self.assertRaises(ValueError):
            self.reconcile(commit_digest=preview["evidence_sha256"])
        self.assertEqual(len(deploy._read_history(self.root)), 1)

    def test_missing_manifest_and_wrong_sha(self):
        self.data["revision"] = self.old
        self.save_manifest()
        with self.assertRaises(ValueError):
            self.reconcile()
        self.manifest.unlink()
        with self.assertRaises(FileNotFoundError):
            self.reconcile()

    def test_rollback_identity_and_lock(self):
        with deploy.locked(self.home):
            with self.assertRaises(BlockingIOError):
                self.reconcile()
        (self.root/"previous").unlink()
        (self.root/"previous").symlink_to(self.root/"current")
        with self.assertRaises(ValueError):
            self.reconcile()

    def test_changed_release_identity_rejects_commit(self):
        preview = self.reconcile()
        path = self.root/"releases"/self.sha
        path.rename(path.with_name("old-active"))
        (path/"bin").mkdir(parents=True)
        for name in ("agent", "agent-mcp"):
            f = path/"bin"/name
            f.write_text("fixture")
            f.chmod(0o700)
        with self.assertRaises(ValueError):
            self.reconcile(commit_digest=preview["evidence_sha256"])

    def test_wrong_mcp_revision_and_busy_admission(self):
        with patch.object(repair, "live_probe", side_effect=ValueError("wrong revision")):
            with self.assertRaises(ValueError):
                self.reconcile()
        with patch.object(repair, "require_idle", side_effect=ValueError("busy")):
            with self.assertRaises(ValueError):
                self.reconcile()
        self.assertEqual(len(deploy._read_history(self.root)), 1)

    def test_history_conflict(self):
        deploy._write_history(self.root, deploy._read_history(self.root) +
                              [{"sha": self.sha, "identity": [1, 1]}])
        with self.assertRaises(ValueError):
            self.reconcile()

    def prepare_target(self):
        self.reconcile(commit_digest=self.reconcile()["evidence_sha256"])
        runner = self.root/"checkouts"/self.target/"broker-deploy.sh"
        runner.parent.mkdir(parents=True)
        (runner.parent / "ansible/tasks").mkdir(parents=True)
        (runner.parent / "ansible/tasks/verify.yml").write_text("fixture")
        (runner.parent / "ansible/publish-mcp.yml").write_text("fixture")
        runner.write_text("fixture")
        runner.chmod(0o700)
        return runner

    def refresh(self, digest, runner):
        return repair.refresh_declaration(self.home, self.sha, self.old, self.target,
            digest, home=self.home, manifest_path=self.manifest, run=runner)

    def target_runner(self, argv, **kwargs):
        if argv[0] == "git":
            self.calls.append(argv)
            if "ls-tree" in argv:
                return subprocess.CompletedProcess(argv, 0, b"ansible/tasks/verify.yml\0")
            if "cat-file" in argv:
                return subprocess.CompletedProcess(argv, 0, b"fixture")
            out = self.target if "rev-parse" in argv else ""
            return subprocess.CompletedProcess(argv, 0, out)
        if argv[0] == "sudo":
            self.calls.append(argv)
            self.data["deployment"] = self.declaration(self.target)
            self.save_manifest()
            return subprocess.CompletedProcess(argv, 0)
        return self.runner(argv, **kwargs)

    def test_changed_import_blocks_declaration_refresh(self):
        broker = self.prepare_target()
        (broker.parent / "ansible/tasks/verify.yml").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "differs from approved"):
            self.refresh(self.reconcile()["manifest_sha256"], self.target_runner)
        self.assertFalse(any(argv[0] == "sudo" for argv in self.calls))

    def test_transient_manifest_change_rejected_before_target_checks(self):
        self.prepare_target()
        digest = self.reconcile()["manifest_sha256"]
        approved = self.manifest.read_bytes()
        self.calls.clear()
        reads = chain([approved, approved + b" "], repeat(approved))
        with patch.object(repair, "trusted_manifest", side_effect=reads):
            with self.assertRaisesRegex(ValueError, "manifest changed"):
                self.refresh(digest, self.target_runner)
        self.assertEqual(self.calls, [])

    def test_guarded_declaration_only(self):
        self.prepare_target()
        digest = self.reconcile()["manifest_sha256"]
        history = (self.root/deploy.HISTORY).read_bytes()
        self.assertEqual(self.refresh(digest, self.target_runner)["deployment_started"], False)
        self.assertEqual(self.data["revision"], self.sha)
        self.assertEqual(self.data["deployment"]["revision"], self.target)
        self.assertEqual((self.root/deploy.HISTORY).read_bytes(), history)
        sudo = [argv for argv in self.calls if argv[0] == "sudo"]
        self.assertEqual(len(sudo), 1)
        self.assertIn(str(self.root / "checkouts" / self.target / "ansible/publish-mcp.yml"), sudo[0])
        self.assertIn("agentops_expected_manifest_sha256="+digest, sudo[0])
        with self.assertRaises(ValueError):
            self.refresh(digest, self.target_runner)
        self.assertEqual(self.refresh(self.reconcile()["manifest_sha256"], self.target_runner)["deployment_started"], False)
        self.assertEqual(sum(argv[0] == "sudo" for argv in self.calls), 1)

    def test_runner_permissions_rechecked_after_ancestry_probe(self):
        broker = self.prepare_target()
        digest = self.reconcile()["manifest_sha256"]

        def change_mode(argv, **kwargs):
            if "merge-base" in argv:
                broker.chmod(0o775)
            return self.target_runner(argv, **kwargs)

        with self.assertRaisesRegex(ValueError, "untrusted owner executable"):
            self.refresh(digest, change_mode)
        self.assertFalse(any(argv[0] == "sudo" for argv in self.calls))

    def test_unsafe_runner_refused(self):
        runner = self.prepare_target()
        runner.unlink()
        runner.symlink_to(self.entry)
        with self.assertRaises(ValueError):
            self.refresh(self.reconcile()["manifest_sha256"], self.target_runner)
        self.assertFalse(any(argv[0] == "sudo" for argv in self.calls))

    def test_full_history_preserved_before_rotation(self):
        history = deploy._read_history(self.root)
        history = [{"sha": f"{i:040x}", "identity": [i, i]} for i in range(31)] + history
        deploy._write_history(self.root, history)
        raw = (self.root/deploy.HISTORY).read_bytes()
        preview = self.reconcile()
        self.assertTrue(preview["history_rotation_required"])
        self.assertFalse(list(self.root.glob("reconciliation-history-*.json")))
        self.reconcile(commit_digest=preview["evidence_sha256"])
        backups = list(self.root.glob("reconciliation-history-*.json"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), raw)
        self.assertEqual(deploy._read_history(self.root)[:-1], history[1:])
        self.reconcile(commit_digest=preview["evidence_sha256"])
        self.assertEqual(len(list(self.root.glob("reconciliation-history-*.json"))), 1)

    def test_dirty_and_ancestor_mismatch_rejected(self):
        self.prepare_target()
        digest = self.reconcile()["manifest_sha256"]
        for arg in ("status", "merge-base"):
            def runner(argv, **kwargs):
                if argv[0] == "git" and arg in argv:
                    if arg == "status":
                        return subprocess.CompletedProcess(argv, 0, " M broker-deploy.sh")
                    raise subprocess.CalledProcessError(1, argv)
                return self.target_runner(argv, **kwargs)
            with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                self.refresh(digest, runner)
        self.assertFalse(any(argv[0] == "sudo" for argv in self.calls))
