"""Offline guardrails for this suite and its Python children."""
from pathlib import Path
import os
import socket
import sys
from urllib.parse import unquote, urlsplit

BLOCKED_COMMANDS = frozenset({
    "codex", "gh", "gway-remote", "gway-mcp-health-recovery", "lcd", "sound",
    "agent-alert", "ssh", "scp", "rsync", "curl", "wget", "tmux", "systemctl",
    "systemd-run", "journalctl", "sudo", "notify-send", "rpi-connect",
})
SYSTEM_ROOTS = tuple(Path(p) for p in (
    "/etc/gway-agent-ops", "/etc/gway-remote", "/etc/gway-mcp-providers",
    "/var/lib/gway-mcp-external-health", "/var/lib/gway-mcp-execution-health",
    "/var/lib/gway-mcp-cloud-repair", "/run/user", "/dev/snd",
))


def activate(root, old_home, checkout):
    """Prevent accidental host integrations; this is not an OS sandbox."""
    root, old_home, checkout = map(lambda p: Path(p).resolve(), (root, old_home, checkout))
    prefix = Path(sys.prefix).resolve()
    # Allow source and the test interpreter/venv, not user configs outside them.
    allowed = (root, checkout) + ((prefix,) if prefix != old_home else ())
    enabled = True

    def path_check(value):
        if not isinstance(value, (str, bytes, os.PathLike)):
            return
        raw = os.fsdecode(value)
        if raw.startswith("file:"):
            raw = unquote(urlsplit(raw).path)
        p = Path(os.path.abspath(raw))
        def denied(candidate):
            return (not any(candidate.is_relative_to(base) for base in allowed) and
                    (candidate.is_relative_to(old_home)
                     or any(candidate.is_relative_to(base) for base in SYSTEM_ROOTS)
                     or (candidate.parent == Path("/dev") and candidate.name.startswith(("i2c-", "gpiochip")))))

        if denied(p) or denied(Path(os.path.realpath(p))):
            raise PermissionError("AgentOps test isolation: host path denied")

    def hook(event, args):
        if not enabled:
            return
        if event in ("open", "os.listdir", "os.scandir", "sqlite3.connect",
                     "os.remove", "os.rmdir", "os.chmod", "os.mkdir"):
            path_check(args[0])
        elif event in ("os.rename", "os.link", "os.symlink"):
            path_check(args[0])
            path_check(args[1])
        elif event in ("subprocess.Popen", "os.exec", "os.posix_spawn"):
            exe = os.fsdecode(args[0])
            if Path(exe).name in BLOCKED_COMMANDS:
                raise PermissionError("AgentOps test isolation: live command denied")
            if "/" in exe:
                path_check(exe)
        elif event == "os.system":
            raise PermissionError("AgentOps test isolation: shell command denied")
        elif event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr",
                       "socket.getnameinfo"):
            raise PermissionError("AgentOps test isolation: network lookup denied")
        elif event in ("socket.connect", "socket.bind", "socket.sendto"):
            sock, address = args[:2]
            if sock.family != socket.AF_UNIX:
                raise PermissionError("AgentOps test isolation: network denied")
            # Unit tests use pathname Unix sockets in private temporary dirs.
            # Refuse kernel abstract sockets and every non-temporary socket.
            if not isinstance(address, (str, bytes)) or not os.fsdecode(address).startswith("/tmp/"):
                raise PermissionError("AgentOps test isolation: host socket denied")
            path_check(address)

    sys.addaudithook(hook)

    def disable():
        nonlocal enabled
        enabled = False

    return disable


def redirect_system_defaults(root):
    """Explicit substitutions for fixed OS defaults, after HOME is isolated."""
    from gway_agent_ops import coordination, mcp_health, mcp_recovery, node_readiness, runtime

    root = Path(root) / "host-fixtures"
    originals = []

    def replace(module, name, value):
        originals.append((module, name, getattr(module, name)))
        setattr(module, name, value)

    load_config = coordination.load_config
    paths = {coordination.CONFIG: root / "coordination.json",
             coordination.CANARY_CONFIG: root / "coordination-canary.json"}

    def fixture_config(path=coordination.CONFIG, **kwargs):
        return load_config(paths.get(Path(path), path), **kwargs)

    replace(coordination, "load_config", fixture_config)
    replace(runtime, "USER_RUNTIME_ROOT", root / "run-user")
    replace(node_readiness, "MANIFEST", root / "provider.json")
    replace(mcp_health, "PROJECTION", root / "external-health.json")
    replace(mcp_health, "EXECUTION", root / "execution-health.json")
    replace(mcp_health, "ROUTES", root / "repair-status.json")
    replace(mcp_health, "ROUTE_KEY", root / "repair.pub")
    replace(mcp_recovery, "POLICY", root / "repair-policy.json")

    def restore():
        for module, name, value in reversed(originals):
            setattr(module, name, value)

    return restore
