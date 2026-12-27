"""Nonblocking, single-attempt systemd dispatch of trusted issues.

A durable request marker is written before launching. Repeated transport
requests never initiate another invocation, even after a restart. A launch
failure is intentionally ambiguous rather than silently retried.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import shutil
import stat
import sqlite3
import sys
from time import monotonic

from .dispatch import DEFAULT_STATE, ISSUE, Busy, _private_directory, timestamp
from .github_issues import resolve
from .observation import observe
from .reporting import _write
from .runtime import _same_user_runtime_dir, systemd_user_environment
from .submission_states import DEFERRED, EXPLICIT, REASONS


_TERMINAL = frozenset({"finished", "codex_failed", "interrupted", "released", "preacceptance_failed", "yielded"})

def _launch_prerequisites() -> str:
    """Validate stable launch inputs *before* a durable request is recorded.

    This cannot prove the transient unit will start: failures after dispatch
    remain launch_unconfirmed to preserve at-most-once submission.
    """
    # MCP providers may inherit a stale PATH from the gateway process, even
    # after a newer immutable release and provider manifest are published.
    # The virtualenv executing this provider is the authority for its worker.
    # Resolve the root *before* launching so a current/ symlink switch cannot
    # redirect an already admitted request to a different release.
    if sys.prefix != sys.base_prefix:
        try:
            executable = str(Path(sys.prefix).resolve(strict=True) / "bin" / "agent")
        except (OSError, RuntimeError):
            raise ValueError("agent_cli_not_found") from None
    else:
        # Source/development entry points run without the immutable venv.
        executable = shutil.which("agent")
    if not executable or not Path(executable).is_file() or not os.access(executable, os.X_OK):
        raise ValueError("agent_cli_not_found")
    workspace = os.environ.get("GWAY_AGENT_WORKSPACE_ROOT", "")
    if not workspace or not Path(workspace).is_absolute():
        raise ValueError("agent_workspace_not_configured")
    if Path(workspace).is_symlink():
        raise ValueError("agent_workspace_unsafe")
    try:
        info = Path(workspace).stat()
    except OSError as exc:
        raise ValueError("agent_workspace_unavailable") from exc
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077):
        raise ValueError("agent_workspace_unsafe")
    if not shutil.which("systemd-run"):
        raise ValueError("agent_systemd_run_unavailable")
    # Node-owned non-login execution contexts may not export this variable
    # even when their own /run/user/UID/bus is already available. Validate
    # that socket instead of requiring a particular shell environment.
    if _same_user_runtime_dir() is None:
        raise ValueError("agent_user_bus_unavailable")
    from . import noninteractive
    from .runtime import runtime_context
    context = runtime_context()
    if not context["authentication_available"]:
        raise ValueError("agent_auth_unavailable")
    noninteractive.validate(context)
    return executable



MAX_PENDING = 32
MAX_WAIT = timedelta(hours=24)
_COORDINATION_FAILURE = (OSError, ValueError, RuntimeError, sqlite3.Error)


def _local_admission(root, ref, at, source):
    from .capacity import capacity, issue_mode, locked, unresolved, repo_lock, same_scope, task_lock, writer_record_present
    scoped = issue_mode()
    from .continuation import pending_repo, incoming

    if locked(root / "execution.lock"):
        return {"reason": "legacy_executor_active"}
    if writer_record_present(root, ref):
        return {"reason": "repository_active"}
    from .repository_leases import present as repository_lease_present
    if locked(task_lock(root, ref)) or locked(repo_lock(root, ref)) or repository_lease_present(root, ref):
        return {"reason": "repository_active"}
    continuation = incoming(ref, at, root)
    from .quota_suspension import pending_repo as quota_pending_repo
    if quota_pending_repo(ref, root, issue_scoped=scoped) or pending_repo(ref, at, root, issue_scoped=scoped) or (continuation is not None and source != "continuation"):
        return {"reason": "suspended_continuation"}
    if source == "continuation" and continuation is None:
        raise ValueError("invalid_continuation")
    active = unresolved(root)
    if len(active) >= capacity():
        return {"reason": "capacity_full", "active_count": len(active)}
    same_repo = next((row for row in active
                      if same_scope(row[0], ref, issue_scoped=scoped)), None)
    if same_repo is not None:
        return {"reason": "repository_active", "active_issue": same_repo[0]}
    return None


def _request_files(requests):
    for path in requests.glob("*.json"):
        if path.is_symlink():
            raise ValueError("unsafe_dispatch_path")
        record = json.loads(path.read_text(encoding="utf-8"))
        yield path, record


def _is_explicit(record):
    return (record.get("submission_authority") == "explicit-node-execute-v1"
            and (record.get("source"), record.get("trigger")) in EXPLICIT
            and record.get("actor_uid") == os.getuid())


def _set_state(marker, record, state, reason=None):
    assert reason is None or reason in REASONS
    updated = {**record, "state": state}
    updated.pop("submission_reason", None)
    if reason is not None:
        updated["submission_reason"] = reason
    if updated != record:
        _write(marker, updated)
    return updated


def _outcome(record):
    state = record["state"]
    if state == "cancelled_unsettled":
        state = "released"
    return {"issue": record["issue"], "at": record["at"], "state": state,
            **({"admission_owner": "node"} if record.get("coordination_mode") == "node-local" else {}),
            **({"reason": record["submission_reason"]}
               if record.get("submission_reason") in REASONS else {})}


def _bound_mailbox(root, record):
    from .coordination import configured, require

    require(_is_explicit(record))
    box = configured(root)
    require(box is not None and box.config["epoch"] == record.get("coordination_epoch")
            and box.node == record.get("coordination_node"))
    return box


def _local_mode(box):
    from .coordination import independent_dispatch
    return independent_dispatch(box) and box.config.get("explicit_mcp_local_admission", True)


def _local_mailbox(root, record):
    """Authorize via this node's policy, never by requesting a grant."""
    from .coordination import require

    require(record.get("coordination_mode") == "node-local"
            and "coordination_claim" not in record)
    box = _bound_mailbox(root, record)
    require(_local_mode(box))
    # Read local ownership only. A pre-existing central identity must not
    # silently enter the new route, regardless of its reservation state.
    state, _ = box.submission(record["issue"], record["at"], create=False, exact_ref=True)
    return box if state == "absent" else None


