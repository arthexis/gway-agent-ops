"""Owner-side MCP publication and independent verification of an active provider."""
import json
from pathlib import Path
import re
import subprocess
import sys

from .release_policy import SHA, approved_input

PLAYBOOK = "ansible/publish-mcp.yml"
PROTOCOL = "2025-03-26"
MANIFEST_DIGEST = re.compile(r"[0-9a-f]{64}")


def verify_playbook(source, sha, *, run=subprocess.run):
    """Verify the entry point and its flat task directory against the approved tree."""
    approved_input(source, sha, PLAYBOOK, run=run)
    directory = source / "ansible/tasks"
    result = run(["git", "-C", str(source), "ls-tree", "-r", "--name-only", "-z",
                  sha, "--", "ansible/tasks"], check=True, capture_output=True, timeout=20)
    tracked = {name.decode() for name in result.stdout.split(b"\0") if name}
    if directory.is_symlink():
        raise ValueError("unsafe publication task directory")
    # Older approved broker checkouts have only the standalone playbook.
    if not tracked and not directory.exists():
        return
    if not directory.is_dir() or directory.resolve(strict=True) != directory:
        raise ValueError("missing or unsafe publication task directory")
    actual = {str(path.relative_to(source)) for path in directory.iterdir()}
    if actual != tracked:
        raise ValueError("publication task inventory differs from approved revision")
    for relative in sorted(tracked):
        approved_input(source, sha, relative, run=run)


def provider_fields(launcher_root, revision):
    """Common fields only. Broker metadata is managed independently."""
    if not SHA.fullmatch(revision or ""):
        raise ValueError("release must be a pinned SHA directory")
    executable = str(launcher_root / "bin/agent-mcp")
    return {"source_id": "agentops", "revision": revision,
            "executable": executable, "argv": [executable]}


def broker_declaration(root, revision):
    if not SHA.fullmatch(revision or ""):
        raise ValueError("invalid broker revision")
    checkout = root / "checkouts" / revision
    return {"schema": 1, "revision": revision, "checkout": str(checkout),
            "runner": str(checkout / "broker-deploy.sh")}


def publish_mcp(source, home, sha, *, run=subprocess.run, verify_live=False,
                target_sha=None, expected_manifest_sha256=None):
    """Invoke the verified playbook. A guarded refresh never changes the active SHA."""
    if not SHA.fullmatch(sha or ""):
        raise ValueError("invalid active revision")
    refresh = target_sha is not None or expected_manifest_sha256 is not None
    root = home / ".local/share/gway-agent-ops"
    broker = broker_declaration(root, target_sha if refresh else sha)
    pinned = source == Path(broker["checkout"])
    if refresh and not (pinned and verify_live and isinstance(expected_manifest_sha256, str)
                        and MANIFEST_DIGEST.fullmatch(expected_manifest_sha256)):
        raise ValueError("guarded refresh requires pinned target, digest and live verification")

    argv = ["sudo", "-n", "ansible-playbook", "-i", "localhost,", "-c", "local",
            str(source / PLAYBOOK), "-e", "agentops_revision=" + sha]
    if pinned:
        argv.extend(["-e", "agentops_deployment_checkout=" + broker["checkout"],
                     "-e", "agentops_deployment_revision=" + broker["revision"]])
    if refresh:
        argv.extend(["-e", "agentops_expected_manifest_sha256=" + expected_manifest_sha256])
    if verify_live:
        argv.extend(["-e", "agentops_verify_live_mcp=true"])
    run(argv, check=True, timeout=120, stdout=sys.stderr)


def live_probe(executable, sha, *, run):
    """Verify a new session independently of Ansible and the manifest receipt."""
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "agentops-reconcile", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    ]
    result = run([str(executable)], input="\n".join(map(json.dumps, messages)) + "\n",
                 env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home())},
                 capture_output=True, text=True, timeout=10, check=True)
    hello, ping = map(json.loads, result.stdout.splitlines())
    if not isinstance(hello, dict) or not isinstance(ping, dict):
        raise ValueError("invalid MCP response")
    init = hello.get("result")
    server = init.get("serverInfo") if isinstance(init, dict) else None
    if (hello.get("jsonrpc") != "2.0" or type(hello.get("id")) is not int
            or hello["id"] != 1 or "error" in hello
            or not isinstance(server, dict) or init.get("protocolVersion") != PROTOCOL
            or server.get("name") != "gway-agent-ops" or server.get("releaseSha") != sha
            or type(ping.get("id")) is not int
            or ping != {"jsonrpc": "2.0", "id": 2, "result": {}}):
        raise ValueError("live MCP revision mismatch")
