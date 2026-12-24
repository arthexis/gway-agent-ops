"""Regression contract for stable MCP executable publication (#903)."""
from pathlib import Path


def test_mcp_manifest_uses_active_release_not_pinned_binary():
    source = Path(__file__).resolve().parents[1] / "ansible/publish-mcp.yml"
    content = source.read_text()
    assert "agentops_checkout_owner: arthe" in content
    assert 'agentops_owner_home: "/home/{{ agentops_checkout_owner }}"' in content
    assert 'agentops_install_root: "{{ agentops_owner_home }}/.local/share/gway-agent-ops"' in content
    for key, suffix in (("active", "current"), ("release", "releases"), ("checkout", "checkouts")):
        assert f'agentops_{key}_root: "{{{{ agentops_install_root }}}}/{suffix}"' in content
    assert 'agentops_manifest_path: "{{ agentops_manifest_dir }}/agentops.json"' in content
    validate = "ansible.builtin.import_tasks: tasks/validate-release.yml"
    publish = "ansible.builtin.import_tasks: tasks/publish-manifest.yml"
    assert content.index(validate) < content.index(publish)
    publication = (source.parent / "tasks/publish-manifest.yml").read_text()
    validation = (source.parent / "tasks/validate-release.yml").read_text()
    assert "agentops_active_root ~ '/bin/agent-mcp'" in publication
    assert "'executable': agentops_release_root ~ '/' ~ agentops_revision" not in publication
    assert "Verify active release pointer resolves to requested installation" in validation
    assert "agentops_active_target.stdout != agentops_release_root ~ '/' ~ agentops_revision" in validation
