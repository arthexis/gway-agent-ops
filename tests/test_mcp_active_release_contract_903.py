"""Regression contract for stable MCP executable publication (#903)."""
from pathlib import Path


def test_mcp_manifest_uses_active_release_not_pinned_binary():
    source = Path(__file__).resolve().parents[1] / "ansible/publish-mcp.yml"
    content = source.read_text()
    assert "agentops_active_root: /home/arthe/.local/share/gway-agent-ops/current" in content
    assert "agentops_active_root ~ '/bin/agent-mcp'" in content
    assert "'executable': agentops_release_root ~ '/' ~ agentops_revision" not in content
    assert "Verify active release pointer resolves to requested installation" in content
    assert "agentops_active_target.stdout != agentops_release_root ~ '/' ~ agentops_revision" in content
