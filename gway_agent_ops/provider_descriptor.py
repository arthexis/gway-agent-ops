"""Offline metadata from the already-reviewed AgentOps tool catalog.

The declaration is not a registration manifest and grants no execution.
"""

import json

from .mcp_stdio import TOOLS


def descriptor():
    return {
        "schema_version": 1,
        "kind": "provider_tool_descriptor",
        "source_id": "agentops",
        "authority": "existing_agentops_admission_required",
        "tools": list(TOOLS),
    }


if __name__ == "__main__":
    print(json.dumps(descriptor(), sort_keys=True, ensure_ascii=False, allow_nan=False))
