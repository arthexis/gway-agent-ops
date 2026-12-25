"""Fresh Codex quota reads over the installed app-server's local stdio RPC.

No inference, login, thread creation, token extraction or raw RPC logging.
Use the same protected runtime context as AgentOps execution. Failure is
unavailable quota, never an estimate of replenishment.
"""
from datetime import datetime, timezone
import re
import subprocess
import time

from .contracts import budget_window, unavailable_budget
from .runtime import resolve_codex_binary, runtime_context
from .app_server_transport import Wire, _rpc, initialize, diagnostic_reason
from .quota_authority import assess, account_matches, SUPPORTED_PLANS, WEEKLY_ONLY_PLANS

MAX_BYTES = 1024 * 1024
TIMEOUT_SECONDS = 15


def _unavailable():
    return {name: unavailable_budget() for name in ("five_hour", "weekly")}


def parse_limits(result, *, observed):
    """Decode a full read only. Never fill gaps from notifications or logs."""
    limits = result.get("rateLimits") if isinstance(result, dict) else None
    if not isinstance(limits, dict) or limits.get("planType") not in SUPPORTED_PLANS:
        return _unavailable()
    plan = limits["planType"]
    values = _unavailable()
    seen = set()
    for key in ("primary", "secondary"):
        raw = limits.get(key)
        if raw is None:
            continue
        try:
            minutes = raw["windowDurationMins"]
            if type(minutes) is not int or minutes in seen:
                return _unavailable()
            seen.add(minutes)
            name = {300: "five_hour", 10080: "weekly"}[minutes]
            if plan in WEEKLY_ONLY_PLANS and name == "five_hour":
                return _unavailable()
            used, reset = raw["usedPercent"], raw["resetsAt"]
            if (type(used) not in (int, float) or not 0 <= used <= 100
                    or type(reset) not in (int, float)):
                return _unavailable()
            values[name] = budget_window(
                remaining_percent=100 - used,
                resets_at=datetime.fromtimestamp(reset, timezone.utc).isoformat(),
                source="codex_app_server_rate_limits",
                observed_at=observed.astimezone(timezone.utc).isoformat())
        except (ValueError, TypeError, KeyError, OverflowError, OSError):
            return _unavailable()
    for name, item in values.items():
        item.update(plan=plan, applicable=name == "weekly" or plan == "plus")
    return values


def _stop_child(process):
    """Reap a quota reader within a bound; an unreaped child fails closed."""
    try:
        process.terminate()
        process.wait(timeout=3)
        return True
    except subprocess.TimeoutExpired:
        try:
            process.kill()
            process.wait(timeout=3)
            return True
        except (OSError, subprocess.TimeoutExpired):
            return False
    except OSError:
        return False


def read_live_budgets_diagnostic(*, context=None):
    from .quota_display import reader_slot
    with reader_slot():
        return _live_diagnostic(context=context)


def _live_diagnostic(*, context):
    """Return normalized budgets and a fixed, non-sensitive diagnostic stage.

    Never include exception text, provider payloads, paths or credentials.
    A failed or unreaped child cannot yield an eligible budget.
    """
    process = None
    result = _unavailable()
    version = None
    stage = "runtime_context"
    reason = None
    authority = None
    observed_budgets = _unavailable()
    display_account = None
    try:
        context = runtime_context() if context is None else context
        from .adaptive_budget import context_id
        try:
            display_account = context_id(runtime=lambda: context)
        except (OSError, ValueError, TypeError, KeyError):
            pass
        stage = "resolve_executable"
        executable = resolve_codex_binary(environment=context["environment"])
        stage = "spawn"
        process = subprocess.Popen(
            [executable, "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=context["environment"], start_new_session=True)
        stage = "transport"
        wire = Wire(process, time.monotonic() + TIMEOUT_SECONDS, max_total=MAX_BYTES)
        stage = "initialize"
        hello = initialize(wire, version="0.1")
        agent = hello.get("userAgent") if isinstance(hello, dict) else None
        if isinstance(agent, str):
            match = re.search(r"\bcodex(?:-cli|_cli_rs)?/(\d{1,4}\.\d{1,4}\.\d{1,4})\b", agent)
            version = match.group(1) if match else None
        stage = "rate_limits_rpc"
        reply = _rpc(wire, 2, "account/rateLimits/read")
        stage = "normalize"
        selected, reason, authority = assess(reply, account_match=account_matches(reply, context))
        if selected is not None:
            observed_budgets = parse_limits({"rateLimits": selected}, observed=datetime.now(timezone.utc))
        if reason is not None:
            stage = "quota_authority"
        else:
            result = observed_budgets
            complete = all(result[name]["available"] for name in authority["applicable_windows"])
            stage = "ok" if complete else "incomplete_windows"
    except (OSError, ValueError, TypeError, RuntimeError, KeyError, RecursionError,
            subprocess.SubprocessError) as exc:
        reason = diagnostic_reason(exc)
        result = _unavailable()
    finally:
        if process is not None:
            if not _stop_child(process):
                result = _unavailable()
                stage = "cleanup"
                reason = "unreaped_child"
                observed_budgets = _unavailable()
                authority = None
            for stream in (process.stdin, process.stdout):
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
    from .quota_pacing import pacing
    if stage == "ok" and display_account is not None:
        try:
            if context_id(runtime=lambda: context) == display_account:
                from .quota_display import publish
                publish(display_account, result)
        except (OSError, ValueError, TypeError, KeyError):
            pass
    return {"app_server_version": version, "budgets": result, "stage": stage, "reason": reason,
            "observed_budgets": observed_budgets, "authority": authority,
            "budget_pacing": pacing(result)}


def read_live_budgets():
    """Preserve the scheduler's established two-window return contract."""
    return read_live_budgets_diagnostic()["budgets"]
