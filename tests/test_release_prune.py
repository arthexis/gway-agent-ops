"""Agent Ops retention uses its canonical installer lock and preserves data."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from gway_agent_ops import release_deploy


class AgentPruneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.root = self.home / ".local/share/gway-agent-ops"
        self.releases = self.root / "releases"
        self.releases.mkdir(parents=True)
        self.bin = self.home / ".local/bin"
        self.bin.mkdir(parents=True)
        self.current, self.previous, self.old = ["a"*40, "b"*40, "c"*40]
        for name in (self.current, self.previous, self.old):
            exe = self.releases / name / "bin/agent"
            exe.parent.mkdir(parents=True)
            exe.write_text("#!/bin/sh\nexit 0\n")
            exe.chmod(0o755)
        (self.root / "current").symlink_to(self.releases / self.current)
        (self.root / "previous").symlink_to(self.releases / self.previous)
        (self.bin / "agent").symlink_to(self.releases / self.current / "bin/agent")

        self.records = []
        for name in (self.old, self.previous, self.current):
            info = (self.releases / name).stat()
            self.records.append({"sha": name, "identity": [info.st_dev, info.st_ino]})
        release_deploy._write_history(self.root, self.records)

    def wrapper(self, *args, code=0):
        script = Path(__file__).resolve().parents[1] / "deploy.sh"
        result = subprocess.run(["sh", str(script), *args], cwd=self.home,
                                env={**os.environ, "HOME": str(self.home)},
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, code, result.stderr)
        return result.stdout

    def test_public_wrapper(self):
        self.assertIn("dry-run", self.wrapper("--prune"))
        for flags in ([], ["--dry-run"]):
            preview = json.loads(self.wrapper("--prune", "--json", *flags))
            self.assertTrue(preview["dry_run"])
            self.assertEqual([c["name"] for c in preview["candidates"]], [self.old])
        self.assertTrue((self.releases / self.old).exists())
        self.assertIn("Deleted 1 release", self.wrapper("--prune", "--apply"))
        self.assertFalse((self.releases / self.old).exists())
        self.assertTrue((self.releases / self.current).exists())
        self.assertTrue((self.releases / self.previous).exists())

    def test_invalid_modes_never_apply(self):
        for args in (["--apply"], ["--prune", "--apply", "--dry-run"],
                     ["--prune", "--apply", "--publish-mcp"],
                     ["--prune", "--apply", "--verify-live-mcp"],
                     ["--prune", "--apply", "--expected-sha", self.current],
                     ["--prune", "--app"]):
            self.wrapper(*args, code=2)
            self.assertTrue((self.releases / self.old).exists())

    def test_missing_invalid_or_stale_evidence_blocks_apply(self):
        history = self.root / release_deploy.HISTORY
        history.unlink()
        for records in (None, [], self.records[:-1], self.records[::-1],
                        self.records + self.records, [self.records[0], self.records[-1]]):
            if records is not None:
                release_deploy._write_history(self.root, records)
            report = release_deploy.prune(home=self.home, apply=True)
            self.assertEqual(report["status"], "blocked")
            self.assertEqual(report["deleted"], [])
        history.write_text("[]")
        result = json.loads(self.wrapper("--prune", "--apply", "--json", code=1))
        self.assertEqual(result["status"], "blocked")
        self.assertTrue((self.releases / self.old).exists())

    def test_unverified_or_replaced_candidate_is_protected(self):
        self.records[0]["identity"] = [0, 0]
        for records in (self.records, self.records[1:]):
            release_deploy._write_history(self.root, records)
            result = release_deploy.prune(home=self.home, apply=True)
            self.assertEqual(result["deleted"], [])
            self.assertIn({"name": self.old, "reasons": ["unverified"]}, result["protected"])
            self.assertTrue((self.releases / self.old).exists())

    def test_dry_run_apply_and_data_preservation(self):
        history = self.root / release_deploy.HISTORY
        original = history.read_bytes()
        preview = release_deploy.prune(home=self.home)
        self.assertEqual(preview["status"], "candidates_ready")
        self.assertTrue((self.releases / self.old).exists())
        self.assertEqual({x["name"] for x in preview["candidates"]}, {self.old})
        receipt = release_deploy.prune(home=self.home, apply=True)
        self.assertEqual(receipt["deleted"], [self.old])
        self.assertTrue((self.releases / self.current).exists())
        self.assertTrue((self.releases / self.previous).exists())
        self.assertEqual(history.read_bytes(), original)

    def test_protected_cli_and_previous(self):
        (self.bin / "agent").unlink()
        (self.bin / "agent").symlink_to(self.releases / self.old / "bin/agent")
        report = release_deploy.prune(home=self.home, apply=True)
        self.assertNotIn(self.old, report["deleted"])
        self.assertTrue((self.releases / self.old).exists())

    def test_unknown_name_blocks(self):
        (self.releases / ".staging-incomplete").mkdir()
        report = release_deploy.prune(home=self.home, apply=True)
        self.assertEqual(report["deleted"], [])
        self.assertEqual(report["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
