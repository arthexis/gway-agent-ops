"""Plan verified release retention and apply only under an explicit prune request."""
import os
from pathlib import Path
import shutil

from .release_effect import begin
from .release_policy import SHA, directory_identity, owner_directory, release_for
from .release_state import locked, read_history


def _retention_inventory(root, home):
    releases = root / "releases"
    owner_directory(releases)
    current = release_for(root / "current", releases)
    previous = release_for(root / "previous", releases)
    entry = release_for(home / ".local/bin/agent", releases)
    if current is None or entry is None:
        raise ValueError("missing active Agent Ops pointer")
    records = read_history(root)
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
        identity = directory_identity(path)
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


def retention_plan(root, home, limit=64):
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
        report = retention_plan(root, home, limit)
        report["dry_run"] = not apply
        if not apply:
            return report
        report.update(deleted=[], skipped=[])
        if report["errors"]:
            return report
        if report["candidates"]:
            returned = begin(root, "prune", [item["name"] for item in report["candidates"]])
        for item in report["candidates"]:
            path = releases / item["name"]
            # Verify pointer state again immediately before each removal.
            if any(release_for(link, releases) == path for link in
                   (root / "current", root / "previous", home / ".local/bin/agent")):
                report["skipped"].append(item["name"])
                continue
            try:
                if directory_identity(path) != item["identity"]:
                    raise ValueError("release identity changed")
                shutil.rmtree(path)
                report["deleted"].append(item["name"])
            except (OSError, ValueError) as exc:
                report["errors"].append(f"{item['name']}: {type(exc).__name__}: {exc}")
                break
        if report["candidates"] and not report["errors"]:
            if any(os.path.lexists(releases / name) for name in report["deleted"]):
                raise ValueError("prune readback changed")
            returned()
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
