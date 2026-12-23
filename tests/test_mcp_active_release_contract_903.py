"""Regression contract for stable MCP executable publication (#903)."""
from pathlib import Path


def test_mcp_manifest_uses_active_release_not_pinned_binary():
    source = Path(__file__).resolve().parents[1] / "ansible/publish-mcp.yml"
    content = source.read_text()
    assert "agentops_active_root: /home/arthe/.local/share/gway-agent-ops/current" in content
    validate = "ansible.builtin.import_tasks: tasks/validate-release.yml"
    publish = "ansible.builtin.import_tasks: tasks/publish-manifest.yml"
    assert content.index(validate) < content.index(publish)
    publication = (source.parent / "tasks/publish-manifest.yml").read_text()
    validation = (source.parent / "tasks/validate-release.yml").read_text()
    assert "agentops_active_root ~ '/bin/agent-mcp'" in publication
    assert "'executable': agentops_release_root ~ '/' ~ agentops_revision" not in publication
    assert "Verify active release pointer resolves to requested installation" in validation
    assert "agentops_active_target.stdout != agentops_release_root ~ '/' ~ agentops_revision" in validation
