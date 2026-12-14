"""Independent verification of an interrupted owner-managed installation."""
import hashlib
import json
import os
import re
from pathlib import Path
import stat
import subprocess
import tempfile
from . import release_deploy as deploy


def trusted_manifest(path):
    parent, info = path.parent.lstat(), path.lstat()
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0 or parent.st_mode & 0o022
            or not stat.S_ISREG(info.st_mode) or info.st_uid != 0
            or info.st_mode & 0o022 or info.st_nlink != 1 or info.st_size > 65536):
        raise ValueError("untrusted provider manifest")
    return path.read_bytes()


def require_idle():
    from .admission_status import status
    result = status()
    if (result.get("state") != "idle" or result.get("active_count") != 0
            or any(result.get(key) for key in ("reservations", "explicit_submissions",
                "repository_leases", "external_writers", "quota_suspensions",
                "retained_resume_reservations"))):
        raise ValueError("admission not idle")


def identity(path):
    info = deploy._directory(path)
    return [info.st_dev, info.st_ino]


def live_probe(executable, sha, *, run):
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "agentops-reconcile", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    ]
    result = run([str(executable)], input="\n".join(map(json.dumps, messages)) + "\n",
                 env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home())},
                 capture_output=True, text=True, timeout=10, check=True)
    hello, ping = map(json.loads, result.stdout.splitlines())
    if (hello.get("jsonrpc") != "2.0" or hello.get("id") != 1 or "error" in hello
            or hello.get("result", {}).get("protocolVersion") != "2025-03-26"
            or hello.get("result", {}).get("serverInfo", {}).get("name") != "gway-agent-ops"
            or hello.get("result", {}).get("serverInfo", {}).get("releaseSha") != sha
            or ping != {"jsonrpc": "2.0", "id": 2, "result": {}}):
        raise ValueError("live MCP revision mismatch")


def evidence(root, home, sha, previous_sha, manifest_path):
    releases = root / "releases"
    deploy._directory(releases)
    current, previous = releases / sha, releases / previous_sha
    entry = home / ".local/bin/agent"
    if (current == previous or deploy._release_for(root / "current", releases) != current
            or deploy._release_for(root / "previous", releases) != previous
            or (root / "current").resolve(strict=True) != current
            or (root / "previous").resolve(strict=True) != previous
            or deploy._release_for(entry, releases) != current
            or entry.resolve(strict=True) != current / "bin/agent"):
        raise ValueError("inconsistent activation or rollback links")
    active_id, prior_id = identity(current), identity(previous)
    history = deploy._read_history(root)
    history_hash = hashlib.sha256((root / deploy.HISTORY).read_bytes()).hexdigest()
    if not any(row["sha"] == previous_sha and row["identity"] == prior_id for row in history):
        raise ValueError("previous release not independently verified")
    matches = [row for row in history if row["sha"] == sha]
    if len(matches) > 1 or (matches and matches[0]["identity"] != active_id):
        raise ValueError("conflicting verification history")
    raw = trusted_manifest(manifest_path)
    manifest = json.loads(raw)
    executable = root / "current/bin/agent-mcp"
    if (manifest.get("source_id") != "agentops" or manifest.get("revision") != sha
            or manifest.get("executable") != str(executable)
            or manifest.get("argv") != [str(executable)]):
        raise ValueError("active provider manifest mismatch")
    binaries = {}
    for binary in (current / "bin/agent", current / "bin/agent-mcp", previous / "bin/agent"):
        deploy._directory(binary.parent)
        info = binary.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022 or not info.st_mode & 0o100):
            raise ValueError("untrusted release executable")
        binaries[str(binary)] = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]
    return {"sha": sha, "identity": active_id, "previous_sha": previous_sha,
            "previous_identity": prior_id, "manifest_sha256": hashlib.sha256(raw).hexdigest(),
            "history": history, "history_sha256": history_hash, "binaries": binaries,
            "links": {str(k): str(v) for k, v in deploy._link_snapshot(
                (root / "current", root / "previous", entry)).items()}}, bool(matches), executable


