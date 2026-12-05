import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from gway_agent_ops import codex_budget as b


class QuotaIndexTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "sessions"
        self.root.mkdir()
        self.cache = Path(tmp.name) / "cache"
        self.file = self.root / "one.jsonl"
        self.now = datetime.now(timezone.utc)

    def event(self, used, at=None):
        return json.dumps({"type": "event_msg", "timestamp": (at or self.now).isoformat(),
                           "payload": {"type": "token_count", "rate_limits": {
                               "primary": {"used_percent": used, "window_minutes": 300}}}}) + "\n"

    def read(self):
        return b.read_display_budgets(self.root, cache_dir=self.cache)

    def test_warm_index_and_source_equivalence(self):
        self.file.write_text(self.event(25))
        expected = b.read_budgets(self.root)
        self.assertEqual(self.read(), expected)
        with patch.object(b, "_scan_file", side_effect=AssertionError("unchanged file reread")):
            self.assertEqual(self.read(), expected)
        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o700)
        index = self.cache / "quota-v1.json"
        self.assertEqual(index.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("token_count", index.read_text())

    def test_append_truncate_replace_and_delete(self):
        self.file.write_text(self.event(25))
        self.read()
        with self.file.open("a") as stream:
            stream.write(self.event(50, self.now + timedelta(microseconds=1)))
        self.assertEqual(self.read(), b.read_budgets(self.root))
        self.file.write_text(self.event(65))
        self.assertEqual(self.read(), b.read_budgets(self.root))
        replacement = self.root / "new"
        replacement.write_text(self.event(70))
        os.replace(replacement, self.file)
        self.assertEqual(self.read(), b.read_budgets(self.root))
        self.file.unlink()
        self.assertEqual(self.read(), b.read_budgets(self.root))

    def test_expiry_recomputed_without_rescan(self):
        self.file.write_text(self.event(25))
        self.assertTrue(self.read()["five_hour"]["available"])
        now = self.now + timedelta(hours=2)
        with patch.object(b, "datetime") as clock, patch.object(
                b, "_scan_file", side_effect=AssertionError("expired file reread")):
            clock.now.return_value = now
            self.assertFalse(self.read()["five_hour"]["available"])

    def test_corrupt_index_falls_back_and_repairs(self):
        self.file.write_text(self.event(25))
        expected = self.read()
        (self.cache / "quota-v1.json").write_text("{broken")
        self.assertEqual(self.read(), expected)
        with patch.object(b, "_scan_file", side_effect=AssertionError("not repaired")):
            self.assertEqual(self.read(), expected)

    def test_unsafe_cache_directory_falls_back(self):
        self.file.write_text(self.event(25))
        self.cache.mkdir(mode=0o755)
        self.cache.chmod(0o755)
        self.assertEqual(self.read(), b.read_budgets(self.root))
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_different_session_root_does_not_share_values(self):
        self.file.write_text(self.event(25))
        self.read()
        other = self.root.parent / "other"
        other.mkdir()
        (other / self.file.name).write_text(self.event(80))
        self.assertEqual(b.read_display_budgets(other, cache_dir=self.cache), b.read_budgets(other))

    def test_authoritative_reader_does_not_create_index(self):
        self.file.write_text(self.event(25))
        self.assertTrue(b.read_budgets(self.root)["five_hour"]["available"])
        self.assertFalse(self.cache.exists())
