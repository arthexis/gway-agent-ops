"""Shared managed-task policy; does not grant permissions."""
from pathlib import Path
import tomllib

EXECUTION_MODE = "automatic"
EXECUTION_MODE_SCHEMA = {"type": "string", "enum": [EXECUTION_MODE]}


def require_execution_mode(value):
    """Managed execution mode is an explicit selection, never an authority grant."""
    if type(value) is not str or value != EXECUTION_MODE:
        raise ValueError("invalid_execution_mode")
    return value


INSTRUCTION = (
    "AgentOps execution is fully non-interactive. Complete the authorized task "
    "autonomously; never ask for approval, confirmation, clarification or operator "
    "input, and never wait for a human. If a requirement is unavailable or outside "
    "the authorized scope, do not bypass it. Complete independent permitted work "
    "and report the blocker in the required structured result. Do not invent answers. "
    "Deterministic background receipt waits remain permitted.\n"
)


def validate(context):
    """Reject an interactive or ambiguous adopted approval policy; never override it."""
    try:
        config = tomllib.loads((Path(context["codex_home"]) / "config.toml").read_text())
        if config.get("approval_policy") != "never" or config.get("profile") is not None:
            raise ValueError("managed_noninteractive_policy_required")
    except (OSError, UnicodeError, KeyError, TypeError, tomllib.TOMLDecodeError):
        raise ValueError("managed_noninteractive_policy_unavailable") from None


def environment(original):
    return {**original, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", "SSH_ASKPASS_REQUIRE": "never"}


def validate_effective(executable, cwd, original):
    """Read resolved configuration through Codex itself, without starting a turn.

    The probe uses the same executable, cwd and adopted environment as exec.
    Do not log config/layers or auth information. No config overrides.
    """
    import subprocess
    import time
    from .app_server_transport import Wire, initialize, _rpc, Unconfirmed
    from .managed_app_server import _stop
    try:
        process = subprocess.Popen(
            [executable, "app-server", "--listen", "stdio://"],
            cwd=cwd, env=environment(original), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            wire = Wire(process, time.monotonic() + 10)
            initialize(wire, experimental=True)
            config = _rpc(wire, 2, "config/read",
                          {"cwd": str(cwd), "includeLayers": False})
            requirements = _rpc(wire, 3, "configRequirements/read")
            require_effective(config, requirements)
        finally:
            try:
                _stop(process)
            finally:
                process.stdout.close()
    except (OSError, Unconfirmed, subprocess.SubprocessError, TypeError, KeyError) as exc:
        raise ValueError("managed_effective_policy_unavailable") from None


def require_effective(config, requirements):
    if (type(config) is not dict or type(config.get("config")) is not dict
            or config["config"].get("approval_policy") != "never"):
        raise ValueError("managed_noninteractive_policy_required")
    if type(requirements) is not dict or "requirements" not in requirements:
        raise ValueError("managed_effective_policy_unavailable")
    limits = requirements["requirements"]
    if limits is not None and type(limits) is not dict:
        raise ValueError("managed_effective_policy_unavailable")
    allowed = (limits or {}).get("allowedApprovalPolicies")
    if allowed is not None and (type(allowed) is not list or "never" not in allowed):
        raise ValueError("managed_noninteractive_policy_required")
