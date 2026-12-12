"""Shared managed-task policy; does not grant permissions."""
from pathlib import Path
import tomllib

INSTRUCTION = (
    "AgentOps execution is fully non-interactive. Complete the authorized task "
    "autonomously; never ask for approval, confirmation, clarification or operator "
    "input, and never wait for a human. If a requirement is unavailable or outside "
    "the authorized scope, do not bypass it. Complete independent permitted work "
    "and report the blocker in structured findings. Do not invent answers. "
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
    return {**original, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
