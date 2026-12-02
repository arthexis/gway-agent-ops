"""Reusable Linux slow-mode limits for trusted local compute commands.

A transient scope preserves argv, working directory and local environment.
This is resource control, not a security sandbox or remote execution API.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time

from .runtime import systemd_user_environment

DEFAULT_COMPUTE_CPU_PERCENT = 50
NICE = 19
WEIGHT = 10


def resource_properties(cpu_percent, *, service=False):
    if type(cpu_percent) is not int or not 1 <= cpu_percent <= 100:
        raise ValueError("invalid_slow_cpu_percent")
    props = [
        f"--property=CPUQuota={cpu_percent}%",
        f"--property=CPUWeight={WEIGHT}",
        f"--property=IOWeight={WEIGHT}",
    ]
    if service:
        props += [f"--property=Nice={NICE}", "--property=IOSchedulingClass=idle"]
    return props


def verify_cpu_limit(cpu_percent, *, root=Path("/sys/fs/cgroup"), membership=Path("/proc/self/cgroup")):
    """Require effective CPU limits, not merely successful systemd-run."""
    try:
        line = next(x for x in membership.read_text().splitlines() if x.startswith("0::/"))
        path = root / Path(line[3:]).relative_to("/")
        quota, period = (path / "cpu.max").read_text().split()
        weight = int((path / "cpu.weight").read_text())
        if quota == "max" or int(quota) <= 0 or int(period) <= 0:
            raise ValueError("unlimited")
        if int(quota) * 100 > cpu_percent * int(period) or not 1 <= weight <= WEIGHT:
            raise ValueError("limit_not_effective")
    except (OSError, ValueError, StopIteration) as exc:
        raise RuntimeError("slow_mode_cpu_limit_unverified") from exc
    # The user manager may lack I/O-controller delegation. Idle I/O class
    # still applies; do not pretend IOWeight is effective.
    if not (path / "io.weight").is_file():
        print("slow-mode: io.weight unavailable; using idle I/O scheduling", file=sys.stderr)
    else:
        try:
            values = dict(row.split() for row in (path / "io.weight").read_text().splitlines())
            if int(values["default"]) > WEIGHT:
                print("slow-mode: IOWeight not effective; using idle I/O scheduling", file=sys.stderr)
        except (OSError, ValueError, KeyError):
            print("slow-mode: IOWeight unverified; using idle I/O scheduling", file=sys.stderr)


def run_local(command, *, cpu_percent=None, wait_resources=0):
    """Run a caller-owned local command synchronously with verified CPU controls."""
    from . import background
    if not command or any(type(arg) is not str for arg in command) or not command[0]:
        raise ValueError("slow_mode_command_required")
    if type(wait_resources) is not int or not 0 <= wait_resources <= 3600:
        raise ValueError("invalid_resource_wait")
    _, _, owner = background._policy()
    if cpu_percent is None:
        cpu_percent = min(DEFAULT_COMPUTE_CPU_PERCENT, owner["worker_cpu_percent"])
    _, _, policy = background._policy({"worker_cpu_percent": cpu_percent})
    background._root()
    env = systemd_user_environment()
    end = time.monotonic() + wait_resources
    while True:
        reason = background._pressure(policy, Path.cwd() / "slow-mode")
        if reason is None:
            break
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("slow_mode_resource_pressure:" + reason)
        time.sleep(min(5, remaining))
    argv = [
        "systemd-run", "--user", "--scope", "--quiet",
        *resource_properties(cpu_percent),
        "ionice", "-c", "3", str(Path(sys.executable).absolute()),
        "-I", "-m", "gway_agent_ops.slow_mode", str(cpu_percent), *command,
    ]
    # Scope, rather than a service, preserves local argument and shell
    # semantics without systemd environment-variable expansion.
    result = subprocess.run(argv, env=env)
    return result.returncode if result.returncode >= 0 else 128-result.returncode


def _payload(cpu_percent, command):
    if not command:
        raise ValueError("slow_mode_command_required")
    resource_properties(cpu_percent)
    verify_cpu_limit(cpu_percent)
    current = os.nice(0)
    if current < NICE:
        os.nice(NICE-current)
    if os.nice(0) < NICE:
        raise RuntimeError("slow_mode_nice_unverified")
    os.execvpe(command[0], command, os.environ)


if __name__ == "__main__":
    try:
        _payload(int(sys.argv[1]), sys.argv[2:])
    except (ValueError, OSError, RuntimeError, IndexError) as exc:
        print(f"slow-mode: {exc}", file=sys.stderr)
        sys.exit(1)
