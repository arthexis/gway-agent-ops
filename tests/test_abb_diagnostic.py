"""Exercise ABB policy with synthetic metrics, cgroups and processes only."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import subprocess
import importlib.util


def load(name):
    path = Path(__file__).resolve().parents[1] / "packaging" / "abb" / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


c = load("controller")
w = load("worker")
GOOD = dict(available_mib=2400, load=0.28, free_mib=40000, active=sorted(c.ROLES))


class Diagnostics(unittest.TestCase):
    def test_host_operation_and_authority(self):
        key = "a"*32
        policy = {"environment": "production", "machine_id": key}
        valid = ["ocpp-abb-1", key, policy, "diagnose", 0]
        c.authorize(*valid)
        for i, values in [(0, ["gway-001", "gway-002", "gway-005", "ocpp-abb-10"]),
                          (1, ["b"*32]), (2, [dict(policy, environment="qa")]),
                          (3, ["deploy", "maintain", "build", "test", "issue", "shell"]),
                          (4, [1000])]:
            for value in values:
                args = valid.copy()
                args[i] = value
                with self.assertRaises(ValueError):
                    c.authorize(*args)

    def test_pressure(self):
        c.headroom(**GOOD)
        for key, value in [("load", 1), ("load", float("nan")), ("free_mib", 8191),
                           ("available_mib", 1791), ("active", [])]:
            with self.assertRaises(ValueError):
                c.headroom(**dict(GOOD, **{key: value}))

    def test_fixed_service(self):
        argv = c.command("/dev/nvme0n1", "259:0", GOOD, "f"*64, 901, 901, "10.0.0.1")
        for setting in ["User=abb-agent", "CPUQuota=25%", "MemoryMax=512M",
                        "IOWriteBandwidthMax=/dev/nvme0n1 1M", "Restart=no",
                        "RuntimeMaxSec=180s", "KillMode=control-group",
                        "ProtectSystem=strict", "IPAddressDeny=any"]:
            self.assertIn("--property=" + setting, argv)
        self.assertIn("--unit=abb-diagnostic.service", argv)
        self.assertEqual(set(c.ENV), {"PATH", "LC_ALL"})

    def test_kernel_limits_required(self):
        with tempfile.TemporaryDirectory() as directory:
            group = Path(directory)
            for name, value in {"cpu.max": "25000 100000", "memory.max": "536870912",
                                "memory.swap.max": "0", "pids.max": "32",
                                "io.max": "259:0 rbps=4194304 wbps=1048576"}.items():
                (group / name).write_text(value)
            w.check_caps(group, "259:0")
            for name, value in [("cpu.max", "max 100000"), ("memory.max", "536870913"),
                                ("io.max", "259:0 rbps=4194304 wbps=max")]:
                path = group / name
                original = path.read_text()
                path.write_text(value)
                with self.assertRaises(ValueError):
                    w.check_caps(group, "259:0")
                path.write_text(original)

    def test_no_launch_on_status_or_cancel(self):
        with patch.object(c, "policy_for", return_value={"units": {}}), \
                patch.object(c, "snapshot", return_value=GOOD), patch.object(c, "idle"), \
                patch.object(c, "control") as ctl, patch.object(c, "launch") as launch:
            c.idle.return_value = True
            self.assertIn("dashboard", c.main("status"))
            c.main("cancel")
            ctl.assert_called_once_with("stop", c.UNIT)
            launch.assert_not_called()

    def test_lifecycle(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(c, "STORE", Path(directory)), \
                patch.object(c, "JOB", Path(directory) / "job"), \
                patch.object(c, "idle", return_value=False) as idle, \
                patch.object(c.os, "chown"), patch.object(c, "control") as ctl, \
                patch.object(c.subprocess, "Popen") as spawn, \
                patch.object(c, "snapshot", return_value=dict(GOOD, load=2)):
            account = Mock()
            with self.assertRaises(ValueError):
                c.launch([], account, {})
            spawn.assert_not_called()
            idle.return_value = True
            proc = spawn.return_value.__enter__.return_value
            proc.wait.return_value = 0
            proc.stdout.read.return_value = b"normal\n"
            c.JOB.mkdir()
            (c.JOB / "stale").touch()
            self.assertEqual(c.launch([], account, {}), "normal")
            self.assertFalse(c.JOB.exists())
            proc.stdout.read.return_value = b"secret"
            with self.assertRaises(ValueError):
                c.launch([], account, {})
            self.assertFalse(c.JOB.exists())
            proc.wait.side_effect = subprocess.TimeoutExpired("fixture", 5)
            proc.poll.return_value = None
            with self.assertRaises(ValueError):
                c.launch([], account, {})
            ctl.assert_called_once_with("stop", c.UNIT)
            self.assertFalse(c.JOB.exists())