def _case_variant_owned(root, ref, at):
    """Fence case-only aliases before either version can reach the launcher."""
    identity = (ref.casefold(), at)
    def aliases(record):
        return (record["issue"] != ref and
                (record["issue"].casefold(), record["at"]) == identity)
    if any(aliases(record) for _, record in _request_files(root / "requests")):
        return True
    ledger = root / "accepted.jsonl"
    if ledger.is_symlink():
        raise ValueError("unsafe dispatch journal")
    if not ledger.exists():
        return False
    with ledger.open(encoding="utf-8") as stream:
        return any(aliases(json.loads(line)) for line in stream)


def submit(ref: str, at: str, *, allowed_repositories: tuple[str, ...] | None = None,
           state_dir: Path | None = None, runner=subprocess.run,
           source: str = "direct-cli", trigger: str = "cli-submit",
           pickup_preflight=None, trace_id=None, schedule_trace_id=None,
           execution_mode="automatic") -> dict:
    from .noninteractive import require_execution_mode
    require_execution_mode(execution_mode)
    import re
    for correlation in (trace_id, schedule_trace_id):
        if correlation is not None and (type(correlation) is not str or not re.fullmatch(r"[0-9a-f]{32}", correlation)):
            raise ValueError("invalid_trace_id")
    if not isinstance(ref, str) or not ISSUE.fullmatch(ref):
        raise ValueError("invalid_issue_ref")
    if not isinstance(at, str):
        raise ValueError("invalid_timestamp")
    at = timestamp(at)
    root = Path(state_dir or DEFAULT_STATE)
    _private_directory(root)
    requests = root / "requests"
    _private_directory(requests)
    digest = hashlib.sha256((ref + "\n" + at).encode()).hexdigest()
    marker = requests / (digest + ".json")
    lock = requests / "submission.lock"
    if lock.is_symlink() or marker.is_symlink():
        raise ValueError("unsafe_dispatch_path")
    from .restore_issue import predates_cut, recovered
    if predates_cut(root, at):
        return {"issue": ref, "at": at, "state": "discarded", "reason": "before_cutoff"}
    if recovered(root, ref, at):
        return {"issue": ref, "at": at, "state": "launch_unconfirmed", "reason": "effect_unknown"}
    # A replay must not contact systemd. Read/validate its marker only after
    # acquiring the submission gate to avoid observing an unflushed JSON file.
    from .coordination import configured, reserve_submission
    local = False
    if not marker.exists() and (source, trigger) in EXPLICIT:
        try:
            local = _local_mode(configured(root))
        except _COORDINATION_FAILURE:
            return {"issue": ref, "at": at, "state": "coordination_unavailable"}
    pickup = (source, trigger) == ("automatic-pickup", "node-label")
    if pickup and pickup_preflight is None:
        raise ValueError("pickup_preflight_required")
    if not marker.exists() and not local and not pickup:
        from .stale_recovery import reconcile_pending, reconcile_orphan_grants
        reconcile_pending(state_dir=root, runner=runner)
        reconcile_orphan_grants(state_dir=root, exclude=(ref, at))
        from .repository_leases import present, manage
        if present(root, ref):
            try:
                manage("reconcile", ref.split("#", 1)[0], root=root)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                pass  # admission below still fences unresolved lease
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if recovered(root, ref, at):
            return {"issue": ref, "at": at, "state": "launch_unconfirmed", "reason": "effect_unknown"}
        if marker.is_symlink():
            raise ValueError("unsafe_dispatch_path")
        if marker.exists():
            existing = json.loads(marker.read_text(encoding="utf-8"))
            if (type(existing) is not dict
                    or existing.get("issue") != ref or existing.get("at") != at):
                raise ValueError("invalid request journal")
            # Legacy managed journals already used the automatic-only contract.
            require_execution_mode(existing.get("execution_mode", "automatic"))
            if _is_explicit(existing) and (source, trigger) in EXPLICIT:
                observed = observe(ref, at, state_dir=root)
                if existing["state"] in DEFERRED or observed["state"] in ("released", "preacceptance_failed"):
                    return {k: v for k, v in observed.items() if k in ("issue", "at", "state", "reason", "admission_owner")}
            return {"issue": ref, "at": at, "state": "already_requested"}
        if observe(ref, at, state_dir=root)["state"] != "unknown":
            return {"issue": ref, "at": at, "state": "already_requested"}
        # Re-read under the same lock as the durable marker, so a config
        # change cannot turn a stale policy observation into new authority.
        box = None
        if (source, trigger) in EXPLICIT:
            try:
                box = configured(root)
                local = _local_mode(box)
                from .restore_issue import CUTOFF
                if box is not None and not local and (root/CUTOFF).exists():
                    return {"issue":ref,"at":at,"state":"coordination_unavailable"}
            except _COORDINATION_FAILURE:
                return {"issue": ref, "at": at, "state": "coordination_unavailable"}
        from . import scoped_continuation as scoped
        scope=scoped.candidate(root,ref,at)
        if scope is not None:
            if (source,trigger) not in EXPLICIT or box is None or box.config.get("quota_probe_coordination") is True:
                raise ValueError("scoped_submission_requires_coordinated_explicit_request")
            if not local:
                raise ValueError("scoped_submission_requires_local_authority")
        if local and _case_variant_owned(root, ref, at):
            return {"issue": ref, "at": at, "state": "already_requested"}
        blocked = _local_admission(root, ref, at, source)
        if blocked and not local:
            return {"issue": ref, "at": at, "state": "busy", **blocked}
        # The self-select task has an independently authorized, durable claim;
        # it may resolve PRs without weakening ordinary issue admission.
        if source == "self-select" and trigger == "four-hour-budget":
            from .self_select_store import authorized
            from .self_select_target import resolve as resolve_target
            if pickup_preflight is None or not authorized(ref, at):
                return {"issue": ref, "at": at, "state": "self_select_claim_unavailable"}
            fresh = resolve_target(ref)
        else:
            # Apply the existing GitHub trust gate before creating any work.
            fresh = resolve(ref)
        if pickup_preflight is not None:
            reason = pickup_preflight(fresh, root)
            if reason is not None:
                return {"issue": ref, "at": at, "state": reason}
        executable = _launch_prerequisites()
        request_record = {"issue": ref, "at": at, "state": "requested",
                          "source": source, "trigger": trigger, "submitted_at": timestamp(),
                          "execution_mode": execution_mode}
        if scope is not None:
            if (not scoped.continuation.eligible_issue(fresh)
                    or scoped.continuation.policy_digest(fresh)!=scope["policy"]
                    or box.config["epoch"]!=scope["epoch"]):
                raise ValueError("scoped_submission_identity_changed")
            # Reject overlapping registered work before claiming capacity.
            # Resume independently revalidates identity and cooperative locks.
            from .workspace_parking import no_background_writers
            with no_background_writers(Path(scope["workspace"])):
                pass
            request_record["scoped_continuation_digest"]=scoped.digest(scope)
        if trace_id:
            request_record["submission_trace_id"] = trace_id
        if schedule_trace_id:
            request_record["schedule_trace_id"] = schedule_trace_id
        if (source, trigger) in EXPLICIT:
            try:
                if box is not None:
                    # Never promote old mailbox-only rows, even if reserved.
                    prior, _ = box.submission(ref, at, create=False, exact_ref=True)
                    if prior != "absent":
                        return {"issue": ref, "at": at, "state": "busy",
                                "reason": "coordination_identity_owned"}
            except _COORDINATION_FAILURE:
                return {"issue": ref, "at": at, "state": "coordination_unavailable"}
            if box is not None:
                if sum(item.get("state") in DEFERRED for _, item in _request_files(requests)) >= MAX_PENDING:
                    return {"issue": ref, "at": at, "state": "busy", "reason": "explicit_queue_full"}
                request_record.update(state="awaiting_grant", actor_uid=os.getuid(),
                                      submission_authority="explicit-node-execute-v1",
                                      coordination_epoch=box.config["epoch"], coordination_node=box.node,
                                      workspace=os.environ.get("GWAY_AGENT_WORKSPACE_ROOT"))
                if local:
                    request_record.update(coordination_mode="node-local", state="awaiting_dispatch")
                    if blocked:
                        request_record["submission_reason"] = blocked["reason"]
                    _write(marker, request_record)
                    return _outcome(request_record)
                # Durable authorization precedes any coordinator-visible intent.
                _write(marker, request_record)
                return _outcome(_refresh_explicit(root, marker, request_record)[0])
        if (source, trigger) not in EXPLICIT:
            from .coordination import local_invocation
            destination = configured(root)
            if local_invocation(destination, ref, at):
                if _case_variant_owned(root, ref, at):
                    return {"issue": ref, "at": at, "state": "already_requested"}
                request_record.update(coordination_mode="local-worker", actor_uid=os.getuid(),
                                      coordination_node=destination.node,
                                      coordination_epoch=destination.config["epoch"],
                                      workspace=os.environ.get("GWAY_AGENT_WORKSPACE_ROOT", ""),
                                      launch_attempted_at=timestamp())
                _write(marker, request_record)
                return _launch(ref, at, digest, executable, marker, request_record, runner)
        if pickup:
            # A new automatic assignment cannot acquire a legacy global
            # reservation or adopt a prior invocation on another route.
            return {"issue": ref, "at": at, "state": "busy",
                    "reason": "pickup_local_destination_unavailable"}
        try:
            claim = reserve_submission(ref, at, root=root)
        except Busy:
            return {"issue": ref, "at": at, "state": "busy",
                    "reason": "shared_repository_or_identity_reserved"}
        if claim is not None:
            request_record["coordination_claim"] = claim
        # Keep the existing legacy worker dispatch path unchanged.
        _write(marker, request_record)
        return _launch(ref, at, digest, executable, marker, request_record, runner)
    finally:
        os.close(descriptor)


