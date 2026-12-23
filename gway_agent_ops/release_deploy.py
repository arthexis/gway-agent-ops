"""Canonical managed immutable installer for GWAY Agent Ops.

No adoption, Codex execution, service changes or pruning. Owner-only home paths.
"""
from __future__ import annotations
from contextlib import contextmanager
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import uuid

SHA = re.compile(r"[a-f0-9]{40}")
HISTORY = "verified-releases.json"
LOCK = ".deploy.lock"


def require_idle():
    from .admission_status import status
    result = status()
    if (result.get("state") != "idle" or result.get("active_count") != 0
            or any(result.get(key) for key in ("reservations", "explicit_submissions",
                "repository_leases", "external_writers", "quota_suspensions",
                "retained_resume_reservations"))):
        raise ValueError("admission not idle")


def require_checkout(source, sha, *, run=subprocess.run):
    """Check the approved revision and all tracked and untracked changes."""
    if not SHA.fullmatch(sha or ""):
        raise ValueError("full approved source SHA required")

    def git(*args):
        return run(["git", "-C", str(source), *args], capture_output=True,
                   text=True, check=True, timeout=20).stdout.strip()

    if (git("rev-parse", "--verify", "HEAD") != sha
            or git("status", "--porcelain", "--untracked-files=all")):
        raise ValueError("unapproved or dirty deployment checkout")


def approved_input(source, sha, relative, *, run=subprocess.run):
    """Check the exact bytes even when Git status hides a local modification."""
    path = source / relative
    if path.resolve(strict=True) != path or not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("unsafe deployment input")
    committed = run(["git", "-C", str(source), "cat-file", "blob", f"{sha}:{relative}"],
                    capture_output=True, check=True, timeout=20).stdout
    if path.read_bytes() != committed:
        raise ValueError("deployment input differs from approved revision")
    return committed


def _directory(path):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022):
        raise ValueError("unsafe owner directory")
    return info


def _owned_file(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_nlink != 1):
        raise ValueError("unsafe owner file")
    return info


