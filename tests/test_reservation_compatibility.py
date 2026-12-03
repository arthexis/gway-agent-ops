"""Stable path contract; optional cross-project acceptance without network in CI."""
import sys
from types import ModuleType
from pathlib import Path
from unittest.mock import patch

import pytest

from gway_agent_ops.capacity import repo_lock


def test_shared_reservation_adapter_uses_exact_legacy_path(tmp_path):
    package = ModuleType("gway_reserve")
    package.__path__ = []
    core = ModuleType("gway_reserve.core")
    import hashlib
    core.repo_lock = lambda root, repo: Path(root) / (
        "execution-repo-" + hashlib.sha256(repo.casefold().encode()).hexdigest()[:24] + ".lock")
    with patch.dict(sys.modules, {"gway_reserve": package, "gway_reserve.core": core}):
        assert repo_lock(tmp_path, "Arthexis/Example#7") == core.repo_lock(tmp_path, "arthexis/example")
        core.repo_lock = lambda root, repo: Path(root) / "wrong.lock"
        with pytest.raises(ValueError, match="contract_mismatch"):
            repo_lock(tmp_path, "arthexis/example#7")