def _launch(ref, at, digest, executable, marker, request_record, runner):
    from .noninteractive import require_execution_mode
    require_execution_mode(request_record.get("execution_mode", "automatic"))
    # Systemd owns the lifetime, not the HTTP request or shell session.
    # A request marker is never removed on failure: outcome becomes unknown.
    from .unit_effect import issue_attempt
    properties, previous = issue_attempt(marker.parent, digest)
    if previous is not None:
        _set_state(marker, request_record, previous)
        return {"issue": ref, "at": at, "state": previous}
    command = [
        "systemd-run", "--user", "--quiet", "--collect",
        "--unit=gway-agent-" + digest[:32],
        *properties,
        "--property=RuntimeMaxSec=3600",
        "--property=KillMode=control-group",
        "--property=Restart=no",
        "--setenv=GWAY_AGENT_WORKSPACE_ROOT=" + os.environ.get("GWAY_AGENT_WORKSPACE_ROOT", ""),
        "--setenv=GWAY_AGENT_SEED_CODEX_HOME=" + os.environ.get("GWAY_AGENT_SEED_CODEX_HOME", ""),
        # The user-systemd manager does not inherit the invoking MCP
        # provider's PATH; without this, a user-local codex executable
        # resolves in the shell but fails with codex_unavailable in the
        # detached worker. Pass PATH only, never the provider environment
        # or authorization tokens. Issue payloads cannot select this PATH.
        "--setenv=PATH=" + os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "--",
    ]
    # Invoke the same installed CLI used for read-only operations.
    command.extend([executable, "issue", ref, "--at", at, "--json"])
    # subprocess.run normally inherits its caller environment. Preserve
    # that behavior but select the validated *same-user* systemd bus,
    # never an arbitrary supplied DBus address or XDG path.
    launch_env = dict(os.environ)
    launch_env.pop("DBUS_SESSION_BUS_ADDRESS", None)
    user_runtime = _same_user_runtime_dir()
    if user_runtime is None:
        launch_env.pop("XDG_RUNTIME_DIR", None)
    else:
        launch_env["XDG_RUNTIME_DIR"] = user_runtime
    try:
        result = runner(command, capture_output=True, text=True,
                        check=False, timeout=5, env=launch_env)
        if result.returncode == 0:
            if request_record["state"] == "launch_unconfirmed":
                _set_state(marker, request_record, "requested")
            return {"issue": ref, "at": at, "state": "requested"}
    except (OSError, subprocess.TimeoutExpired):
        pass
    # Persist the uncertain outcome; never retry the reserved identity.
    _set_state(marker, request_record, "launch_unconfirmed")
    return {"issue": ref, "at": at, "state": "launch_unconfirmed"}


