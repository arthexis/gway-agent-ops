"""Canonical AgentOps owner installation and maintenance CLI."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic_ns

from .release_activation import Activation, REPORT_UNITS, SCHEDULER_UNITS, plan_user_units
from .release_effect import begin
from .release_build import IncompleteBuild, prepare_release, quarantine_incomplete
from .release_policy import owner_directory, require_checkout, require_idle
from .release_publication import publish_mcp as _publish_mcp, verify_playbook
from .release_retention import format_prune, prune, retention_plan
from .release_state import (
    HISTORY, LOCK, locked, read_history as _read_history, write_history as _write_history,
)


def install(source, *, expected_sha=None, home=None, run=subprocess.run,
            publish_mcp=False, verify_live=False, recover_build=False):
    started = last = monotonic_ns()
    timings = {}

    def checkpoint(phase):
        nonlocal last
        now = monotonic_ns()
        timings[phase] = (now - last) // 1000
        last = now

    if verify_live and not publish_mcp:
        raise ValueError("live MCP verification requires publication")
    source = Path(source).resolve(strict=True)
    home = Path(home) if home is not None else Path.home()
    if os.geteuid() == 0:
        raise ValueError("do not deploy Agent Ops as root")
    sha = (expected_sha or "").lower()
    require_checkout(source, sha)
    with locked(home) as root:
        dispatch = root / "dispatch"
        require_idle(preparing_cut=True, state_dir=dispatch)
        returned = begin(root, "install", [sha])
        releases = root / "releases"
        releases.mkdir(mode=0o700, exist_ok=True)
        owner_directory(releases)
        activation = Activation.capture(home, root)
        history = _read_history(root)
        saved = quarantine_incomplete(home, root, sha, history) if recover_build else None
        if saved is not None:
            print(f"Agent Ops: interrupted build preserved at {saved}", file=sys.stderr)
        checkpoint("preflight")
        destination, identity = prepare_release(source, sha, root, run=run, history=history)
        checkpoint("prepare_release")
        require_checkout(source, sha)
        plan = plan_user_units(source, home, sha)
        if publish_mcp:
            verify_playbook(source, sha)
        from .upgrade_dispatch import cut_pending
        discarded = cut_pending(dispatch, home=home)
        require_idle(state_dir=dispatch)
        checkpoint("prepare_activation")
        with activation.activate(destination, plan, run=run):
            checkpoint("activate")
            if publish_mcp:
                require_checkout(source, sha)
                verify_playbook(source, sha)
                options = {"verify_live": True} if verify_live else {}
                checkpoint("publication_checks")
                _publish_mcp(source, home, sha, run=run, **options)

        if publish_mcp:
            checkpoint("ansible")
        record = {"sha": sha, "identity": identity}
        # A repeat with the same verified identity needs no additional write.
        try:
            if not history or any(history[-1][key] != value for key, value in record.items()):
                _write_history(root, [row for row in history if row["sha"] != sha] + [record])
            enabled = not retention_plan(root, home)["errors"]
        except (OSError, ValueError, RuntimeError, RecursionError):
            # Publication is already committed. Never roll it back for retention.
            enabled = False
            print("Agent Ops: retention evidence unavailable", file=sys.stderr)
        receipt = {"installed_sha": sha, "active": str(destination), "prune_enabled": enabled}
        receipt["discarded_pending"] = discarded
        if saved is not None:
            receipt["quarantined_build"] = str(saved)
        if verify_live:
            receipt["live_mcp_sha"] = sha
        checkpoint("history_retention")
        timings["total"] = (last - started) // 1000
        receipt["timings_us"] = timings
        if enabled:
            returned()
        return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False, description="Canonical Agent Ops appliance installation")
    parser.add_argument("--source", type=Path, default=Path.cwd())
    parser.add_argument("--expected-sha")
    parser.add_argument("--appliance", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--publish-mcp", action="store_true")
    parser.add_argument("--verify-live-mcp", action="store_true")
    parser.add_argument("--recover-build", action="store_true",
                        help="quarantine an inactive incomplete candidate and rebuild the approved SHA")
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
    if args.recover_build and (not args.expected_sha or args.prune or args.reconcile
                               or args.refresh_declaration):
        parser.error("--recover-build requires an installation with --expected-sha")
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
                                     recover_build=args.recover_build,
                                     publish_mcp=args.appliance or args.publish_mcp,
                                     verify_live=args.appliance or args.verify_live_mcp), sort_keys=True))
    except IncompleteBuild:
        parser.exit(1, "Agent Ops: unverified build. Inspect it before using --recover-build.\n")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(1, "Agent Ops installation refused: " + type(exc).__name__ + "\n")


if __name__ == "__main__":
    main()
