#!/usr/bin/python3 -I
"""Local root entry point. Install only as documented in docs/abb.md."""
import fcntl
import ipaddress
import json
import math
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import stat
import subprocess
import sys

HOST = "ocpp-abb-1"
USER = "abb-agent"
UNIT = "abb-diagnostic.service"
ROOT = Path("/opt/abb-diagnostic")
STORE = Path("/var/lib/abb-scratch")
JOB = STORE / "job"
CONF = Path("/etc/abb-diagnostic")
ROLES = {"csms", "collector", "ingest", "dashboard", "arthexis", "nginx"}
MIB = 1024**2
ENV = {"PATH": "/usr/bin", "LC_ALL": "C"}


def require(ok):
    if not ok:
        raise ValueError("refused")


def authorize(host, machine, policy, operation, uid):
    require(host == HOST and re.fullmatch("[0-9a-f]{32}", machine)
            and machine == policy["machine_id"])
    require(policy["environment"] == "production")
    require(operation in {"status", "diagnose", "cancel"})
    # Local OS authorization (exact sudoers commands). No caller-supplied claims.
    require(uid == 0)


def trusted(path, kind):
    info = path.lstat()
    require(kind(info.st_mode) and not info.st_uid and not info.st_mode & 0o022)


def policy_for(operation):
    trusted(CONF, stat.S_ISDIR)
    path = CONF / "policy.json"
    trusted(path, stat.S_ISREG)
    policy = json.loads(path.read_text())
    authorize(socket.gethostname(), Path("/etc/machine-id").read_text().strip(),
              policy, operation, os.geteuid())
    return policy


def control(*args):
    return subprocess.check_output(
        ["/usr/bin/systemctl", *args], env=ENV, timeout=12,
        stderr=subprocess.DEVNULL, text=True).strip()


def snapshot(units):
    require(set(units) == ROLES and len(set(units.values())) == len(ROLES))
    require(all(re.fullmatch(r"[a-zA-Z0-9_.@-]+\.service", u)
                and not u.startswith("-") for u in units.values()))
    # is-active can succeed when just ONE unit is active. Preserve the
    # per-role result for local status even if none is active (exit 3).
    try:
        states = control("is-active", *units.values()).splitlines()
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 3 or not isinstance(exc.output, str):
            raise
        states = exc.output.splitlines()
        require("active" not in states)
    require(len(states) == len(ROLES))
    active = sorted(role for role, state in zip(units, states) if state == "active")
    memory = Path("/proc/meminfo").read_text()
    available = int(re.search(r"^MemAvailable:\s+(\d+) kB$", memory, re.M)[1])
    return dict(available_mib=available // 1024, load=os.getloadavg()[0],
                free_mib=shutil.disk_usage("/").free // MIB,
                active=active)


def headroom(available_mib, load, free_mib, active):
    require(available_mib >= 1792 and math.isfinite(load) and 0 <= load < 1
            and free_mib >= 8192 and active == sorted(ROLES))


def storage():
    trusted(STORE, stat.S_ISDIR)
    trusted(ROOT, stat.S_ISDIR)
    # Dedicated small filesystem, never fall back to the host root.
    dev = STORE.stat().st_dev
    require(STORE.is_mount() and dev != STORE.parent.stat().st_dev)
    require(64*MIB <= shutil.disk_usage(STORE).total <= 256*MIB)
    disks = set()
    for device in (dev, ROOT.stat().st_dev):
        link = Path(f"/sys/dev/block/{os.major(device)}:{os.minor(device)}")
        part = link.resolve(strict=True)
        require((part / "partition").is_file())
        disks.add(part.parent)
    require(len(disks) == 1)
    disk = disks.pop()
    require(re.fullmatch(r"nvme\d+n\d+", disk.name)
            and (disk / "queue/rotational").read_text().strip() == "0")
    return "/dev/" + disk.name, (disk / "dev").read_text().strip()