def _refresh_explicit(root, marker, record):
    """No worker work: reconcile only the exact authorized queued request."""
    ref, at = record["issue"], record["at"]
    cancelled = record["state"] == "cancelled_unsettled"
    from .coordination import CoordinationError

    if record.get("coordination_mode") == "node-local":
        if cancelled:
            return _set_state(marker, record, "released", record.get("submission_reason")), None
        try:
            if _local_mailbox(root, record) is None or _case_variant_owned(root, ref, at):
                return _set_state(marker, record, "preacceptance_failed", "coordination_identity_owned"), None
        except _COORDINATION_FAILURE:
            return _set_state(marker, record, "coordination_unavailable", "coordination_unavailable"), None
        return _set_state(marker, record, "awaiting_dispatch"), None
    try:
        box = _bound_mailbox(root, record)
        state, claim = box.submission(ref, at, create=not cancelled, exact_ref=True)
        if cancelled:
            if state == "reserved":
                box.terminal(ref, at, claim)
            elif state in ("pending", "contended"):
                return record, None
            elif state not in ("absent", "terminal", "released", "replayed", "identity_owned"):
                raise CoordinationError("coordination_unavailable")
            return _set_state(marker, record, "released", record.get("submission_reason")), None
    except _COORDINATION_FAILURE:
        if cancelled:
            return record, None
        return _set_state(marker, record, "coordination_unavailable", "coordination_unavailable"), None
    if state == "reserved":
        reason = record.get("submission_reason") if record["state"] == "awaiting_dispatch" else None
        return _set_state(marker, record, "awaiting_dispatch", reason), claim
    if state in ("pending", "contended"):
        return _set_state(marker, record, "awaiting_grant",
                          "coordination_contention" if state == "contended" else None), None
    if state not in ("terminal", "released", "replayed", "identity_owned"):
        raise CoordinationError("coordination_unavailable")
    return _set_state(marker, record, "preacceptance_failed", "coordination_identity_owned"), None


