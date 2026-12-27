"""Exercise ABB policy with synthetic metrics, cgroups and processes only."""
from pathlib import Path
import hashlib
import json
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

    def test_worker_pin_and_environment(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(w.os, "getuid", return_value=901), \
                patch.object(w.os, "getgid", return_value=901), \
                patch.object(w.os, "getgroups", return_value=[901]), \
                patch.object(w, "check_caps"), \
                patch.object(w, "BINARY", Path(directory) / "binary"), \
                patch.object(w, "RESULT", Path(directory) / "result"), \
                patch.dict(w.os.environ, CREDENTIALS_DIRECTORY=directory, GH_TOKEN="unrelated"), \
                patch.object(w.subprocess, "run") as run, \
                patch.object(w.subprocess, "check_output") as version, \
                patch("builtins.print") as report:
            w.BINARY.write_bytes(b"fixture")
            digest = hashlib.sha256(b"fixture").hexdigest()
            (Path(directory) / "identity").write_text("fixture-identity")
            args = ["901", "901", "10.0.0.1", "{}"]
            with self.assertRaises(ValueError):
                w.execute("259:0", "0"*64, *args)
            version.assert_not_called()
            version.return_value = "codex-cli 0.180.0"
            with self.assertRaises(ValueError):
                w.execute("259:0", digest, *args)
            run.assert_not_called()
            version.return_value = "codex-cli 0.179.0"
            w.RESULT.write_text("review")
            w.execute("259:0", digest, *args)
            report.assert_called_once_with("review")
            argv = run.call_args.args[0]
            self.assertEqual(argv[argv.index("--sandbox")+1], "read-only")
            self.assertNotIn("fixture-identity", str(argv))
            self.assertNotIn("GH_TOKEN", run.call_args.kwargs["env"])
            self.assertNotIn("CODEX_API_KEY", version.call_args.kwargs["env"])

    def test_scratch_missing_or_over_quota(self):
        with patch.object(c, "trusted"), patch.object(c, "STORE") as store, \
                patch.object(c.shutil, "disk_usage") as usage:
            store.is_mount.return_value = False
            with self.assertRaises(ValueError):
                c.storage()
            store.is_mount.return_value = True
            usage.return_value.total = 257*c.MIB
            with self.assertRaises(ValueError):
                c.storage()

    def test_degraded_status_is_local_and_never_authorizes_execution(self):
        units = {role: f"host-private-{role}.service" for role in sorted(c.ROLES)}
        mixed = "\n".join("failed" if role == "csms" else "active" for role in units)
        down = subprocess.CalledProcessError(3, ["fixture"], output="inactive\n" * len(units))
        for report, missing in [(mixed, ["csms"]), (down, sorted(units))]:
            with patch.object(c, "policy_for", return_value={"units": units}), \
                    patch.object(c, "control", side_effect=[report, report]), \
                    patch.object(c, "idle", return_value=True), \
                    patch.object(c, "launch") as launch:
                raw = c.main("status")
                self.assertEqual(json.loads(raw)["not_active"], missing)
                self.assertNotIn("host-private", raw)
                with tempfile.TemporaryFile() as lock, patch.object(c, "open", return_value=lock):
                    with self.assertRaises(ValueError):
                        c.main("diagnose")
                launch.assert_not_called()

    def test_partial_service_report_is_refused(self):
        units = {role: role + ".service" for role in c.ROLES}
        with patch.object(c, "control", return_value="active"):
            with self.assertRaises(ValueError):
                c.snapshot(units)