def command(device, numbers, facts, digest, uid, gid, proxy):
    proxy = ipaddress.IPv4Address(proxy)
    require(not (proxy.is_loopback or proxy.is_multicast or proxy.is_unspecified))
    require(re.fullmatch("[0-9a-f]{64}", digest))
    props = [
        f"User={USER}", f"Group={USER}", "UMask=0077", "Restart=no",
        "KillMode=control-group", "TimeoutStopSec=5s", "RuntimeMaxSec=180s",
        "MemoryHigh=384M", "MemoryMax=512M", "MemorySwapMax=0",
        "CPUQuota=25%", "CPUWeight=1", "TasksMax=32", "Nice=19",
        "IOWeight=1", "IOSchedulingClass=idle", "OOMScoreAdjust=900",
        f"IOReadBandwidthMax={device} 4M", f"IOWriteBandwidthMax={device} 1M",
        f"RootDirectory={ROOT}", f"BindPaths={JOB}:/work",
        "MountAPIVFS=yes", "WorkingDirectory=/work", "ReadWritePaths=/work",
        "ProtectSystem=strict", "ProtectHome=yes", "NoNewPrivileges=yes",
        "PrivateDevices=yes", "PrivateIPC=yes", "ProtectProc=invisible",
        "ProtectKernelTunables=yes", "ProtectControlGroups=yes",
        "CapabilityBoundingSet=", "RestrictSUIDSGID=yes", "LimitCORE=0",
        "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX",
        "IPAddressDeny=any", f"IPAddressAllow={proxy}/32",
        "LoadCredential=identity:/etc/abb-diagnostic/identity",
    ]
    return ["/usr/bin/systemd-run", "--quiet", "--pipe", "--wait", "--collect",
            "--unit=" + UNIT, *("--property=" + p for p in props),
            "/usr/bin/python3", "-IB", "/worker.py", numbers, digest,
            str(uid), str(gid), str(proxy), json.dumps(facts, allow_nan=False)]


def clean():
    require(shutil.rmtree.avoids_symlink_attacks)
    if JOB.exists():
        shutil.rmtree(JOB)


def idle():
    return control("show", "--property=ActiveState", "--value", UNIT) in (
        "inactive", "failed")


def launch(argv, account, units):
    require(idle())
    clean()
    require(shutil.disk_usage(STORE).free >= 48*MIB)
    JOB.mkdir(mode=0o700)
    try:
        os.chown(JOB, account.pw_uid, account.pw_gid)
        with subprocess.Popen(argv, env=ENV, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                for _ in range(40):
                    try:
                        code = proc.wait(timeout=5)
                        require(code == 0)
                        result = proc.stdout.read(32)
                        require(result in (b"normal\n", b"review\n", b"insufficient\n"))
                        return result.decode().strip()
                    except subprocess.TimeoutExpired:
                        headroom(**snapshot(units))
                raise TimeoutError
            finally:
                if proc.poll() is None:
                    try:
                        control("stop", UNIT)
                    finally:
                        proc.kill()
    finally:
        if idle():
            clean()


def main(operation):
    policy = policy_for(operation)
    if operation == "cancel":
        control("stop", UNIT)
        return "stopped"
    units = policy["units"]
    if operation == "status":
        facts = snapshot(units)
        return json.dumps(dict(facts, idle=idle(),
                               not_active=sorted(ROLES.difference(facts["active"]))))
    with open("/run/abb-diagnostic.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        facts = snapshot(units)
        headroom(**facts)
        account = pwd.getpwnam(USER)
        require(account.pw_uid and account.pw_gid
                and account.pw_shell == "/usr/sbin/nologin"
                and os.getgrouplist(USER, account.pw_gid) == [account.pw_gid])
        identity = CONF / "identity"
        trusted(identity, stat.S_ISREG)
        require(identity.stat().st_mode & 0o077 == 0 and identity.stat().st_size)
        argv = command(*storage(), facts, policy["codex_sha256"],
                       account.pw_uid, account.pw_gid, policy["proxy_ipv4"])
        return launch(argv, account, units)


if __name__ == "__main__":
    try:
        _, action = sys.argv
        print(main(action))
    except (Exception, KeyboardInterrupt):
        sys.exit("ABB diagnostic unavailable or refused")