def archive_history(root, expected_digest):
    """Preserve the entire old journal before the existing 32-entry rotation."""
    raw = (root / deploy.HISTORY).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_digest:
        raise ValueError("history bytes changed")
    target = root / ("reconciliation-history-" + expected_digest + ".json")
    if target.exists() or target.is_symlink():
        deploy._owned_file(target)
        if target.read_bytes() != raw:
            raise ValueError("conflicting history archive")
        return
    if len(list(root.glob("reconciliation-history-*.json"))) >= 32:
        raise ValueError("reconciliation archive limit reached")
    fd, tmp = tempfile.mkstemp(dir=root, prefix=".reconcile-history-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(tmp, target)
        dirfd = os.open(root, os.O_RDONLY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    finally:
        Path(tmp).unlink(missing_ok=True)



def reconcile(sha, previous_sha, *, commit_digest=None, home=None,
              manifest_path=Path("/etc/gway-mcp-providers/agentops.json"), run=subprocess.run):
    """Preview, or explicitly record independently verified active release evidence."""
    if os.geteuid() == 0 or not all(deploy.SHA.fullmatch(x or "") for x in (sha, previous_sha)):
        raise ValueError("owner and exact approved revisions required")
    home = Path(home) if home is not None else Path.home()
    root = home / ".local/share/gway-agent-ops"
    deploy._owned_file(root / deploy.LOCK)
    with deploy.locked(home) as root:
        require_idle()
        facts, verified, executable = evidence(root, home, sha, previous_sha, manifest_path)
        digest = hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()
        active_digest = hashlib.sha256(json.dumps(
            {k: v for k, v in facts.items() if k not in ("history", "history_sha256")},
            sort_keys=True).encode()).hexdigest()
        if commit_digest is not None and commit_digest != digest:
            prior = next((row for row in facts["history"] if row["sha"] == sha), None)
            if not (verified and prior.get("verification") == "independent_reconciliation"
                    and prior.get("evidence_sha256") == commit_digest
                    and prior.get("active_evidence_sha256") == active_digest):
                raise ValueError("stale reconciliation evidence")
        deploy._probe(home / ".local/bin/agent", run=run)
        live_probe(executable, sha, run=run)
        require_idle()
        if evidence(root, home, sha, previous_sha, manifest_path)[0] != facts:
            raise ValueError("reconciliation evidence changed")
        if commit_digest is not None and not verified:
            if len(facts["history"]) >= 32:
                archive_history(root, facts["history_sha256"])
            deploy._write_history(root, facts["history"] + [{
                "sha": sha, "identity": facts["identity"],
                "verification": "independent_reconciliation",
                "evidence_sha256": digest,
                "active_evidence_sha256": active_digest,
                "prior_history_sha256": facts["history_sha256"],
                "manifest_sha256": facts["manifest_sha256"],
            }])
        return {"sha": sha, "previous_sha": previous_sha,
                "manifest_sha256": facts["manifest_sha256"], "evidence_sha256": digest,
                "status": "verified" if verified or commit_digest is not None else "preview",
                "history_rotation_required": len(facts["history"]) >= 32 and not verified,
                "original_install_success": "not_attested"}


def refresh_declaration(source, sha, previous_sha, target_sha, expected_manifest_sha256, *,
                        home=None, manifest_path=Path("/etc/gway-mcp-providers/agentops.json"),
                        run=subprocess.run):
    """Refresh only the explicitly approved broker target via the existing publisher."""
    if (os.geteuid() == 0 or not all(deploy.SHA.fullmatch(x or "") for x in
            (sha, previous_sha, target_sha))
            or not isinstance(expected_manifest_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_manifest_sha256)):
        raise ValueError("owner and exact declaration approval required")
    home = Path(home) if home is not None else Path.home()
    root = home / ".local/share/gway-agent-ops"
    deploy._owned_file(root / deploy.LOCK)
    with deploy.locked(home) as root:
        require_idle()
        facts, verified, executable = evidence(root, home, sha, previous_sha, manifest_path)
        if facts["manifest_sha256"] != expected_manifest_sha256 or not verified:
            raise ValueError("stale manifest or unverified active release")
        manifest = json.loads(trusted_manifest(manifest_path))
        if hashlib.sha256(trusted_manifest(manifest_path)).hexdigest() != expected_manifest_sha256:
            raise ValueError("manifest changed")
        old_declaration = manifest.get("deployment", {})
        old = old_declaration.get("revision")
        if not deploy.SHA.fullmatch(old or ""):
            raise ValueError("missing existing declaration")
        old_checkout = root / "checkouts" / old
        if old_declaration != {"schema": 1, "revision": old, "checkout": str(old_checkout),
                               "runner": str(old_checkout / "broker-deploy.sh")}:
            raise ValueError("unsafe existing declaration")
        checkout = root / "checkouts" / target_sha
        deploy._directory(checkout.parent)
        deploy._directory(checkout)
        runner = checkout / "broker-deploy.sh"
        info = runner.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022 or not info.st_mode & 0o100):
            raise ValueError("unsafe broker runner")
        def git(*args):
            return run(["git", "-C", str(checkout), *args], capture_output=True,
                       text=True, check=True, timeout=20).stdout.strip()
        def runner_identity():
            current = runner.lstat()
            return (current.st_dev, current.st_ino, current.st_mode, current.st_uid,
                    current.st_size, current.st_mtime_ns)
        runner_id, checkout_id = runner_identity(), identity(checkout)
        def check_target():
            if identity(checkout) != checkout_id or runner_identity() != runner_id:
                raise ValueError("broker checkout identity changed")
            if git("rev-parse", "--verify", "HEAD") != target_sha or git(
                    "status", "--porcelain", "--untracked-files=all"):
                raise ValueError("unapproved or dirty target checkout")
        check_target()
        for ancestor in (sha, old):
            git("merge-base", "--is-ancestor", ancestor, target_sha)
        deploy._probe(home / ".local/bin/agent", run=run)
        live_probe(executable, sha, run=run)
        require_idle()
        if evidence(root, home, sha, previous_sha, manifest_path)[0] != facts:
            raise ValueError("declaration evidence changed")
        check_target()
        desired = {"schema": 1, "checkout": str(checkout), "runner": str(runner),
                   "revision": target_sha}
        if manifest.get("deployment") != desired:
            run(["sudo", "-n", "ansible-playbook", "-i", "localhost,", "-c", "local",
                 str(Path(source).resolve() / "ansible/publish-mcp.yml"),
                 "-e", "agentops_revision=" + sha,
                 "-e", "agentops_deployment_checkout=" + str(checkout),
                 "-e", "agentops_deployment_revision=" + target_sha,
                 "-e", "agentops_expected_manifest_sha256=" + expected_manifest_sha256,
                 "-e", "agentops_verify_live_mcp=true"], check=True, timeout=120)
        actual = json.loads(trusted_manifest(manifest_path))
        if actual != {**manifest, "deployment": desired}:
            raise ValueError("declaration readback mismatch")
        return {"status": "declaration_verified", "active_sha": sha,
                "deployment_sha": target_sha, "deployment_started": False}
