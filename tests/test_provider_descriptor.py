"""Verify that the offline descriptor does not invoke any AgentOps operation."""
import json
import subprocess
import sys
import unittest
from unittest.mock import patch

from gway_agent_ops import mcp_stdio, provider_descriptor


class ProviderDescriptorTests(unittest.TestCase):
    def test_exact_existing_catalog_and_scope_counts(self):
        with patch.object(mcp_stdio, "call_tool", side_effect=AssertionError("no invocation")):
            catalog = mcp_stdio.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            row = provider_descriptor.descriptor()
        self.assertEqual(row["tools"], catalog["result"]["tools"])
        self.assertEqual(row["source_id"], "agentops")
        self.assertEqual(row["authority"], "existing_agentops_admission_required")
        self.assertNotIn("transport", row)
        self.assertEqual(len(row["tools"]), 31)
        self.assertEqual(sum(t["annotations"]["readOnlyHint"] for t in row["tools"]), 14)
        by_name = {t["name"]: t for t in row["tools"]}
        self.assertIn("execution_mode", by_name["submit"]["inputSchema"]["required"])
        self.assertFalse(by_name["submit"]["annotations"]["readOnlyHint"])
        self.assertFalse(by_name["task_start"]["annotations"]["readOnlyHint"])

    def test_cli_outputs_metadata_only(self):
        result = subprocess.run([sys.executable, "-B", "-m", "gway_agent_ops.provider_descriptor"],
                                check=True, capture_output=True, text=True, timeout=5)
        self.assertFalse(result.stderr)
        self.assertEqual(json.loads(result.stdout), provider_descriptor.descriptor())


if __name__ == "__main__":
    unittest.main()