def tick_explicit(*, state_dir=None, runner=subprocess.run, budget_reader=None, maintenance=None, now=None):
    """Bounded native tick: at most one worker start, never GitHub discovery."""
    from .github_issues import IssueRejected
    from .pickup_budget import read_live_budgets
    from .pickup_policy import budget_decision
    from .pickup_runtime import _maintenance

    root = Path(state_dir or DEFAULT_STATE)
    requests = root / "requests"
    if not requests.exists():
        return {}
    _private_directory(root)
    _private_directory(requests)
    descriptor = os.open(requests / "submission.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"state": "submission_gate_busy"}
        from .restore_issue import recovered
        entries = [(path, record) for path, record in _request_files(requests)
                   if record.get("state") in DEFERRED and _is_explicit(record)
                   and not recovered(root, record["issue"], record["at"])]
        if len(entries) > MAX_PENDING:
            raise ValueError("explicit_queue_limit")
        if not entries:
            return {}
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("timezone_required")
        deadline = monotonic() + 7
        outcomes = []
        ordered = sorted(entries, key=lambda item: (item[0].stat().st_mtime_ns, item[0].name))
        for marker, record in ordered:
            if monotonic() >= deadline:
                break
            ref, at = record["issue"], record["at"]
            if (marker.name != hashlib.sha256((ref + "\n" + at).encode()).hexdigest() + ".json"
                    or not ISSUE.fullmatch(ref) or timestamp(at) != at):
                raise ValueError("invalid request journal")
            from .noninteractive import require_execution_mode
            require_execution_mode(record.get("execution_mode", "automatic"))
            observed = observe(ref, at, state_dir=root)
            if observed["state"] not in (*DEFERRED, "released"):
                continue
            submitted = datetime.fromisoformat(record["submitted_at"].replace("Z", "+00:00"))
            if record["state"] != "cancelled_unsettled" and current - submitted >= MAX_WAIT:
                record = _set_state(marker, record, "cancelled_unsettled", "explicit_wait_expired")
            if record.get("scoped_continuation_digest") is not None and record["state"]!="cancelled_unsettled":
                from . import scoped_continuation as scoped
                try:
                    if scoped.candidate(root,ref,at) is None:
                        raise ValueError("scoped_submission_revoked")
                except (OSError,ValueError,TypeError,KeyError,RuntimeError):
                    record=_set_state(marker,record,"cancelled_unsettled","explicit_cancelled")
            record, claim = _refresh_explicit(root, marker, record)
            outcomes.append(_outcome(record))
            local_ready = (record.get("coordination_mode") == "node-local"
                           and record["state"] == "awaiting_dispatch")
            if claim is None and not local_ready:
                if record["state"] == "coordination_unavailable":
                    # Local config/SQLite is shared by all entries. Avoid
                    # repeating a bounded lock timeout for every queued item.
                    os.utime(marker, None, follow_symlinks=False)
                    break
                continue
            blocked = _local_admission(root, ref, at, record["source"])
            reason = blocked["reason"] if blocked else None
            if reason is None:
                try:
                    if (maintenance or _maintenance)():
                        reason = "maintenance"
                    elif record.get("workspace") != os.environ.get("GWAY_AGENT_WORKSPACE_ROOT"):
                        reason = "workspace_changed"
                    else:
                        fresh = resolve(ref)
                        if any(label.casefold() == "on-hold" for label in fresh["labels"]):
                            reason = "on_hold"
                        else:
                            quota = budget_decision((budget_reader or read_live_budgets)(),
                                                    now=now or datetime.now(timezone.utc))
                            if quota != "eligible":
                                reason = quota
                            else:
                                executable = _launch_prerequisites()
                except IssueRejected as exc:
                    if exc.code in ("issue_not_open", "creator_not_allowed", "not_an_issue"):
                        record = _set_state(marker, record, "cancelled_unsettled", "issue_no_longer_trusted")
                        outcomes[-1] = _outcome(_refresh_explicit(root, marker, record)[0])
                        break
                    reason = "submission_preflight_unavailable"
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError):
                    reason = "submission_preflight_unavailable"
            if reason is not None:
                outcomes[-1] = _outcome(_set_state(marker, record, "awaiting_dispatch", reason))
                # Rotate even when the reason is unchanged; don't starve later grants.
                os.utime(marker, None, follow_symlinks=False)
                if not blocked:
                    break
                continue
            if (now or datetime.now(timezone.utc)) - submitted >= MAX_WAIT:
                record = _set_state(marker, record, "cancelled_unsettled", "explicit_wait_expired")
                outcomes[-1] = _outcome(_refresh_explicit(root, marker, record)[0])
                break
            # Write the no-retry fence BEFORE talking to systemd. A process
            # death on either side of the syscall is not safe to auto-replay.
            fenced = _set_state(marker, {**record, **({"coordination_claim": claim} if claim else {}),
                                "launch_attempted_at": timestamp()}, "launch_unconfirmed")
            result = _launch(ref, at, marker.stem, executable, marker, fenced, runner)
            outcomes[-1] = {**result, **({"admission_owner": "node"} if local_ready else {})}
            break
        return {"processed": outcomes}
    finally:
        os.close(descriptor)


