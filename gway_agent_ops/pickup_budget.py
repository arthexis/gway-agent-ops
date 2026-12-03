"""Fresh Codex quota reads over the installed app-server's local stdio RPC.

No inference, login, thread creation, token extraction or raw RPC logging.
Use the same protected runtime context as AgentOps execution. Failure is
unavailable quota, never an estimate of replenishment.
"""
from datetime import datetime, timezone
import subprocess
import time

from .contracts import budget_window, unavailable_budget
from .runtime import resolve_codex_binary, runtime_context
from .app_server_transport import Wire, _rpc, initialize, verify_version, diagnostic_reason
from .quota_authority import assess, account_matches

MAX_BYTES = 1024 * 1024
TIMEOUT_SECONDS = 15


def _unavailable():
    return {name: unavailable_budget() for name in ("five_hour", "weekly")}


def parse_limits(result, *, observed):
    """Normalize only the two established quota windows; discard all else."""
    values = _unavailable()
    if not isinstance(result, dict) or not isinstance(result.get("rateLimits"), dict):
        return values
    limits = result["rateLimits"]
    for key, name, minutes in (("primary", "five_hour", 300),
                               ("secondary", "weekly", 10080)):
        try:
            raw = limits[key]
            used = raw["usedPercent"]
            reset = raw["resetsAt"]
            if (type(used) not in (int, float) or not 0 <= used <= 100
                    or raw["windowDurationMins"] != minutes
                    or type(reset) not in (int, float)):
                continue
            values[name] = budget_window(
                remaining_percent=100 - used,
                resets_at=datetime.fromtimestamp(reset, timezone.utc).isoformat(),
                source="codex_app_server_rate_limits",
                observed_at=observed.astimezone(timezone.utc).isoformat())
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError):
            continue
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
    """Return normalized budgets and a fixed, non-sensitive diagnostic stage.

    Never include exception text, provider payloads, paths or credentials.
    A failed or unreaped child cannot yield an eligible budget.
    """
    process = None
    result = _unavailable()
    stage = "runtime_context"
    reason = None
    authority = None
    observed_budgets = _unavailable()
    try:
        context = runtime_context() if context is None else context
        stage = "resolve_executable"
        executable = resolve_codex_binary(environment=context["environment"])
        stage = "protocol_version"
        verify_version(executable, context["environment"])
        stage = "spawn"
        process = subprocess.Popen(
            [executable, "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=context["environment"], start_new_session=True)
        stage = "transport"
        wire = Wire(process, time.monotonic() + TIMEOUT_SECONDS, max_total=MAX_BYTES)
        stage = "initialize"
        initialize(wire, version="0.1")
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
            stage = "ok" if all(window["available"] for window in result.values()) else "incomplete_windows"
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
    return {"budgets": result, "stage": stage, "reason": reason,
            "observed_budgets": observed_budgets, "authority": authority}


def read_live_budgets():
    """Preserve the scheduler's established two-window return contract."""
    return read_live_budgets_diagnostic()["budgets"]