@contextmanager
def locked(home):
    home = Path(home)
    _directory(home)
    root = home / ".local/share/gway-agent-ops"
    for parent in (home / ".local", home / ".local/share", root):
        parent.mkdir(mode=0o700, exist_ok=True)
        _directory(parent)
    fd = os.open(root / LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise ValueError("unsafe owner lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield root
    finally:
        os.close(fd)


def _read_history(root):
    path = root / HISTORY
    if not path.exists() and not path.is_symlink():
        return []
    _owned_file(path)
    if path.stat().st_size > 65536:
        raise ValueError("verification history too large")
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or data.get("schema") != 1 or not isinstance(data.get("verified"), list):
        raise ValueError("invalid verification history")
    records = data["verified"]
    if len(records) > 32:
        raise ValueError("verification history too large")
    for item in records:
        if (not isinstance(item, dict) or not isinstance(item.get("sha"), str)
                or not SHA.fullmatch(item["sha"])
                or not isinstance(item.get("identity"), list) or len(item["identity"]) != 2
                or any(type(value) is not int for value in item["identity"])):
            raise ValueError("invalid verification entry")
    return records


def _write_history(root, records):
    dest = root / HISTORY
    temp = root / (".verified-" + uuid.uuid4().hex)
    try:
        fd = os.open(temp, os.O_EXCL | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump({"schema": 1, "verified": records[-32:]}, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, dest)
    finally:
        temp.unlink(missing_ok=True)


def _release_for(link, releases):
    if not link.is_symlink():
        if link.exists():
            raise ValueError("unexpected non-link activation")
        return None
    resolved = link.resolve(strict=True)
    directory = releases.resolve(strict=True)
    if resolved.parent == directory and SHA.fullmatch(resolved.name):
        return resolved
    if resolved.parent.name == "bin" and resolved.name == "agent":
        candidate = resolved.parent.parent
        if candidate.parent == directory and SHA.fullmatch(candidate.name):
            return candidate
    raise ValueError("unrecognized activation target")


def _switch(link, target):
    link.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _directory(link.parent)
    temp = link.parent / (".agent-release-" + uuid.uuid4().hex)
    try:
        temp.symlink_to(target)
        os.replace(temp, link)
    finally:
        temp.unlink(missing_ok=True)


def _link_snapshot(links):
    return {link: link.readlink() if link.is_symlink() else None for link in links}


def _restore_links(snapshot):
    """Restore validated pointers exactly, including an absent first-install link."""
    failed = False
    for link, prior in snapshot.items():
        try:
            if (link.readlink() if link.is_symlink() else None) == prior:
                if prior is None and link.exists():
                    raise ValueError("unexpected non-link activation")
                continue
            if prior is None:
                link.unlink()
            else:
                _switch(link, prior)
        except (OSError, ValueError):
            failed = True
    if failed:
        raise RuntimeError("Agent Ops release pointer rollback could not be confirmed")


def _publish_mcp(source, home, sha, *, run=subprocess.run, verify_live=False):
    """Use the existing root-managed manifest publisher, not a second installer."""
    argv = ["sudo", "-n", "ansible-playbook", "-i", "localhost,", "-c", "local",
            str(source / "ansible/publish-mcp.yml"), "-e", "agentops_revision=" + sha]
    if source == home / ".local/share/gway-agent-ops/checkouts" / sha:
        argv.extend(["-e", "agentops_deployment_checkout=" + str(source),
                     "-e", "agentops_deployment_revision=" + sha])
    if verify_live:
        argv.extend(["-e", "agentops_verify_live_mcp=true"])
        run(argv, check=True, timeout=120, stdout=sys.stderr)
    else:
        run(argv, check=True, timeout=120)


def _probe(link, *, run=subprocess.run):
    for argument in ("--help", "--version"):
        run([str(link), argument], check=True, timeout=30,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


SCHEDULER_UNITS = ("gway-agent-ops-scheduler.service", "gway-agent-ops-scheduler.timer")
REPORT_UNITS = ("gway-agent-report.service", "gway-agent-report.timer")


def _unit_snapshot(path):
    if not path.exists() and not path.is_symlink():
        return None
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or info.st_mode & 0o022 or info.st_size > 8192):
        raise ValueError("unsafe user unit destination")
    return path.read_bytes(), stat.S_IMODE(info.st_mode)


def _plan_user_units(source, home, sha):
    """Validate every template/destination before publishing any unit."""
    root = home / ".config"
    for child in (root, root / "systemd", root / "systemd/user"):
        if child.is_symlink():
            raise ValueError("unsafe user unit directory")
        child.mkdir(mode=0o700, exist_ok=True)
        _directory(child)
    plan = {}
    for folder, names in (("packaging/systemd", SCHEDULER_UNITS),
                          ("systemd", REPORT_UNITS)):
        for name in names:
            template = source / folder / name
            info = template.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > 8192:
                raise ValueError("invalid user unit template")
            dest = root / "systemd/user" / name
            plan[dest] = (_unit_snapshot(dest), approved_input(source, sha, f"{folder}/{name}"))
    return plan


def _write_unit(dest, data, mode=0o600):
    temp = dest.parent / ("." + dest.name + "." + uuid.uuid4().hex)
    try:
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, dest)
        fd = os.open(dest.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def _user_unit_transaction(plan):
    """Stage scheduler and report units without enabling or starting services."""
    try:
        for dest, (prior, data) in plan.items():
            if _unit_snapshot(dest) != prior:
                raise ValueError("user unit changed during installation")
            if prior is None or prior[0] != data:
                _write_unit(dest, data)
        yield
    except BaseException:
        failed = False
        for dest, (prior, data) in reversed(tuple(plan.items())):
            try:
                current = _unit_snapshot(dest)
                if current == prior:
                    continue
                if current != (data, 0o600):
                    raise ValueError("user unit changed during rollback")
                if prior is None:
                    dest.unlink()
                    fd = os.open(dest.parent, os.O_DIRECTORY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                else:
                    _write_unit(dest, *prior)
            except (OSError, ValueError):
                failed = True
        if failed:
            raise RuntimeError("Agent Ops user unit rollback could not be confirmed")
        raise


@contextmanager
def _build_source(source, sha, root):
    """Export the approved commit into a disposable private build directory.

    PEP 517 backends can write build/ and metadata alongside their inputs.
    Neither those writes nor untracked files from an earlier install belong
    in an immutable deployment checkout or in the approved package.
    """
    with tempfile.TemporaryDirectory(prefix=".build-", dir=root) as temporary:
        staging = Path(temporary)
        archive = staging / "source.tar"
        tree = staging / "source"
        tree.mkdir(mode=0o700)
        subprocess.run(["git", "-C", str(source), "archive", "--format=tar",
                        "--output", str(archive), sha], check=True, timeout=60)
        with tarfile.open(archive, "r:") as stream:
            # Git archives contain only committed files. Extract regular files
            # and directories explicitly; reject links and traversal on every
            # supported Python version (including older 3.11 builds).
            for member in stream:
                relative = Path(member.name)
                if (relative.is_absolute() or not relative.parts
                        or ".." in relative.parts):
                    raise ValueError("unsafe build archive path")
                target = tree / relative
                if member.isdir():
                    target.mkdir(mode=0o700, parents=True, exist_ok=True)
                elif member.isfile():
                    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    with stream.extractfile(member) as src, target.open("xb") as dst:
                        shutil.copyfileobj(src, dst)
                    target.chmod(0o700 if member.mode & 0o111 else 0o600)
                else:
                    raise ValueError("unsupported build archive entry")
        yield tree


def install(source, *, expected_sha=None, home=None, run=subprocess.run, publish_mcp=False, verify_live=False):
    if verify_live and not publish_mcp:
        raise ValueError("live MCP verification requires publication")
    source = Path(source).resolve(strict=True)
    home = Path(home) if home is not None else Path.home()
    if os.geteuid() == 0:
        raise ValueError("do not deploy Agent Ops as root")
    sha = (expected_sha or "").lower()
    require_checkout(source, sha)
    with locked(home) as root:
        require_idle()
        releases = root / "releases"
        releases.mkdir(mode=0o700, exist_ok=True)
        _directory(releases)
        entry = home / ".local/bin/agent"
        current = root / "current"
        previous = root / "previous"
        old = _release_for(entry, releases)
        _release_for(current, releases)
        _release_for(previous, releases)
        snapshot = _link_snapshot((current, entry, previous))
        # Reject damaged history rather than overwriting it after activation.
        history = _read_history(root)
        destination = releases / sha
        created = False
        if destination.is_symlink():
            raise ValueError("symlink release")
        if not destination.exists():
            created = True
            try:
                run([sys.executable, "-m", "venv", str(destination)], check=True, timeout=90)
                _directory(destination)
                with _build_source(source, sha, root) as build_source:
                    run([str(destination / "bin/pip"), "install", "--no-deps", str(build_source)],
                        check=True, timeout=300, cwd=build_source)
            except Exception:
                # A failed build is left for owner-controlled recovery, not recursive deletion.
                raise
        else:
            _directory(destination)
        # Probe the bundled dependency in the immutable release, not the
        # source checkout or a mutable PYTHONPATH, before switching any link.
        run([str(destination / "bin/python"), "-I", "-m", "gway_agent_ops.reservation_bundle"],
            check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        run([str(destination / "bin/gway-reserve"), "--help"], check=True, timeout=30,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        exe = destination / "bin/agent"
        info = exe.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or not info.st_mode & 0o111:
            raise ValueError("invalid release executable")
        run([str(exe), "--help"], check=True, timeout=30,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # Capture identity before publication so no further acceptance check can
        # fail after both the provider and the active release have been committed.
        identity = destination.stat()
        require_checkout(source, sha)
        plan = _plan_user_units(source, home, sha)
        if publish_mcp:
            approved_input(source, sha, "ansible/publish-mcp.yml")
        require_idle()
        try:
            if old != destination:
                _switch(entry, exe)
            if entry.resolve(strict=True) != exe:
                raise ValueError("installed activation mismatch")
            _probe(entry, run=run)
            with _user_unit_transaction(plan):
                if old is not None and old != destination:
                    _switch(previous, old)
                if current.resolve() != destination or not current.is_symlink():
                    _switch(current, destination)
                if publish_mcp:
                    # Ansible restores its manifest on a verification failure.
                    # Keep the owner lock held while restoring pointers and units.
                    options = {"verify_live": True} if verify_live else {}
                    require_checkout(source, sha)
                    approved_input(source, sha, "ansible/publish-mcp.yml")
                    _publish_mcp(source, home, sha, run=run, **options)
        except BaseException:
            _restore_links(snapshot)
            raise
        record = {"sha": sha, "identity": [identity.st_dev, identity.st_ino]}
        # A repeat with the same verified identity needs no additional write.
        try:
            if not history or any(history[-1][key] != value for key, value in record.items()):
                _write_history(root, [row for row in history if row["sha"] != sha] + [record])
            enabled = not _retention_plan(root, home)["errors"]
        except (OSError, ValueError, RuntimeError, RecursionError):
            # Publication is already committed. Never roll it back for retention.
            enabled = False
            print("Agent Ops: retention evidence unavailable", file=sys.stderr)
        receipt = {"installed_sha": sha, "active": str(destination), "prune_enabled": enabled}
        if verify_live:
            receipt["live_mcp_sha"] = sha
        return receipt



def _retention_inventory(root, home):
    releases = root / "releases"
    _directory(releases)
    current = _release_for(root / "current", releases)
    previous = _release_for(root / "previous", releases)
    entry = _release_for(home / ".local/bin/agent", releases)
    if current is None or entry is None:
        raise ValueError("missing active Agent Ops pointer")
    records = _read_history(root)
    verified = {row["sha"]: row["identity"] for row in records}
    if len(verified) != len(records):
        raise ValueError("ambiguous verification history")
    if (entry != current or entry / "bin/agent" != (home / ".local/bin/agent").resolve(strict=True)
            or not records or records[-1]["sha"] != current.name):
        raise ValueError("active release lacks current verification")
    protected = {current, previous, entry} - {None}
    names = sorted(releases.iterdir())
    if len(names) > 4096:
        raise ValueError("release inventory too large")
    candidates = []
    legacy = []
    saved = []
    for path in names:
        if not SHA.fullmatch(path.name):
            legacy.append(path.name)
            continue
        info = _directory(path)
        identity = [info.st_dev, info.st_ino]
        if verified.get(path.name) != identity:
            if path in protected:
                raise ValueError("unverified activation or rollback release")
            saved.append({"name": path.name, "reasons": ["unverified"]})
        elif path in protected:
            saved.append({"name": path.name, "reasons": [
                reason for reason, target in (("current", current), ("previous", previous),
                                              ("cli", entry)) if target == path]})
        else:
            candidates.append({"name": path.name, "identity": identity})
    return saved, candidates, legacy


def _retention_plan(root, home, limit=64):
    """Evaluate persisted evidence under the owner lock, including for receipts."""
    errors = []
    try:
        saved, candidates, legacy = _retention_inventory(root, home)
    except (OSError, ValueError, RuntimeError, RecursionError) as exc:
        saved, candidates, legacy = [], [], []
        errors.append(f"cannot verify retention inventory: {exc}")
    if legacy:
        errors.append("unrecognized release entries present")
    if len(candidates) > limit or not shutil.rmtree.avoids_symlink_attacks:
        errors.append("unsafe or excessive deletion candidates")
    return {"owner": "gway-agent-ops", "root": str(root),
            "status": "blocked" if errors else "candidates_ready",
            "protected": saved, "candidates": candidates, "legacy": legacy,
            "errors": errors}


def prune(*, home=None, apply=False, limit=64):
    """Owner-locked release retention; leave verification history and data alone."""
    home = Path(home) if home is not None else Path.home()
    if os.geteuid() == 0:
        raise ValueError("do not prune Agent Ops as root")
    with locked(home) as root:
        releases = root / "releases"
        report = _retention_plan(root, home, limit)
        report["dry_run"] = not apply
        if not apply:
            return report
        report.update(deleted=[], skipped=[])
        if report["errors"]:
            return report
        for item in report["candidates"]:
            path = releases / item["name"]
            # Verify pointer state again immediately before each removal.
            if any(_release_for(link, releases) == path for link in
                   (root / "current", root / "previous", home / ".local/bin/agent")):
                report["skipped"].append(item["name"])
                continue
            try:
                info = _directory(path)
                if [info.st_dev, info.st_ino] != item["identity"]:
                    raise ValueError("release identity changed")
                shutil.rmtree(path)
                report["deleted"].append(item["name"])
            except (OSError, ValueError) as exc:
                report["errors"].append(f"{item['name']}: {type(exc).__name__}: {exc}")
                break
        report["status"] = "partial" if report["errors"] else "completed"
        return report


def format_prune(report):
    applied = "deleted" in report
    lines = ["AGENT OPS release retention — " + ("apply" if applied else "dry-run"),
             f"Root: {report['root']}",
             f"Status: {report['status']} | Protected: {len(report['protected'])} | "
             f"Candidates: {len(report['candidates'])} | Legacy: {len(report['legacy'])}"]
    for label, values in (("Protected", report["protected"]),
                          ("Deletion candidates", report["candidates"])):
        if values:
            lines.append(label + ":")
            for value in values:
                lines.append("  " + value["name"] +
                             (" (" + ", ".join(value["reasons"]) + ")" if value.get("reasons") else ""))
    if report["legacy"]:
        lines.extend("  legacy: " + name for name in report["legacy"])
    if report["errors"]:
        lines.extend("  ERROR: " + error for error in report["errors"])
    if applied:
        lines.append(f"Deleted {len(report['deleted'])} release(s).")
        lines.extend("  " + name for name in report["deleted"])
    else:
        lines.append("No releases deleted (dry-run).")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False, description="Canonical Agent Ops appliance installation")
    parser.add_argument("--source", type=Path, default=Path.cwd())
    parser.add_argument("--expected-sha")
    parser.add_argument("--appliance", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--publish-mcp", action="store_true")
    parser.add_argument("--verify-live-mcp", action="store_true")
    parser.add_argument("--prune", action="store_true")
    parser.add_argument("--reconcile", action="store_true")
    parser.add_argument("--refresh-declaration", action="store_true")
    parser.add_argument("--approved-deployment-sha")
    parser.add_argument("--expected-manifest-sha256")
    parser.add_argument("--expected-previous-sha")
    parser.add_argument("--commit-evidence")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.refresh_declaration:
            if args.reconcile or args.prune or args.apply or args.dry_run or args.json or args.commit_evidence:
                parser.error("declaration refresh is separate from installation and reconciliation")
            from .release_reconcile import refresh_declaration
            print(json.dumps(refresh_declaration(args.source, args.expected_sha,
                args.expected_previous_sha, args.approved_deployment_sha,
                args.expected_manifest_sha256), sort_keys=True))
        elif args.approved_deployment_sha or args.expected_manifest_sha256:
            parser.error("declaration options require --refresh-declaration")
        elif args.reconcile:
            if args.prune or args.apply or args.dry_run or args.json:
                parser.error("reconciliation is separate from installation and pruning")
            from .release_reconcile import reconcile
            print(json.dumps(reconcile(args.expected_sha, args.expected_previous_sha,
                                       commit_digest=args.commit_evidence), sort_keys=True))
        elif args.expected_previous_sha or args.commit_evidence:
            parser.error("reconciliation options require --reconcile")
        elif args.prune:
            if args.verify_live_mcp or args.publish_mcp or args.expected_sha is not None:
                parser.error("installation options cannot be used with --prune")
            result = prune(apply=args.apply)
            print(json.dumps(result, indent=2, sort_keys=True) if args.json else format_prune(result))
            if result["errors"]:
                parser.exit(1)
        else:
            if args.apply or args.dry_run or args.json:
                parser.error("prune-specific options require --prune")
            print(json.dumps(install(args.source, expected_sha=args.expected_sha,
                                     publish_mcp=args.appliance or args.publish_mcp,
                                     verify_live=args.appliance or args.verify_live_mcp), sort_keys=True))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(1, "Agent Ops installation refused: " + type(exc).__name__ + "\n")


if __name__ == "__main__":
    main()
