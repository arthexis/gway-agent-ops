import pytest
from unittest.mock import patch
from gway_agent_ops import mcp_stdio, noninteractive


@pytest.mark.parametrize("name,target", [
    ("submit", "issue_submit"), ("preview", "issue_preview"),
    ("schedule", "scheduler.create"), ("recurring_create", "recurring_store.define"),
])
def test_invalid_modes_never_reach_operation(name, target):
    args = {"ref": "arthexis/example#1"}
    if name == "submit":
        args["at"] = "2026-12-14T00:00:00Z"
    if name == "schedule":
        args["run_at"] = "2026-12-15T00:00:00Z"
    if name == "recurring_create":
        args["every"] = "1h"
    schema = mcp_stdio.SCHEMAS[name]
    assert "execution_mode" in schema["required"]
    assert schema["properties"]["execution_mode"]["enum"] == ["automatic"]
    module = "gway_agent_ops." + (target if "." in target else "mcp_stdio." + target)
    with patch(module) as operation:
        for value in ({}, *({"execution_mode": x} for x in
                       (None, True, 1, "manual", "interactive", "AUTOMATIC", "unknown", []))):
            with pytest.raises(ValueError, match="invalid_execution_mode"):
                mcp_stdio.call_tool(name, {**args, **value})
        operation.assert_not_called()


def test_mode_does_not_confer_permissions():
    assert noninteractive.require_execution_mode("automatic") == "automatic"
    assert "do not bypass" in noninteractive.INSTRUCTION
