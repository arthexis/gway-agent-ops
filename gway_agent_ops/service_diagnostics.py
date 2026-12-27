"""Lossy systemd timer diagnostics. Never serialize the CLI payload."""
import os
import socket


def _send(payload):
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as journal:
        journal.setblocking(False)
        journal.sendto(payload, "/run/systemd/journal/socket")


def service_result(command, failed, data):
    """Return whether the service consumed the result, even without journald."""
    if (command not in ("schedule-tick", "reconcile-tick", "report")
            or os.environ.get("GWAY_AGENT_SERVICE_DIAGNOSTICS") != "1"):
        return False
    # Trusted field names only. The journal supplies uid, unit and invocation ID.
    warning = any(key.endswith("_error") or
                  (isinstance(value, dict) and value.get("unresolved"))
                  for key, value in data.items())
    warning |= any(row.get("state") in ("blocked", "launch_unconfirmed")
                   for row in data.get("results", []) if isinstance(row, dict))
    pickup = data.get("pickup") or {}
    warning |= pickup.get("state") in ("uncertain", "workspace_unavailable",
                                       "canary_not_accepted", "coordination_not_accepted")
    counts = (data.get("sent"), data.get("processed"), pickup.get("processed"))
    count = sum(n for n in counts if type(n) is int and 0 < n <= 10000)
    if not (failed or warning or count):
        return True
    component = next((name for name in (
        "pickup", "quota_probe", "quota_resume", "explicit_submissions",
        "background", "continuation", "daily_health", "self_select",
        "workspace_session_recovery", "external_receipts",
    ) if name + "_error" in data), command)
    priority = 3 if failed else 4 if warning else 6
    event = "failed" if failed else "attention" if warning else "processed"
    payload = (f"PRIORITY={priority}\nSYSLOG_IDENTIFIER=gway-agent-ops\n"
               f"MESSAGE=AgentOps {command} {event}\nAGENTOPS_COMMAND={command}\n"
               f"AGENTOPS_COMPONENT={component}\nAGENTOPS_EVENT={event}\nAGENTOPS_COUNT={count}\n")
    try:
        _send(payload.encode("ascii"))
    except OSError:
        pass  # The unit result and application receipts are independent.
    return True
