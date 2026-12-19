"""Fake proc identities only; no agent, process signal or receipt mutation."""
import tempfile
from pathlib import Path
import unittest

from gway_agent_ops.writer_reconciliation import classify,process_identity


class WriterIdentityTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root=Path(t.name)
        self.boot=self.root/"sys/kernel/random/boot_id"
        self.boot.parent.mkdir(parents=True)
        self.boot.write_text("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee\n")
        self.folder=self.root/"123"
        self.folder.mkdir()
        self.stat=self.folder/"stat"
        self.set_ticks(100)
        self.record={"pid":123,"process_identity":process_identity(123,self.root)}

    def set_ticks(self,n):
        self.stat.write_text("123 (fixture ) name) S "+"0 "*18+str(n)+" 0\n")

    def test_live_then_reused_and_missing(self):
        self.assertEqual(classify(self.record,self.root),"process_identity_present")
        self.set_ticks(101)
        self.assertEqual(classify(self.record,self.root),"process_identity_changed_descendants_unproven")
        self.stat.unlink()
        self.assertEqual(classify(self.record,self.root),"process_missing_descendants_unproven")

    def test_boot_change_and_legacy(self):
        self.boot.write_text("aaaaaaaa-bbbb-cccc-dddd-ffffffffffff\n")
        self.assertEqual(classify(self.record,self.root),"process_identity_changed_descendants_unproven")
        self.assertEqual(classify({"pid":123},self.root),"legacy_identity_unproven")

    def test_malformed_proc_fails_closed(self):
        self.stat.write_text("invalid")
        self.assertEqual(classify(self.record,self.root),"process_observation_unavailable")
