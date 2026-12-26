"""Real prune and interrupted release writers on disposable owner state."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from gway_agent_ops import release_effect as effect, release_state, release_retention


class EffectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        with release_state.locked(self.home) as root:
            self.root = root
            self.release = root / "releases" / ("a"*40)
            self.release.mkdir(parents=True)
        self.receipt = self.root / effect.RETURNED

    def test_no_authority_without_owner(self):
        with self.assertRaises(ValueError):
            effect.begin(self.root, "prune", [self.release.name])
        with release_state.locked(self.home) as root:
            returned = effect.begin(root, "install", ["b"*40])
        with self.assertRaises(ValueError):
            returned()
        self.assertFalse(self.receipt.exists())

    def test_prune_intent_before_write_and_readback(self):
        info = self.release.stat()
        report = dict(errors=[], candidates=[dict(name=self.release.name,
                      identity=[info.st_dev, info.st_ino])])
        original = release_retention.shutil.rmtree

        def delete(path):
            pending, = self.root.glob(effect.PENDING + "*")
            self.assertEqual(json.loads(pending.read_bytes())["targets"], [self.release.name])
            self.assertFalse(self.receipt.exists())
            with self.assertRaises(BlockingIOError), release_state.locked(self.home):
                self.fail("writer crossed transaction")
            original(path)

        with patch.object(release_retention, "retention_plan", return_value=report), \
                patch.object(release_retention, "release_for", return_value=None), \
                patch.object(release_retention.shutil, "rmtree", side_effect=delete):
            release_retention.prune(home=self.home)
            self.assertFalse(list(self.root.glob(effect.PENDING + "*")))
            release_retention.prune(home=self.home, apply=True)
        self.assertFalse(self.release.exists())
        self.assertEqual(json.loads(self.receipt.read_bytes())["operation"], "prune")
        self.assertFalse(list(self.root.glob(effect.PENDING + "*")))

    def test_crash_not_settled_by_later_writer(self):
        script = """from gway_agent_ops import release_state, release_effect
import os, sys
with release_state.locked(sys.argv[1]) as root:
    release_effect.begin(root, 'publish', ['c'*40, 'd'*40])
    os._exit(72)
"""
        run = subprocess.run([sys.executable, "-B", "-c", script, str(self.home)],
                             cwd=Path(__file__).resolve().parents[1], timeout=10)
        self.assertEqual(run.returncode, 72)
        pending, = self.root.glob(effect.PENDING + "*")
        raw = pending.read_bytes()
        with release_state.locked(self.home) as root:
            effect.begin(root, "reconcile", ["a"*40, "b"*40])()
        self.assertEqual(pending.read_bytes(), raw)
        self.assertNotEqual(self.receipt.read_bytes(), raw)


    def test_prior_events_survive_and_torn_tail_fails(self):
        with release_state.locked(self.home) as root:
            log = root / ".release-events-v1"
            effect.begin(root, "publish", ["a"*40])()
            first = log.read_bytes()
            effect.begin(root, "reconcile", ["b"*40])()
            self.assertTrue(log.read_bytes().startswith(first))
            rows = list(map(json.loads, log.read_bytes().splitlines()))
            self.assertEqual([r["seq"] for r in rows], [1, 2, 3, 4])
            self.assertEqual([r["kind"] for r in rows], ["intent", "returned"]*2)
            with log.open("ab") as stream:
                stream.write(b"{")
            with self.assertRaises(ValueError):
                effect.begin(root, "publish", ["c"*40])
