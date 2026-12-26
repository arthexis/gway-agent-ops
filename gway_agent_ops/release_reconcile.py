"""Independent verification of an interrupted owner-managed installation."""
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from .release_effect import begin
from .release_activation import link_snapshot, probe_cli
from .release_state import HISTORY, LOCK, locked, history_snapshot, write_history
from .release_publication import (
    MANIFEST_DIGEST, broker_declaration, live_probe, provider_fields, publish_mcp, verify_playbook,
)
from .release_policy import (
    SHA, approved_input, directory_identity as identity, git_text, owner_directory,
    owner_executable, private_file, release_for, require_checkout, require_idle,
)


def trusted_manifest(path):
    parent, info = path.parent.lstat(), path.lstat()
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0 or parent.st_mode & 0o022
            or not stat.S_ISREG(info.st_mode) or info.st_uid != 0
            or info.st_mode & 0o022 or info.st_nlink != 1 or info.st_size > 65536):
        raise ValueError("untrusted provider manifest")
    return path.read_bytes()


def evidence(root, home, sha, previous_sha, manifest_path):
    releases = root / "releases"
    owner_directory(releases)
    current, previous = releases / sha, releases / previous_sha
    entry = home / ".local/bin/agent"
    if (current == previous or release_for(root / "current", releases) != current
            or release_for(root / "previous", releases) != previous
            or (root / "current").resolve(strict=True) != current
            or (root / "previous").resolve(strict=True) != previous
            or release_for(entry, releases) != current
            or entry.resolve(strict=True) != current / "bin/agent"):
        raise ValueError("inconsistent activation or rollback links")
    active_id, prior_id = identity(current), identity(previous)
    history, journal = history_snapshot(root)
    history_hash = hashlib.sha256(journal).hexdigest()
    if not any(row["sha"] == previous_sha and row["identity"] == prior_id for row in history):
        raise ValueError("previous release not independently verified")
    matches = [row for row in history if row["sha"] == sha]
    if len(matches) > 1 or (matches and matches[0]["identity"] != active_id):
        raise ValueError("conflicting verification history")
    raw = trusted_manifest(manifest_path)
    manifest = json.loads(raw)
    expected = provider_fields(root / "current", sha)
    if not isinstance(manifest, dict) or any(manifest.get(k) != v for k, v in expected.items()):
        raise ValueError("active provider manifest mismatch")
    executable = Path(expected["executable"])
    binaries = {}
    for binary in (current / "bin/agent", current / "bin/agent-mcp", previous / "bin/agent"):
        info = owner_executable(binary)
        binaries[str(binary)] = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]
    return {"sha": sha, "identity": active_id, "previous_sha": previous_sha,
            "previous_identity": prior_id, "manifest_sha256": hashlib.sha256(raw).hexdigest(),
            "history": history, "history_sha256": history_hash, "binaries": binaries,
            "links": {str(k): str(v) for k, v in link_snapshot(
                (root / "current", root / "previous", entry)).items()}}, bool(matches), executable


def archive_history(root, expected_digest):
    """Preserve the entire old journal before the existing 32-entry rotation."""
    raw = (root / HISTORY).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_digest:
        raise ValueError("history bytes changed")
    target = root / ("reconciliation-history-" + expected_digest + ".json")
    if target.exists() or target.is_symlink():
        private_file(target)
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
    if os.geteuid() == 0 or not all(SHA.fullmatch(x or "") for x in (sha, previous_sha)):
        raise ValueError("owner and exact approved revisions required")
    home = Path(home) if home is not None else Path.home()
    root = home / ".local/share/gway-agent-ops"
    private_file(root / LOCK)
    with locked(home) as root:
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
        probe_cli(home / ".local/bin/agent", run=run)
        live_probe(executable, sha, run=run)
        require_idle()
        if evidence(root, home, sha, previous_sha, manifest_path)[0] != facts:
            raise ValueError("reconciliation evidence changed")
        if commit_digest is not None and not verified:
            returned = begin(root, "reconcile", [sha, previous_sha])
            if len(facts["history"]) >= 32:
                archive_history(root, facts["history_sha256"])
            write_history(root, facts["history"] + [{
                "sha": sha, "identity": facts["identity"],
                "verification": "independent_reconciliation",
                "evidence_sha256": digest,
                "active_evidence_sha256": active_digest,
                "prior_history_sha256": facts["history_sha256"],
                "manifest_sha256": facts["manifest_sha256"],
            }])
            if not evidence(root, home, sha, previous_sha, manifest_path)[1]:
                raise ValueError("history readback unresolved")
            returned()
        return {"sha": sha, "previous_sha": previous_sha,
                "manifest_sha256": facts["manifest_sha256"], "evidence_sha256": digest,
                "status": "verified" if verified or commit_digest is not None else "preview",
                "history_rotation_required": len(facts["history"]) >= 32 and not verified,
                "original_install_success": "not_attested"}


