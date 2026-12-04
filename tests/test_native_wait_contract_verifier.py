import importlib.util
from pathlib import Path
import subprocess
from unittest.mock import patch
import pytest

spec = importlib.util.spec_from_file_location('contract_verifier', Path(__file__).parents[1] / 'scripts/verify_native_wait_contract.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_equal_and_divergent(tmp_path):
    with patch.object(module.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, b'fixture')) as run:
        assert len(set(module.verify(tmp_path).values())) == 1
        assert run.call_count == 3
    with patch.object(module.subprocess, 'run', side_effect=[subprocess.CompletedProcess([], 0, x) for x in (b'a', b'a', b'b')]):
        with pytest.raises(ValueError, match='divergence'):
            module.verify(tmp_path)


def test_missing_ref_fails_closed(tmp_path):
    with patch.object(module.subprocess, 'run', side_effect=subprocess.CalledProcessError(128, 'git')):
        with pytest.raises(subprocess.CalledProcessError):
            module.verify(tmp_path)
