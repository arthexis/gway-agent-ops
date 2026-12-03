import json
from pathlib import Path
import sys
from unittest.mock import patch

import pytest
from gway_agent_ops import reservation_bundle as b


def test_exact_upstream_snapshot():
    assert b.verify() == {"repository": "arthexis/gway-reserve", "revision": b.REVISION, "verified": True}


def test_modified_snapshot_is_rejected(tmp_path):
    import gway_reserve
    root = Path(gway_reserve.__file__).parent
    for name in (*b.FILES, "PIN.json"):
        (tmp_path/name).write_bytes((root/name).read_bytes())
    with patch("gway_agent_ops.reservation_bundle.importlib.resources.files", return_value=tmp_path):
        assert b.verify()["verified"]
        (tmp_path/"core.py").write_bytes(b"changed")
        with pytest.raises(ValueError, match="blob_mismatch"):
            b.verify()
