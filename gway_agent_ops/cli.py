"""CLI contract only: this foundation never executes Codex."""
import argparse
import os
from pathlib import Path
import re
import sys
import subprocess
import sqlite3
from .service_diagnostics import service_result
from .contracts import envelope, json_line, status_data
from . import __version__
from .adopt import inspect, adopt as adopt_config
from .environment import load_runtime_environment
from .verify import verify
from .dispatch import timestamp

REF = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]*)$")
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
EVENTS = ("SessionStart", "UserPromptSubmit", "PermissionRequest",
          "PreCompact", "PostCompact", "SubagentStart", "SubagentStop", "Stop")
NOT_IMPLEMENTED = 3


def parse_issue_ref(ref, repo=None):
    match = REF.fullmatch(ref)
    if match:
        if repo and repo != match.group(1):
            raise ValueError("conflicting repository")
        return match.group(1), int(match.group(2))
    if re.fullmatch(r"[1-9][0-9]*", ref) and repo and REPO.fullmatch(repo):
        return repo, int(ref)
    raise ValueError("expected OWNER/REPO#NUMBER or NUMBER --repo OWNER/REPO")


def build_parser():
    parser = argparse.ArgumentParser(prog="agent", description="On-demand GWAY agent operations")
    parser.add_argument("--version", action="version", version=f"agent {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("codex-bridge", help="Opt-in native Codex app-server question bridge")
    sub.add_parser("voice", help="Controlar la conversación de voz de Codex")
    sub.add_parser("terminal", help="Manage a named interactive Codex terminal")
    task = sub.add_parser("task", help="Deterministic background operations")
    from .background_cli import add_arguments
    add_arguments(task)
    issue = sub.add_parser("issue", help="Invoke an agent for a GitHub issue")
    issue.add_argument("ref")
    issue.add_argument("--repo")
    issue.add_argument("--at", metavar="TIMESTAMP", help="Frozen ISO-8601 dispatch timestamp for idempotent retries")
    issue.add_argument("--json", action="store_true", help="Machine-readable response")
    audit_parser = sub.add_parser("audit", help="Explicit read-only audit with validated receipt")
    audit_parser.add_argument("ref")
    audit_parser.add_argument("--scope", required=True, help="Named T1-T4 audit scope")
    audit_parser.add_argument("--at", metavar="TIMESTAMP")
    audit_parser.add_argument("--json", action="store_true")
    submission = sub.add_parser("submit", help="Request a trusted issue without waiting for execution")
    submission.add_argument("ref")
    submission.add_argument("--execution-mode", required=True, choices=("automatic",))
    submission.add_argument("--at", required=True)
    submission.add_argument("--origin", choices=("direct-cli", "remote-api"), default="direct-cli")
    submission.add_argument("--json", action="store_true")
    report = sub.add_parser("report", help="Deliver retained GitHub reports without invoking Codex")
    report.add_argument("--json", action="store_true")
    review = sub.add_parser("review-findings", help="Read-only local review of an exact run's original final response")
    review.add_argument("ref")
    review.add_argument("--at", required=True)
    review.add_argument("--original-final", type=Path, help="Private original final-message file; operator must establish exact run provenance")
    review.add_argument("--structured", action="store_true", help="Original response used a schema-constrained bare JSON object")
    review.add_argument("--json", action="store_true")
    release_parser = sub.add_parser("release", help="Retire an unresolved submission after stopping its unit")
    release_parser.add_argument("ref")
    release_parser.add_argument("--at", required=True)
    release_parser.add_argument("--json", action="store_true")
    release_parser.add_argument("--park", action="store_true", help="Preserve an AgentOps-created checkout before release")
    recovery = sub.add_parser("recover-dispatch", help="Offline AgentOps issue inventory")
    operations = recovery.add_subparsers(dest="operation", required=True)
    operations.add_parser("initialize", help="Fence pre-cut requests in empty offline staging").add_argument(
        "root", type=Path)
    for operation in ("capture", "restore"):
        command = operations.add_parser(operation)
        command.add_argument("root", type=Path)
        command.add_argument("archive", type=Path)
        if operation == "restore":
            command.add_argument("--expected-sha256", required=True)
    recover_parser = sub.add_parser("recover-direct",
                                   help="Reconcile a crashed CLI worker only with verified systemd evidence")
    recover_parser.add_argument("ref")
    recover_parser.add_argument("--at", required=True)
    recover_parser.add_argument("--json", action="store_true")
    recover_parser.add_argument("--park", action="store_true", help="Preserve an identity-bound checkout before direct recovery")
    writer = sub.add_parser("workspace-run", help="Run local command holding the AgentOps repository writer lock")
    writer.add_argument("--actor", choices=("terminal", "remote"), default="terminal")
    writer.add_argument("--cwd")
    writer.add_argument("repository")
    writer.add_argument("argv", nargs=argparse.REMAINDER)
    session = sub.add_parser("workspace-session-run", help="Run command under an existing MCP workspace session")
    session.add_argument("session_id")
    session.add_argument("argv", nargs=argparse.REMAINDER)
    lease = sub.add_parser("workspace-lease", help="Local repository lease adapter (activation gated)")
    lease.add_argument("action", choices=("acquire", "renew", "release", "reconcile", "status", "list", "archives"))
    lease.add_argument("repository", nargs="?")
    lease.add_argument("--owner")
    lease.add_argument("--ttl", type=int, default=1800)
    enroll = sub.add_parser("workspace-enroll", help="Explicitly enroll an idle existing managed checkout")
    enroll.add_argument("repository")
    enroll.add_argument("--json", action="store_true")
    sub.add_parser("coordination-exchange", help=argparse.SUPPRESS)
    canary = sub.add_parser("coordination-canary", help="Inspect or prepare only the isolated synthetic coordination fixture")
    canary.add_argument("action", choices=("prepare","retire","replay","status"))
    coordination = sub.add_parser("coordination-reconcile", help="Reconcile an exact terminal shared reservation; never execute")
    coordination.add_argument("ref")
    coordination.add_argument("--at", required=True)
    coordination.add_argument("--json", action="store_true")
    preview_parser = sub.add_parser("preview", help="Read the trusted issue execution prompt without dispatch")
    preview_parser.add_argument("ref")
    preview_parser.add_argument("--execution-mode", required=True, choices=("automatic",))
    preview_parser.add_argument("--json", action="store_true")
    observation = sub.add_parser("observe", help="Inspect a previously submitted issue and timestamp")
    observation.add_argument("ref")
    observation.add_argument("--at", required=True)
    observation.add_argument("--json", action="store_true")
    history_parser = sub.add_parser("history", help="List local accepted executions")
    history_parser.add_argument("--limit", type=int, default=20, help="Maximum entries (1-1000)")
    history_parser.add_argument("--json", action="store_true")
    for name in ("issues", "status"):
        sub.add_parser(name).add_argument("--json", action="store_true")
    issues_page = sub.add_parser("issues-page", help="Read a single bounded GitHub issue page")
    issues_page.add_argument("--limit", type=int, default=25, help="Page size (1-50)")
    issues_page.add_argument("--cursor", help="Continuation returned for the same options")
    issues_page.add_argument("--node-filter")
    issues_page.add_argument("--issue-label")
    issues_page.add_argument("--json", action="store_true")
    adopt = sub.add_parser("adopt")
    modes = adopt.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true")
    modes.add_argument("--verify", action="store_true")
    adopt.add_argument("--include-auth", action="store_true")
    adopt.add_argument("--with-sound", action="store_true", help="Install supported Codex completion notification")
    adopt.add_argument("--force", action="store_true")
    adopt.add_argument("--json", action="store_true")
    notify = sub.add_parser("notify", help="Handle supported Codex external notify JSON payload")
    notify.add_argument("payload")
    notify.add_argument("--json", action="store_true")
    hook = sub.add_parser("hook")
    hook.add_argument("event", choices=EVENTS)
    hook.add_argument("--json", action="store_true")
    worker = sub.add_parser("discover-worker", help="Persistent discovery only; never execute")
    worker.add_argument("--interval", type=int, default=60, metavar="SECONDS")
    worker.add_argument("--json", action="store_true")
    discovery = sub.add_parser("discover-tick", help="One read-only discovery pass; no execution")
    discovery.add_argument("--json", action="store_true")
    reconciliation = sub.add_parser("reconcile-tick", help="Verify existing ledger entries only; never dispatch")
    reconciliation.add_argument("--json", action="store_true")
    tasks = sub.add_parser("tasks", help="Read durable task ledger; never dispatch")
    tasks.add_argument("--json", action="store_true")
    tasks.add_argument("--issue", help="Optional issue identity for task and audit events")
    registry = sub.add_parser("registry", help="Inspect or import validated Remote targets; no execution")
    registry.add_argument("--json", action="store_true")
    registry.add_argument("--refresh-file", type=Path, help="Read a Remote deploy-targets JSON snapshot")
    registry.add_argument("--sync", action="store_true", help="Read installed gway-remote deploy-targets export")
    schedule = sub.add_parser("schedule", help="Persist a one-shot future execution; does not run Codex")
    schedule.add_argument("ref")
    schedule.add_argument("--execution-mode", required=True, choices=("automatic",))
    schedule.add_argument("--run-at", required=True)
    schedule.add_argument("--at", help="Frozen submission identity for idempotent transport retries")
    schedule.add_argument("--json", action="store_true")
    scheduled_list = sub.add_parser("schedule-list", help="List persisted schedules")
    scheduled_list.add_argument("--json", action="store_true")
    scheduled_show = sub.add_parser("schedule-show", help="Inspect one schedule")
    scheduled_show.add_argument("schedule_id")
    scheduled_show.add_argument("--json", action="store_true")
    scheduled_cancel = sub.add_parser("schedule-cancel", help="Cancel an unclaimed schedule")
    scheduled_cancel.add_argument("schedule_id")
    scheduled_cancel.add_argument("--json", action="store_true")
    scheduled_tick = sub.add_parser("schedule-tick", help="Explicit opt-in scheduler pass")
    scheduled_tick.add_argument("--json", action="store_true")
    pickup_preview = sub.add_parser("pickup-preview", help="Read-only automatic issue pickup preflight")
    pickup_preview.add_argument("--json", action="store_true")
    spare = sub.add_parser("spare-budget", help="Estimate expiring quota without starting work")
    spare.add_argument("--normal-weekly-per-hour", type=float)
    spare.add_argument("--task-weekly-percent", type=float)
    spare.add_argument("--task-five-hour-percent", type=float)
    spare.add_argument("--task-minutes", type=float)
    spare.add_argument("--weekly-reserve", type=float, default=10)
    spare.add_argument("--five-hour-reserve", type=float, default=20)
    spare.add_argument("--profile", type=Path, help="Private JSON calibration profile")
    spare.add_argument("--json", action="store_true")
    sub.add_parser("pickup-status", help="Read automatic pickup activation and durable assignments").add_argument("--json", action="store_true")
    recurring = sub.add_parser("schedule-recurring",
                               help="Define PAUSED recurring issue schedule; opt in with recurring-resume")
    recurring.add_argument("ref")
    recurring.add_argument("--execution-mode", required=True, choices=("automatic",))
    recurring.add_argument("--every", required=True)
    recurring.add_argument("--until", choices=("closed",), required=True)
    selector = recurring.add_mutually_exclusive_group()
    selector.add_argument("--title-prefix")
    selector.add_argument("--title-regex")
    recurring.add_argument("--max-runs", type=int, default=100)
    recurring.add_argument("--no-progress-limit", type=int, default=3)
    recurring.add_argument("--json", action="store_true")
    recurring_list = sub.add_parser("recurring-list", help="List recurring definitions and per-issue state")
    recurring_list.add_argument("--json", action="store_true")
    recurring_show = sub.add_parser("recurring-show", help="Inspect a recurring definition")
    recurring_show.add_argument("definition_id")
    recurring_show.add_argument("--json", action="store_true")
    for operation in ("pause", "resume", "cancel"):
        action = sub.add_parser("recurring-" + operation, help=operation + " an existing definition")
        action.add_argument("definition_id")
        action.add_argument("--json", action="store_true")
    for op in ("create", "status", "pause", "resume", "cancel"):
        sub.add_parser("daily-health-"+op).add_argument("--json", action="store_true")
        sub.add_parser("self-select-"+op, help="Manage the owner-authorized self-select schedule").add_argument("--json", action="store_true")
    sub.add_parser("self-select-preview", help="Preview self-selection without a claim or dispatch").add_argument("--json", action="store_true")
    inspect_turn = sub.add_parser("app-server-inspect", help="Read exact recorded turn evidence; never resume, interrupt or release")
    inspect_turn.add_argument("ref")
    inspect_turn.add_argument("--at", required=True)
    inspect_turn.add_argument("--json", action="store_true")
    interrupt_turn = sub.add_parser("app-server-interrupt", help="Request interruption of an exact live managed dispatch; no release")
    interrupt_turn.add_argument("ref")
    interrupt_turn.add_argument("--at", required=True)
    interrupt_turn.add_argument("--json", action="store_true")
    resume_worker = sub.add_parser("quota-resume-worker", help=argparse.SUPPRESS)
    resume_worker.add_argument("ref")
    resume_worker.add_argument("--at",required=True)
    resume_worker.add_argument("--generation",type=int,required=True)
    resume_reconcile = sub.add_parser("quota-resume-reconcile",help="Reconcile exact stopped resume generation; never replay a turn")
    resume_reconcile.add_argument("ref")
    resume_reconcile.add_argument("--at",required=True)
    resume_reconcile.add_argument("--generation",type=int,required=True)
    resume_reconcile.add_argument("--retire",action="store_true",help="Preserve and retire an exact inactive ambiguous generation; no replay")
    for op in ("inspect","interrupt"):
        command=sub.add_parser("quota-resume-"+op,help="Exact resume generation "+op+"; never releases")
        command.add_argument("ref")
        command.add_argument("--at",required=True)
        command.add_argument("--generation",type=int,required=True)
    quota = sub.add_parser("quota-diagnostic", help="Read live quota and sanitized RPC diagnostics; no inference or dispatch")
    quota.add_argument("--json", action="store_true")
    ready = sub.add_parser("readiness", help="Inspect prerequisites in this process context; no dispatch")
    ready.add_argument("--json", action="store_true")
    return parser


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "terminal":
        from .terminal import main as terminal_main
        return terminal_main(argv[1:])
    if argv and argv[0] == "voice":
        from .voice import main as voice_main
        return voice_main(argv[1:])
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "recover-dispatch":
        from .dispatch_recovery import run
        return run(args)
    try:
        load_runtime_environment()
    except (OSError, UnicodeError, ValueError):
        result = envelope(args.command, "error", error={
            "code": "runtime_configuration_invalid",
            "message": "Agent runtime configuration is unavailable"})
        if service_result(args.command, True, {}):
            return 1
        if getattr(args, "json", False):
            print(json_line(result))
        else:
            print("agent: runtime configuration is unavailable", file=sys.stderr)
        return 1
    if args.command == "codex-bridge":
        from .codex_native_bridge import main as bridge_main
        return bridge_main()
    if args.command == "task":
        from .background_cli import run
        return run(args)
    if args.command == "app-server-inspect":
        from .app_server_recovery import inspect as inspect_app_server
        data = inspect_app_server(args.ref, args.at)
        ok = data["state"] in ("terminal_evidence", "turn_nonterminal")
        print(json_line(envelope(args.command, "ok" if ok else "degraded", data=data))
              if args.json else "App Server evidence: " + data["state"])
        return 0 if ok else 1
    if args.command == "app-server-interrupt":
        from .app_server_journal import Journal
        try:
            data = Journal(args.ref, args.at).request_interrupt()
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            data = {"state": "interrupt_unavailable", "release_authorized": False}
        ok = data["state"] in ("interrupt_requested", "interrupt_sent", "interrupt_acknowledged")
        print(json_line(envelope(args.command, "ok" if ok else "degraded", data=data))
              if args.json else "App Server interruption: " + data["state"])
        return 0 if ok else 1
    if args.command == "quota-resume-worker":
        from .quota_resume import execute as resume_quota, failure_diagnostic
        try:
            data=resume_quota(args.ref,args.at,generation=args.generation)
            print(json_line(data))
            return 0 if data["state"]=="finished" else 1
        except (OSError,ValueError,RuntimeError,TypeError,KeyError,sqlite3.Error,subprocess.SubprocessError) as exc:
            print(json_line(failure_diagnostic(exc)),file=sys.stderr)
            return 1
    if args.command in ("quota-resume-inspect","quota-resume-interrupt"):
        from .quota_resume import inspect_segment,interrupt_segment
        try:
            operation=inspect_segment if args.command=="quota-resume-inspect" else interrupt_segment
            print(json_line(operation(args.ref,args.at,generation=args.generation)))
            return 0
        except (OSError,ValueError,RuntimeError,TypeError,KeyError):
            print(json_line({"state":"quota_resume_unconfirmed"}),file=sys.stderr)
            return 1
    if args.command == "quota-resume-reconcile":
        from .quota_resume import reconcile
        try:
            data=reconcile(args.ref,args.at,generation=args.generation,retire=args.retire)
            print(json_line(data))
            return 0
        except (OSError,ValueError,RuntimeError,TypeError,KeyError,sqlite3.Error,subprocess.SubprocessError):
            print(json_line({"state":"quota_resume_unconfirmed"}),file=sys.stderr)
            return 1
    if args.command == "quota-diagnostic":
        from .pickup_budget import read_live_budgets_diagnostic
        data = read_live_budgets_diagnostic()
        ok = data["stage"] == "ok"
        print(json_line(envelope(args.command, "ok" if ok else "degraded", data=data))
              if args.json else "Codex quota probe: " + data["stage"] +
              (" (" + data["reason"] + ")" if data["reason"] else ""))
        return 0 if ok else 1
    if args.command == "readiness":
        from .readiness import check
        data = check()
        result = envelope("readiness", "ok" if data["ready"] else "degraded", data=data)
        print(json_line(result) if args.json else "\n".join(
            ["Agent Ops readiness (calling process):"] +
            [f"  {key}: {value}" for key, value in data["checks"].items()] +
            [data["context"], data["limitations"]]))
        return 0 if data["ready"] else 1
    if args.command == "issue":
        try:
            parse_issue_ref(args.ref, args.repo)
            if args.at is not None:
                timestamp(args.at)
        except ValueError as exc:
            parser.error(str(exc))
    if args.command == "spare-budget":
        from datetime import datetime, timezone
        from .pickup_budget import read_live_budgets
        from .spare_budget import estimate
        try:
            import json
            inputs = dict(normal_weekly_per_hour=args.normal_weekly_per_hour,
                task_weekly_percent=args.task_weekly_percent,
                task_five_hour_percent=args.task_five_hour_percent,
                task_minutes=args.task_minutes, weekly_reserve=args.weekly_reserve,
                five_hour_reserve=args.five_hour_reserve)
            if args.profile:
                from .environment import _regular_private_file
                _regular_private_file(args.profile)
                if args.profile.stat().st_size > 4096:
                    raise ValueError("profile_too_large")
                profile = json.loads(args.profile.read_text(encoding="utf-8"))
                required = {"normal_weekly_per_hour", "task_weekly_percent", "task_five_hour_percent", "task_minutes", "weekly_reserve", "five_hour_reserve"}
                if not isinstance(profile, dict) or set(profile) not in (required, required - {"task_five_hour_percent", "five_hour_reserve"}):
                    raise ValueError("invalid_profile")
                if any(value is not None for value in (args.normal_weekly_per_hour, args.task_weekly_percent, args.task_five_hour_percent, args.task_minutes)) or args.weekly_reserve != 10 or args.five_hour_reserve != 20:
                    raise ValueError("ambiguous_calibration")
                inputs = profile
            live = read_live_budgets()
            data = estimate(live, now=datetime.now(timezone.utc), **inputs)
            # Presentation only, after the live estimate. Never read display cache here.
            presentation = status_data(**live)
            data["quota"] = presentation["quota"]
            data["budget_pacing"] = presentation["budget_pacing"]
            result, code = envelope(args.command, "ok", data=data), 0
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, OverflowError):
            result, code = envelope(args.command, "error", error={"code": "spare_budget_unavailable"}), 1
        print(json_line(result) if args.json else str(result))
        return code
    if args.command == "pickup-status":
        from .pickup_activation import status as pickup_status
        try:
            result, code = envelope(args.command, "ok", data=pickup_status()), 0
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            result, code = envelope(args.command, "error", error={"code": "pickup_status_unavailable"}), 1
        print(json_line(result) if args.json else str(result))
        return code
    if args.command == "pickup-preview":
        from .pickup_preview import preview
        try:
            data = preview()
            result, code = envelope(args.command, "ok", data=data), 0
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            result, code = envelope(args.command, "error", error={
                "code": "pickup_preview_unavailable",
                "message": "Pickup preflight unavailable"}), 1
        print(json_line(result) if args.json else str(result))
        return code
    if args.command in ("schedule", "schedule-list", "schedule-show",
                        "schedule-cancel", "schedule-tick"):
        from . import scheduler
        try:
            if args.command == "schedule":
                data = scheduler.create(args.ref, args.run_at, request_at=args.at, execution_mode=args.execution_mode)
            elif args.command == "schedule-list":
                data = {"schedules": scheduler.list_schedules()}
            elif args.command == "schedule-show":
                data = scheduler.inspect(args.schedule_id)
            elif args.command == "schedule-cancel":
                data = scheduler.cancel(args.schedule_id)
            else:
                data = scheduler.tick()
                try:
                    from .stale_recovery import reconcile_orphan_grants, reconcile_pending
                    local_recovered = reconcile_pending(max_candidates=1)
                    if local_recovered["recovered"] or local_recovered["unresolved"]:
                        data["stale_local_reservations"] = local_recovered
                    recovered = reconcile_orphan_grants()
                    if recovered["recovered"] or recovered["unresolved"]:
                        data["stale_grants"] = recovered
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
                    data["stale_grants_error"] = "stale_grant_recovery_failed"
                try:
                    from .external_lease_recovery import sweep as sweep_external_leases
                    from .dispatch import DEFAULT_STATE
                    leases = sweep_external_leases(DEFAULT_STATE)
                    if leases["recovered"] or leases["unresolved"]:
                        data["external_lease_recovery"] = leases
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
                    data["external_lease_recovery_error"] = "external_lease_recovery_failed"
                try:
                    from .distributed_leases import sweep as sweep_distributed
                    from .dispatch import DEFAULT_STATE
                    distributed = sweep_distributed(DEFAULT_STATE)
                    if distributed["recovered"] or distributed["unresolved"]:
                        data["distributed_lease_recovery"] = distributed
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
                    data["distributed_lease_recovery_error"] = "distributed_lease_recovery_failed"
                try:
                    from .workspace_sessions import sweep as sweep_sessions
                    sessions = sweep_sessions(DEFAULT_STATE)
                    if sessions["closed"] or sessions["unresolved"]:
                        data["workspace_session_recovery"] = sessions
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
                    data["workspace_session_recovery_error"] = "workspace_session_recovery_failed"
                try:
                    from .external_receipts import sweep as sweep_external_receipts
                    receipts=sweep_external_receipts(DEFAULT_STATE)
                    if receipts["observed"]:
                        data["external_receipts"]=receipts
                except (OSError,ValueError,RuntimeError,KeyError,TypeError,subprocess.SubprocessError):
                    data["external_receipts_error"]="external_receipts_unavailable"
                try:
                    from .quota_probe import tick as tick_quota_probe
                    probe = tick_quota_probe(DEFAULT_STATE)
                    if probe["state"] != "disabled":
                        data["quota_probe"] = probe
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
                    data["quota_probe_error"] = "quota_probe_unavailable"
                try:
                    from .quota_resume import tick as tick_quota_resume, sweep as sweep_quota_resume
                    recovered=sweep_quota_resume(DEFAULT_STATE)
                    if recovered["reconciled"] or recovered["unresolved"]:
                        data["quota_resume_recovery"]=recovered
                    resumed=tick_quota_resume(DEFAULT_STATE)
                    if resumed["state"]!="disabled":
                        data["quota_resume"]=resumed
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError):
                    data["quota_resume_error"]="quota_resume_unavailable"
                try:
                    from .nonblocking import tick_explicit
                    explicit = tick_explicit()
                    if explicit:
                        data["explicit_submissions"] = explicit
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError, sqlite3.Error):
                    data["explicit_submissions_error"] = "explicit_submission_tick_failed"
                try:
                    from .background import tick as background_tick
                    background = background_tick()
                    if background["enabled"]:
                        data["background"] = background
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError):
                    data["background_error"] = "background_tick_failed"
                try:
                    from .continuation import tick as continuation_tick
                    continued = continuation_tick()
                    if continued["enabled"]:
                        data["continuation"] = continued
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError):
                    data["continuation_error"] = "continuation_tick_failed"
                from .daily_health_runtime import tick as daily_tick
                from .recurring_runtime import tick as recurring_tick
                recurring = recurring_tick()
                if recurring["processed"] or recurring.get("deferred"):
                    data["recurring"] = recurring
                try:
                    daily = daily_tick()
                    if daily:
                        data["daily_health"] = daily
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError):
                    data["daily_health_error"] = "daily_health_tick_failed"
                try:
                    from .self_select_runtime import tick as self_select_tick
                    selected = self_select_tick()
                    if selected:
                        data["self_select"] = selected
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError, sqlite3.Error):
                    data["self_select_error"] = "self_select_tick_failed"
                try:
                    from .pickup_runtime import tick as pickup_tick
                    data["pickup"] = pickup_tick()
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError, sqlite3.Error):
                    data["pickup_error"] = "pickup_tick_failed"
            result, code = envelope(args.command, "ok", data=data), 0
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            result, code = envelope(args.command, "error", error={
                "code": "schedule_unavailable",
                "message": "Schedule operation failed or admission was denied"}), 1
        if service_result(args.command, code, result.get("data") or {}):
            return code
        print(json_line(result) if args.json else
              (str(data) if code == 0 else "Schedule unavailable"))
        return code
    if args.command == "self-select-preview":
        try:
            from .self_select_runtime import preview as self_select_preview
            result, code = envelope(args.command, "ok", data=self_select_preview()), 0
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
            result, code = envelope(args.command, "error", error={"code": "self_select_preview_unavailable"}), 1
        print(json_line(result) if args.json else str(result))
        return code
    if args.command.startswith("self-select-"):
        from . import self_select_store as selected
        import socket
        op = args.command.removeprefix("self-select-")
        try:
            if op != "status" and socket.gethostname() != "gway-001":
                raise ValueError("wrong_node")
            data = selected.inspect() if op == "status" else selected.create() if op == "create" else selected.transition(op)
            if op == "status":
                from .self_select_runtime import profile
                try:
                    data["calibration"] = profile()
                except (OSError, ValueError, TypeError):
                    data["calibration"] = None
                try:
                    from . import adaptive_budget
                    data["adaptive_observations"] = adaptive_budget.summary(
                        adaptive_budget.samples(context=adaptive_budget.context_id()))
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
                    data["adaptive_observations"] = {"mode": "shadow", "history": "unavailable"}
                try:
                    from .self_select_runtime import budget as self_select_budget
                    data["budget_estimate"] = self_select_budget()
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError):
                    data["budget_estimate"] = None
            result, code = envelope(args.command, "ok", data=data), 0
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            result, code = envelope(args.command, "error", error={"code": "self_select_unavailable"}), 1
        print(json_line(result) if args.json else str(result))
        return code
    if args.command.startswith("daily-health-"):
        from . import daily_health_store as daily
        import socket
        op = args.command.removeprefix("daily-health-")
        try:
            if op != "status" and socket.gethostname() != "gway-001":
                raise ValueError("wrong_node")
            data = daily.inspect() if op == "status" else daily.create() if op == "create" else daily.transition(op)
            result, code = envelope(args.command, "ok", data=data), 0
        except (OSError, ValueError, RuntimeError):
            result, code = envelope(args.command, "error", error={"code":"daily_health_unavailable","message":"Daily health operation unavailable"}), 1
        print(json_line(result) if args.json else str(result))
        return code
    if args.command in ("schedule-recurring", "recurring-list", "recurring-show",
                        "recurring-pause", "recurring-resume", "recurring-cancel"):
        from . import recurring_store
        try:
            if args.command == "schedule-recurring":
                data = recurring_store.define(args.ref, args.every,
                    title_prefix=args.title_prefix, title_regex=args.title_regex,
                    max_runs=args.max_runs, no_progress_limit=args.no_progress_limit,
                    execution_mode=args.execution_mode)
            elif args.command == "recurring-list":
                data = recurring_store.snapshot(path=recurring_store.default_ledger_path())
            elif args.command == "recurring-show":
                data = recurring_store.get(args.definition_id)
            else:
                data = recurring_store.transition(args.definition_id,
                    args.command.removeprefix("recurring-"))
            result, code = envelope(args.command, "ok", data=data), 0
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            result, code = envelope(args.command, "error", error={
                "code": "recurring_unavailable",
                "message": "Recurring operation unavailable or not permitted"}), 1
        print(json_line(result) if args.json else
              (str(data) if code == 0 else "Recurring operation unavailable"))
        return code
    if args.command == "discover-worker":
        from .discovery_worker import run_forever
        import signal
        path = Path(os.environ.get("GWAY_AGENT_LEDGER_PATH",
                       str(Path.home() / ".local/state/gway-agent-ops/tasks.sqlite3")))
        stopping = False
        def stop_worker(signum, frame):
            nonlocal stopping
            stopping = True
        signal.signal(signal.SIGTERM, stop_worker)
        signal.signal(signal.SIGINT, stop_worker)
        try:
            run_forever(ledger_path=path, interval=args.interval,
                        stop=lambda: stopping,
                        report=lambda result: print(json_line(envelope(
                            "discover-worker", "degraded" if result["errors"] else "ok",
                            data=result)), flush=True))
        except ValueError as exc:
            parser.error(str(exc))
        return 0
    if args.command in ("discover-tick", "reconcile-tick"):
        from .task_ledger import TaskLedger
        from .discovery_worker import tick, reconcile
        path = Path(os.environ.get("GWAY_AGENT_LEDGER_PATH",
                       str(Path.home() / ".local/state/gway-agent-ops/tasks.sqlite3")))
        try:
            with TaskLedger(path) as ledger:
                data = reconcile(ledger) if args.command == "reconcile-tick" else tick(ledger)
            if service_result(args.command, bool(data["errors"]), data):
                return int(bool(data["errors"]))
            print(json_line(envelope(args.command,
                                     "degraded" if data["errors"] else "ok", data=data)))
            return 1 if data["errors"] else 0
        except (OSError, ValueError, sqlite3.Error) as exc:
            if service_result(args.command, True, {}):
                return 1
            print(json_line(envelope(args.command, "error",
                                     error={"code": "discovery_unavailable",
                                            "message": str(exc)})))
            return 1
    if args.command == "tasks":
        from .task_ledger import TaskLedger
        path = Path(os.environ.get("GWAY_AGENT_LEDGER_PATH",
                       str(Path.home() / ".local/state/gway-agent-ops/tasks.sqlite3")))
        try:
            with TaskLedger(path) as ledger:
                data = {"tasks": ledger.list_tasks(), "registry": ledger.registry_status()}
                if args.issue is not None:
                    data["tasks"] = [row for row in data["tasks"] if row["issue"] == args.issue]
                    data["events"] = ledger.events_for(args.issue)
                    data["provenance"] = ledger.provenance_for(args.issue)
            result, code = envelope("tasks", "ok", data=data), 0
        except (OSError, ValueError):
            result, code = envelope("tasks", "error", error={
                "code": "ledger_unavailable", "message": "Task ledger unavailable"}), 1
        print(json_line(result) if args.json else
              (data["tasks"] if code == 0 else "Task ledger unavailable"))
        return code
    if args.command == "registry":
        from .task_ledger import TaskLedger
        import json
        path = Path(os.environ.get("GWAY_AGENT_LEDGER_PATH",
                       str(Path.home() / ".local/state/gway-agent-ops/tasks.sqlite3")))
        try:
            with TaskLedger(path) as ledger:
                if args.sync and args.refresh_file is not None:
                    raise ValueError("choose --sync or --refresh-file")
                if args.sync:
                    try:
                        output = subprocess.run(
                            ["gway-remote", "deploy-targets", "--json"],
                            capture_output=True, text=True, check=True, timeout=20)
                        ledger.refresh_repositories(output.stdout)
                    except (OSError, subprocess.SubprocessError, ValueError):
                        ledger.invalidate_registry()
                        raise ValueError("Remote target export unavailable")
                if args.refresh_file is not None:
                    try:
                        raw = args.refresh_file.read_text(encoding="utf-8")
                    except OSError:
                        ledger.invalidate_registry()
                        raise
                    ledger.refresh_repositories(raw)
                data = ledger.registry_status()
            result = envelope("registry", "ok" if data["healthy"] else "degraded", data=data)
            code = 0 if data["healthy"] else 1
        except (OSError, ValueError) as exc:
            result = envelope("registry", "error", error={
                "code": "registry_unavailable", "message": str(exc)})
            code = 1
        print(json_line(result) if args.json else
              (result["data"]["repositories"] if code == 0 else "Registry unavailable"))
        return code
    if args.command == "submit":
        from .nonblocking import submit
        from .github_issues import IssueRejected
        try:
            from .restore_issue import incoming_at
            at = incoming_at(args.at) if args.origin == "remote-api" else args.at
            data = submit(args.ref, at, execution_mode=args.execution_mode,
                          source=args.origin, trigger=("authenticated-agent-issue"
                          if args.origin == "remote-api" else "cli-submit"))
            result = envelope("submit", "ok", data=data)
            code = 0
        except IssueRejected as exc:
            reason = exc.code if exc.code == "invalid_issue_labels" else "submission_unavailable"
            message = ("Issue label metadata unavailable" if reason == "invalid_issue_labels"
                       else "Unable to request invocation")
            result = envelope("submit", "error", error={"code": reason, "message": message})
            code = 1
        except ValueError as exc:
            # Only expose recognized, non-sensitive preflight codes. Never
            # serialize arbitrary exception text from filesystem or GitHub.
            preflight = {
                "agent_cli_not_found": "Agent Ops executable is unavailable",
                "agent_workspace_not_configured": "Configure the Agent Ops workspace root",
                "agent_workspace_unavailable": "Agent Ops workspace is unavailable",
                "agent_workspace_unsafe": "Agent Ops workspace permissions are unsafe",
                "agent_systemd_run_unavailable": "systemd-run is unavailable",
                "agent_user_bus_unavailable": "Agent Ops user systemd bus is unavailable",
                "invalid_issue_ref": "Invalid issue reference",
                "invalid_timestamp": "Invalid dispatch timestamp",
            }
            reason = str(exc)
            safe = reason in preflight
            result = envelope("submit", "error", error={
                "code": reason if safe else "submission_unavailable",
                "message": preflight[reason] if safe else "Unable to request invocation"})
            code = 1
        except (OSError, KeyError, TypeError):
            result = envelope("submit", "error", error={
                "code": "submission_unavailable", "message": "Unable to request invocation"})
            code = 1
        if args.json:
            print(json_line(result))
        else:
            print(result["data"]["state"] if code == 0 else "Submission unavailable")
        return code
    if args.command == "review-findings":
        from .result_recovery import review_original
        try:
            data = review_original(args.ref, args.at, source=args.original_final,
                                   structured=args.structured)
            print(json_line(envelope(args.command, "ok", data=data)))
            return 0
        except (OSError, ValueError, TypeError):
            print(json_line(envelope(args.command, "error", error={"code": "findings_review_unavailable"})))
            return 1
    if args.command == "report":
        from .reporting import flush
        try:
            data = flush()
            status, code = ("ok", 0) if data["pending"] == 0 else ("error", 1)
            result = envelope("report", status, data=data,
                              error=None if code == 0 else {
                                  "code": "report_delivery_pending",
                                  "message": "Some durable reports remain queued"})
        except (OSError, ValueError, RuntimeError):
            code = 1
            result = envelope("report", "error", error={
                "code": "report_delivery_unavailable",
                "message": "Unable to process durable reports"})
        if service_result(args.command, code, result.get("data") or {}):
            return code
        print(json_line(result) if args.json else
              (str(result["data"]) if code == 0 else "Report delivery incomplete"))
        return code
    if args.command == "status":
        from .admission_status import status as admission_status
        try:
            admission = admission_status()
            from .codex_budget import read_display_budgets
            budgets = read_display_budgets()
            data = status_data(active=not admission["available"], **budgets)
            data["admission"] = admission
            from .pickup_activation import status as pickup_status
            data["pickup"] = pickup_status()
            from .coordination import coordination_status
            data["coordination"] = coordination_status()
            result, code = envelope("status", "ok", data=data), 0
        except (ValueError, OSError, KeyError, TypeError):
            result, code = envelope("status", "error", error={
                "code": "status_unavailable", "message": "Admission state unavailable"}), 1
        print(json_line(result) if args.json else
              (admission["state"] if code == 0 else "Status unavailable"))
        return code
    if args.command == "release":
        from .nonblocking import release
        try:
            data = release(args.ref, args.at, **({"park_workspace": True} if args.park else {}))
            result, code = envelope("release", "ok", data=data), 0
        except (ValueError, OSError):
            result, code = envelope("release", "error", error={
                "code": "release_unavailable", "message": "Cannot safely release request"}), 1
        print(json_line(result) if args.json else
              (result["data"]["state"] if code == 0 else "Release unavailable"))
        return code
    if args.command == "coordination-canary":
        import json
        from .coordination import canary
        try:
            print(json.dumps(canary(args.action),separators=(",", ":")))
            return 0
        except (OSError,ValueError,RuntimeError,TypeError,KeyError,sqlite3.Error):
            return 1
    if args.command == "coordination-exchange":
        # Internal fixed receiver protocol, never a federated tool.
        import json
        from .coordination import exchange
        try:
            request = json.loads(sys.stdin.buffer.read(32769))
            print(json.dumps(exchange(request), separators=(",", ":")))
            return 0
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            return 1
    if args.command == "coordination-reconcile":
        from .coordination import reconcile_terminal
        try:
            data = reconcile_terminal(args.ref, args.at)
            result, code = envelope(args.command, "ok", data=data), 0
        except (ValueError, OSError, RuntimeError, TypeError, KeyError):
            result, code = envelope(args.command, "error", error={"code": "coordination_unavailable",
                "message": "Shared reservation could not be safely reconciled"}), 1
        print(json_line(result) if args.json else
              (data["state"] if code == 0 else "Coordination reconciliation unavailable"))
        return code
    if args.command == "workspace-session-run":
        from .workspace_sessions import run as run_session
        try:
            command = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
            return run_session(args.session_id, command)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            print("agent: workspace session unavailable", file=sys.stderr)
            return 1
    if args.command == "workspace-lease":
        from .repository_leases import manage
        try:
            data = manage(args.action, args.repository, owner=args.owner, ttl=args.ttl, token=os.environ.get("GWAY_RESERVATION"))
            print(json_line(data))
            return 0
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            print(json_line({"error": "repository_lease_unavailable"}), file=sys.stderr)
            return 1
    if args.command == "workspace-run":
        from .workspace_access import run as run_workspace
        try:
            command = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
            return run_workspace(args.repository, command, actor=args.actor, cwd=args.cwd, **({"token": os.environ["GWAY_RESERVATION"]} if "GWAY_RESERVATION" in os.environ else {}))
        except (OSError, ValueError, RuntimeError):
            print("agent: workspace writer unavailable", file=sys.stderr)
            return 1
    if args.command == "workspace-enroll":
        from .workspace_parking import enroll as enroll_workspace
        try:
            data = enroll_workspace(args.repository)
            result, code = envelope(args.command, "ok", data=data), 0
        except (OSError, ValueError, RuntimeError):
            result, code = envelope(args.command, "error", error={"code": "workspace_enrollment_unavailable"}), 1
        print(json_line(result) if args.json else ("Enrolled" if code == 0 else "Enrollment unavailable"))
        return code
    if args.command == "recover-direct":
        from .direct_recovery import recover_direct
        try:
            data = recover_direct(args.ref, args.at, **({"park_workspace": True} if args.park else {}))
            result, code = envelope("recover-direct", "ok", data=data), 0
        except (ValueError, OSError, RuntimeError):
            result, code = envelope("recover-direct", "error", error={
                "code": "direct_recovery_unavailable",
                "message": "No independently verified inactive direct worker"}), 1
        print(json_line(result) if args.json else
              (result["data"]["state"] if code == 0 else "Direct recovery unavailable"))
        return code
    if args.command == "preview":
        from .executor import preview, ExecutionError
        from .github_issues import IssueRejected
        try:
            data = {**preview(args.ref), "execution_mode": args.execution_mode}
            result, code = envelope("preview", "ok", data=data), 0
        except (ValueError, OSError, IssueRejected, ExecutionError):
            result, code = envelope("preview", "error", error={"code": "preview_unavailable", "message": "Trusted prompt unavailable"}), 1
        print(json_line(result) if args.json else (data["prompt"] if code == 0 else "Prompt unavailable"))
        return code
    if args.command == "history":
        from .history import history
        try:
            entries = history(limit=args.limit)
            result, code = envelope("history", "ok", data={"executions": entries}), 0
        except (ValueError, OSError, KeyError, TypeError):
            result, code = envelope("history", "error", error={
                "code": "history_unavailable", "message": "Execution history unavailable"}), 1
        if args.json:
            print(json_line(result))
        elif code:
            print("Execution history unavailable", file=sys.stderr)
        elif not entries:
            print("No accepted executions.")
        else:
            for item in entries:
                delivery = ("delivered" if item["delivery_confirmed"] else
                            "retired" if item.get("delivery_retired") else
                            "pending" if item["delivery_attempted"] else "not confirmed")
                exit_code = item["exit_code"] if item["exit_code"] is not None else "-"
                print(f'{item["at"]}  {item["issue"]}  {item["state"]}  exit={exit_code}  report={delivery}')
        return code
    if args.command == "observe":
        from .observation import observe
        try:
            data = observe(args.ref, args.at)
            result = envelope("observe", "ok", data=data)
            code = 0
        except (ValueError, OSError, KeyError, TypeError):
            result = envelope("observe", "error", error={
                "code": "observation_unavailable", "message": "Unable to inspect invocation"})
            code = 1
        if args.json:
            print(json_line(result))
        else:
            print(result["data"]["state"] if code == 0 else "Observation unavailable")
        return code
    if args.command == "audit":
        from .audit import audit
        from .dispatch import Busy, Duplicate
        from .github_issues import IssueRejected
        from .executor import ExecutionError
        try:
            workspace = os.environ.get("GWAY_AGENT_WORKSPACE_ROOT", "")
            if not workspace:
                raise ExecutionError("workspace_root_missing")
            data = audit(args.ref, scope=args.scope, at=args.at,
                         workspace_root=Path(workspace))
            good = (data["status"] == "finished" and data["receipt_state"] == "receipt_valid"
                    and all(value == "PASS" for value in data["receipt"]["checks"].values()))
            status, code = ("ok", 0) if good else ("degraded", 1)
            error = None if good else {"code": data["receipt_state"],
                                       "message": "No validated audit PASS evidence"}
        except (Busy, Duplicate, IssueRejected, ExecutionError, OSError, ValueError) as exc:
            status, code, data = "error", 1, None
            error = {"code": getattr(exc, "code", "audit_unavailable"),
                     "message": "Read-only audit unavailable"}
        # Reporting retries are independent of execution and never re-invoke Codex.
        try:
            from .reporting import flush
            flush()
        except (OSError, ValueError):
            pass
        result = envelope("audit", status, data=data, error=error)
        print(json_line(result) if args.json else
              (data["receipt_state"] if data else "Audit unavailable"))
        return code
    if args.command == "issue":
        from .dispatch import Busy, Duplicate
        from .github_issues import IssueRejected
        from .executor import ExecutionError, execute, self_select_request
        try:
            workspace = os.environ.get("GWAY_AGENT_WORKSPACE_ROOT", "")
            if not workspace:
                raise ExecutionError("workspace_root_missing")
            data = execute(args.ref, repo=args.repo, at=args.at,
                           workspace_root=Path(workspace))
            status = data["status"]
            code = 0 if status in ("finished", "yielded", "quota_suspended") else 1
            error = None if code == 0 else {"code": "codex_failed", "message": "Codex returned nonzero"}
        except (Busy, Duplicate, IssueRejected, ExecutionError, OSError, ValueError) as exc:
            status = ("busy" if isinstance(exc, Busy) else
                      "duplicate" if isinstance(exc, Duplicate) else "error")
            code = 4 if isinstance(exc, Busy) else (5 if isinstance(exc, Duplicate) else 1)
            error = {"code": getattr(exc, "code", status), "message": str(exc)}
            data = None
        # Reporting failure is retained in the durable outbox; never rerun Codex.
        from .reporting import flush
        try:
            if not self_select_request(args.ref, args.at):
                flush()
        except (OSError, ValueError):
            pass
        if args.json:
            print(json_line(envelope("issue", status, data=data, error=error)))
        elif error:
            print(f"agent issue: {error['message']}", file=sys.stderr)
        else:
            print(f"Codex returned for {data['issue']} at {data['at']}; exit {data['exit_code']}")
        return code
    if args.command == "issues":
        from .issue_views import list_issues
        from .github_issues import IssueRejected
        try:
            data = {"issues": list_issues(),
                    "agent": __import__("socket").gethostname().lower()}
            status, error, code = "ok", None, 0
        except (IssueRejected, OSError, ValueError) as exc:
            data, status, code = None, "error", 1
            error = {"code": getattr(exc, "code", "issues_unavailable"),
                     "message": "Issue listing unavailable"}
        if args.json:
            print(json_line(envelope("issues", status, data=data, error=error)))
        elif error:
            print("agent issues: issue listing unavailable", file=sys.stderr)
        else:
            for row in data["issues"]:
                print(f'{row["repository"]}#{row["number"]} {row["state"]} ({row["comments"]} comments): {row["title"]}')
        return code
    if args.command == "issues-page":
        from .issue_views import list_issue_page
        from .github_issues import IssueRejected
        try:
            data = list_issue_page(limit=args.limit, cursor=args.cursor,
                                   node_filter=args.node_filter, issue_label=args.issue_label)
            result = envelope("issues-page", "ok", data=data)
            code = 0
        except (IssueRejected, OSError, ValueError, KeyError, TypeError) as exc:
            result = envelope("issues-page", "error", error={
                "code": getattr(exc, "code", "issues_unavailable"),
                "message": "Issue page unavailable"})
            code = 1
        if args.json:
            print(json_line(result))
        elif code:
            print("agent issues-page: issue page unavailable", file=sys.stderr)
        else:
            for row in data["issues"]:
                print(f'{row["repository"]}#{row["number"]} {row["state"]}: {row["title"]}')
            if data["next_cursor"]:
                print("Next cursor:", data["next_cursor"])
        return code
    if args.command == "notify":
        from .sound_notify import dispatch
        try:
            data = dispatch(args.payload)
            status, error, code = "ok", None, 0
        except ValueError:
            data, status, error, code = None, "error", {"code": "invalid_notification", "message": "Invalid notification"}, 1
        if args.json:
            print(json_line(envelope("notify", status, data=data, error=error)))
        return code
    if args.command == "adopt" and args.verify:
        result = verify()
        if args.json:
            print(json_line(envelope("adopt", "ok" if result["ready"] else "unavailable",
                                     data=result,
                                     error=None if result["ready"] else
                                     {"code": "not_ready", "message": "Agent configuration is not ready"})))
        else:
            print("Agent runtime: " + ("ready" if result["ready"] else "not ready"))
            if not result["ready"]:
                print("Problems: " + ", ".join(result["issues"]))
        return 0 if result["ready"] else 1
    if args.command == "adopt" and args.check:
        data = inspect()
        if args.json:
            print(json_line(envelope("adopt", "ok", data=data)))
        else:
            print("Codex: " + ("available" if data["codex_executable"]["available"] else "unavailable"))
            print("Configuration: " + ("readable" if data["config"]["readable"] else "unavailable"))
            print("Authentication: " + data["authentication"]["status"])
            print("Adoption: read-only check; no changes made")
        return 0
    if args.command == "adopt":
        try:
            result = adopt_config(include_auth=args.include_auth, force=args.force, with_sound=args.with_sound)
        except (OSError, ValueError) as exc:
            if args.json:
                print(json_line(envelope("adopt", "error", error={"code": "adoption_failed", "message": str(exc)})))
            else:
                print(f"agent adopt: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json_line(envelope("adopt", "ok", data=result)))
        else:
            print("Agent configuration copied to " + result["destination"])
        return 0
    if args.json:
        print(json_line(envelope(
            args.command, "not_implemented",
            data=None,
            error={"code": "not_implemented",
                   "message": "Command implementation is not available in A1"})))
    else:
        print(f"agent {args.command}: not implemented (A1 contract only)", file=sys.stderr)
    return NOT_IMPLEMENTED


if __name__ == "__main__":
    raise SystemExit(main())