def refresh_declaration(source, sha, previous_sha, target_sha, expected_manifest_sha256, *,
                        home=None, manifest_path=Path("/etc/gway-mcp-providers/agentops.json"),
                        run=subprocess.run):
    """Refresh only the explicitly approved broker target via the existing publisher."""
    if (os.geteuid() == 0 or not all(SHA.fullmatch(x or "") for x in
            (sha, previous_sha, target_sha))
            or not isinstance(expected_manifest_sha256, str)
            or not MANIFEST_DIGEST.fullmatch(expected_manifest_sha256)):
        raise ValueError("owner and exact declaration approval required")
    home = Path(home) if home is not None else Path.home()
    root = home / ".local/share/gway-agent-ops"
    private_file(root / LOCK)
    with locked(home) as root:
        require_idle()
        facts, verified, executable = evidence(root, home, sha, previous_sha, manifest_path)
        if facts["manifest_sha256"] != expected_manifest_sha256 or not verified:
            raise ValueError("stale manifest or unverified active release")
        raw = trusted_manifest(manifest_path)
        if hashlib.sha256(raw).hexdigest() != expected_manifest_sha256:
            raise ValueError("manifest changed")
        manifest = json.loads(raw)
        old_declaration = manifest.get("deployment", {})
        if not isinstance(old_declaration, dict):
            raise ValueError("unsafe existing declaration")
        old = old_declaration.get("revision")
        if old_declaration != broker_declaration(root, old):
            raise ValueError("unsafe existing declaration")
        desired = broker_declaration(root, target_sha)
        checkout = Path(desired["checkout"])
        owner_directory(checkout.parent)
        runner = checkout / "broker-deploy.sh"

        def runner_identity():
            current = owner_executable(runner)
            return (current.st_dev, current.st_ino, current.st_mode, current.st_uid,
                    current.st_size, current.st_mtime_ns)

        checkout_id, runner_id = identity(checkout), runner_identity()

        def check_target():
            if identity(checkout) != checkout_id or runner_identity() != runner_id:
                raise ValueError("broker checkout identity changed")
            require_checkout(checkout, target_sha, run=run)
            approved_input(checkout, target_sha, "broker-deploy.sh", run=run)

        check_target()
        for ancestor in (sha, old):
            git_text(checkout, "merge-base", "--is-ancestor", ancestor, target_sha, run=run)
        probe_cli(home / ".local/bin/agent", run=run)
        live_probe(executable, sha, run=run)
        require_idle()
        if evidence(root, home, sha, previous_sha, manifest_path)[0] != facts:
            raise ValueError("declaration evidence changed")
        check_target()
        if manifest.get("deployment") != desired:
            verify_playbook(checkout, target_sha, run=run)
            returned = begin(root, "publish", [sha, target_sha])
            publish_mcp(checkout, home, sha, run=run, verify_live=True,
                        target_sha=target_sha, expected_manifest_sha256=expected_manifest_sha256)
        actual = json.loads(trusted_manifest(manifest_path))
        if actual != {**manifest, "deployment": desired}:
            raise ValueError("declaration readback mismatch")
        if manifest.get("deployment") != desired:
            returned()
        return {"status": "declaration_verified", "active_sha": sha,
                "deployment_sha": target_sha, "deployment_started": False}
