import pytest
from gway_agent_ops import noninteractive as n, executor, continuation, operator_requests
from test_background_continuation import fixture, REF, AT
from test_managed_app_server import FakeWire
from gway_agent_ops import managed_app_server as m

@pytest.mark.parametrize("config", ["", 'approval_policy = "on-request"', 'approval_policy = "never"\nprofile = "other"', 'broken = ['])
def test_config_fails_closed_without_rewrite(tmp_path, config):
    path = tmp_path / "config.toml"
    path.write_text(config)
    with pytest.raises(ValueError, match="managed_noninteractive_policy"):
        n.validate({"codex_home": str(tmp_path)})
    assert path.read_text() == config

def test_config_and_env_preserve_authority(tmp_path):
    (tmp_path / "config.toml").write_text('approval_policy = "never"\nsandbox_mode = "read-only"')
    n.validate({"codex_home": str(tmp_path)})
    original = {"CODEX_HOME": str(tmp_path)}
    assert n.environment(original) == {**original, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", "SSH_ASKPASS_REQUIRE": "never"}
    assert original == {"CODEX_HOME": str(tmp_path)}

def test_initial_rejects_before_acceptance(fixture):
    state, _, issue, runtime = fixture
    from pathlib import Path
    (Path(runtime()["codex_home"]) / "config.toml").write_text('approval_policy = "on-request"')
    with pytest.raises(executor.ExecutionError, match="managed_noninteractive_policy_required"):
        executor.execute(REF, at=AT, workspace_root=state, state_dir=state,
                         runtime=runtime, resolver=lambda *a, **kw: issue,
                         runner=lambda *a, **kw: pytest.fail("unexpected model launch"))
    from gway_agent_ops.observation import observe
    assert observe(REF, AT, state_dir=state)["state"] == "unknown"

def test_prompts_have_shared_policy(fixture, monkeypatch):
    _, _, issue, _ = fixture
    monkeypatch.setattr(operator_requests, "enabled", lambda: True)
    assert n.INSTRUCTION in executor.build_issue_prompt(issue)
    assert n.INSTRUCTION in executor.build_self_select_prompt({**issue,"kind":"issue"})
    assert n.INSTRUCTION in continuation.prompt({"operation":"extract"})
    assert "agent task ask" not in continuation.instruction()

def test_managed_wire_never_relays_questions(tmp_path):
    wire = FakeWire(tmp_path)
    with pytest.raises(m.Unconfirmed, match="local_approval"):
        m.run_turn(wire, cwd=tmp_path, prompt="work", allow_questions=False,
                   worker=lambda *a: pytest.fail("question relayed"))
    assert not any(msg.get("id") == 7 for msg in wire.sent)

@pytest.mark.parametrize("config,requirements", [
    ({"config":{"approval_policy":"on-request"}}, {"requirements":None}),
    ({"config":{}}, {"requirements":None}),
    ({"config":{"approval_policy":"never"}}, {"requirements":{"allowedApprovalPolicies":["on-request"]}}),
    ({"config":{"approval_policy":"never"}}, {}),
    ({"config":{"approval_policy":"never"}}, {"requirements":[]}),
])
def test_resolved_config_fails_closed(config, requirements):
    with pytest.raises(ValueError, match="managed_"):
        n.require_effective(config, requirements)

def test_resolved_config_and_org_requirements():
    n.require_effective({"config":{"approval_policy":"never"}}, {"requirements":{"allowedApprovalPolicies":["never"]}})
    n.require_effective({"config":{"approval_policy":"never"}}, {"requirements":None})

def test_effective_rejection_precedes_admission(fixture, monkeypatch):
    state, _, issue, runtime = fixture
    def blocked(*a):
        raise ValueError("managed_noninteractive_policy_required")
    monkeypatch.setattr(n,"validate_effective",blocked)
    with pytest.raises(executor.ExecutionError, match="managed_noninteractive_policy_required"):
        executor.execute(REF, at=AT, workspace_root=state, state_dir=state,
                         runtime=runtime,resolver=lambda *a,**kw:issue,
                         runner=lambda *a,**kw:pytest.fail("unexpected launch"))
    from gway_agent_ops.observation import observe
    assert observe(REF, AT, state_dir=state)["state"]=="unknown"

@pytest.mark.parametrize("prior",[None,"12345678-1234-1234-1234-123456789abc"])
def test_thread_effective_policy_before_turn(tmp_path, prior):
    class BadPolicy(FakeWire):
        def send(self,msg):
            super().send(msg)
            if msg.get("method") in ("thread/start","thread/resume"):
                self.inbox[-1]["result"]["approvalPolicy"]="on-request"
    wire=BadPolicy(tmp_path, question=False)
    with pytest.raises(m.Unconfirmed,match="managed_noninteractive_thread_policy_required"):
        m.run_turn(wire,cwd=tmp_path,prompt="work",prior=prior,allow_questions=False)
    assert not any(msg.get("method")=="turn/start" for msg in wire.sent)
