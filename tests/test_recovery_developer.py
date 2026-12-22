import hashlib
import io
from pathlib import Path
import runpy
import unittest


PROFILE = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                             "recovery/group-developer-continuation.py"))
KEY = hashlib.sha256(b"fixture").hexdigest()


class DeveloperRecovery(unittest.TestCase):
    def test_session_content(self):
        result = PROFILE["session_digest"]({KEY: KEY}, [(KEY, io.BytesIO(b"fixture"))])
        self.assertEqual(len(result), 64)

    def test_missing_extra_repeated_changed(self):
        for items in ([], [(KEY, io.BytesIO(b"bad"))], [(KEY, io.BytesIO(b"fixture"))] * 2,
                      [("0" * 64, io.BytesIO())]):
            self.assertRaises(ValueError, PROFILE["session_digest"], {KEY: KEY}, items)