def release(ref: str, at: str, *, state_dir: Path | None = None,
            runner=subprocess.run, pending_only: bool = False, automatic_absent: bool = False,
            park_workspace: bool = False) -> dict:
    """Administratively retire a request after stopping its systemd unit.

    No automatic retry. A new submission requires a different timestamp.
    An explicit operator release retires a stopped Codex worker without
    claiming that independently managed services or effects have stopped.
    Require a free execution lock and verified systemd stop.
    """
    if not isinstance(ref, str) or not ISSUE.fullmatch(ref):
        raise ValueError("invalid_issue_ref")
    if not isinstance(at, str):
        raise ValueError("invalid_timestamp")
    at = timestamp(at)
    root = Path(state_dir or DEFAULT_STATE)
    _private_directory(root)
    requests = root / "requests"
    _private_directory(requests)
    digest = hashlib.sha256((ref + "\n" + at).encode()).hexdigest()
    marker = requests / (digest + ".json")
    if marker.is_symlink() or not marker.exists():
        raise ValueError("request_not_found")
    lock = requests / "submission.lock"
    if lock.is_symlink():
        raise ValueError("unsafe_dispatch_path")
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        from .restore_issue import recovered
        if automatic_absent and recovered(root, ref, at):
            raise ValueError("restored_invocation_unknown")
        record = json.loads(marker.read_text(encoding="utf-8"))
        if record.get("issue") != ref or record.get("at") != at:
            raise ValueError("invalid request journal")
        observed = observe(ref, at, state_dir=root)["state"]
        if observed in ("quota_resume_queued","quota_resume_uncertain","external_waiting"):
            raise ValueError("quota_resume_requires_exact_recovery")
        if park_workspace and observed not in ("accepted", "quota_suspended"):
            raise ValueError("workspace_park_requires_accepted_dispatch")
        if observed in DEFERRED and _is_explicit(record):
            record = _set_state(marker, record, "cancelled_unsettled", "explicit_cancelled")
            final, _ = _refresh_explicit(root, marker, record)
            if final.get("coordination_mode") == "node-local":
                return _outcome(final)
            return {**_outcome(final), "coordination_release_recorded": final["state"] == "released"}
        if observed in _TERMINAL:
            return {"issue": ref, "at": at, "state": "already_terminal"}
        if pending_only and observed not in ("requested", "launch_unconfirmed", "provisioning"):
            raise ValueError("reservation_already_accepted")
        from .capacity import locked, task_lock
        if locked(root / "execution.lock") or locked(task_lock(root, ref)):
            raise ValueError("execution_active")
        # Hold the repository lock while reconciling the same identity.
        execution_lock = task_lock(root, ref)
        execution_fd = os.open(execution_lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(execution_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError("execution_active") from exc
            # Codex may have persisted its terminal result while we waited
            # for execution.lock. Do not stop or relabel a completed process.
            observed = observe(ref, at, state_dir=root)["state"]
            if observed in ("quota_resume_queued","quota_resume_uncertain","external_waiting"):
                raise ValueError("quota_resume_requires_exact_recovery")
            if observed in _TERMINAL:
                return {"issue": ref, "at": at, "state": "already_terminal"}
            if pending_only and observed not in ("requested", "launch_unconfirmed", "provisioning"):
                raise ValueError("reservation_already_accepted")
            # Validate the acceptance journal while holding both locks.
            # Release is an explicit operator reconciliation of Codex, not
            # an assertion that external administrative jobs have ended.
            was_accepted = False
            ledger = root / "accepted.jsonl"
            if ledger.is_symlink():
                raise ValueError("unsafe dispatch journal")
            if ledger.exists():
                for line in ledger.read_text(encoding="utf-8").splitlines():
                    accepted = json.loads(line)
                    if (type(accepted) is not dict
                            or not isinstance(accepted.get("issue"), str)
                            or not isinstance(accepted.get("at"), str)):
                        raise ValueError("invalid acceptance journal")
                    if accepted["issue"] == ref and accepted["at"] == at:
                        was_accepted = True
            # Reject an accepted worker even if observation was briefly stale;
            # a pending-only cancellation must never relabel Codex execution.
            if pending_only and was_accepted:
                raise ValueError("reservation_already_accepted")
            if automatic_absent:
                # Only automatic callers use this branch. Recheck absence under
                # both locks, never send stop or signals to a possibly racing unit.
                from .stale_recovery import _absent_unit
                if observed not in ("requested", "launch_unconfirmed", "provisioning", "accepted"):
                    raise ValueError("automatic_release_state_changed")
                if not _absent_unit(ref, at, runner=runner):
                    raise ValueError("unit_absence_unconfirmed")
            else:
                # The same UID's existing systemd bus must be available before
                # operator reconciliation changes any journal state.
                user_env = systemd_user_environment()
                unit = "gway-agent-" + digest[:32] + ".service"
                # Stop first: a successful is-active check alone would race a pending start.
                stopped = runner(["systemctl", "--user", "stop", unit],
                                 capture_output=True, text=True, check=False, timeout=10, env=user_env)
                missing_verified = False
                if stopped.returncode != 0:
                    # --collect may have garbage-collected the transient unit.
                    # A failed stop is safe only when systemd explicitly says the
                    # computed unit is absent; ambiguous failures remain blocked.
                    metadata = runner(
                        ["systemctl", "--user", "show", unit,
                         "--property=LoadState", "--property=ActiveState"],
                        capture_output=True, text=True, check=False, timeout=10, env=user_env)
                    properties = dict(
                        line.split("=", 1) for line in metadata.stdout.splitlines()
                        if "=" in line)
                    if (metadata.returncode != 0 or
                            properties.get("LoadState") != "not-found" or
                            properties.get("ActiveState") != "inactive"):
                        raise ValueError("unit_stop_unconfirmed")
                    missing_verified = True
                checked = runner(["systemctl", "--user", "is-active", unit],
                                 capture_output=True, text=True, check=False, timeout=10, env=user_env)
                state = checked.stdout.strip()
                if checked.returncode == 0:
                    raise ValueError("unit_inactive_unconfirmed")
                if state == "unknown":
                    # A collected transient unit can be absent after a verified
                    # failed stop. Otherwise require independent systemd evidence;
                    # a bare unknown must never imply inactivity.
                    if not missing_verified:
                        metadata = runner(
                            ["systemctl", "--user", "show", unit,
                             "--property=LoadState", "--property=ActiveState"],
                            capture_output=True, text=True, check=False, timeout=10, env=user_env)
                        properties = dict(
                            line.split("=", 1) for line in metadata.stdout.splitlines()
                            if "=" in line)
                        if (metadata.returncode != 0 or properties.get("LoadState") != "not-found"
                                or properties.get("ActiveState") != "inactive"):
                            raise ValueError("unit_inactive_unconfirmed")
                elif state not in ("inactive", "failed"):
                    raise ValueError("unit_inactive_unconfirmed")
            parked = None
            if was_accepted and (automatic_absent or park_workspace):
                from .workspace_parking import binding, park
                if park_workspace or binding(ref, at, root) is not None:
                    parked = park(ref, at, root=root)
            # The accepted Codex result is uncertain. fsync an interruption
            # report before writing the release marker. A failure here keeps
            # the old accepted slot blocked. This does not attest host work.
            if was_accepted:
                from .reporting import enqueue
                enqueue(ref, at, state_dir=root, status="interrupted")
            # A never-accepted request is only a request cancellation.
            # The frozen timestamp must not be resubmitted in either case.
            released = root / "released"
            _private_directory(released)
            path = released / (digest + ".json")
            if path.is_symlink():
                raise ValueError("unsafe release path")
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"issue": ref, "at": at, "state": "released"}, handle)
                handle.flush()
                os.fsync(handle.fileno())
            directory = os.open(released, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            try:
                from .activity_feed import publish
                publish(ref, at, "released")
            except Exception:
                pass
            # Cleanup follows durable release; never changes execution identity.
            from .progress import discard_progress
            discard_progress(ref, at, state_dir=root)
            from .coordination import release_if_configured
            claim = record.get("coordination_claim")
            settled = release_if_configured(ref, at, claim, root=root)
            result = {"issue": ref, "at": at, "state": "released"}
            if claim is not None:
                result["coordination_release_recorded"] = settled
            if parked is not None:
                result["workspace"] = parked
            return result
        finally:
            os.close(execution_fd)
    finally:
        os.close(descriptor)
