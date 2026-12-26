"""Native mailbox tests: no GitHub, network, Codex or systemd."""
import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from gway_agent_ops import coordination as c
from gway_agent_ops.dispatch import Busy, admission, timestamp
from gway_agent_ops.nonblocking import submit
from gway_agent_ops.observation import observe
from gway_agent_ops.reporting import enqueue, _key

REF="arthexis/example#1"
AT="2026-10-13T15:00:00Z"
CONFIG={"schema":1,"epoch":"a"*32,"members":["gway-001","gway-004"],
        "general_pickup_accepted":False}


@pytest.fixture
def mailbox(tmp_path,monkeypatch):
    box=c.Mailbox(tmp_path,{**CONFIG,"external_repository_leases":True},node="gway-001")
    monkeypatch.setattr(c,"configured",lambda root=c.DEFAULT_STATE:box)
    return box


def grant(box):
    row=box.snapshot()[0]
    box.apply([{**row,"state":"reserved"}])
    return row


def test_prelaunch_requires_grant_and_keeps_trace(mailbox):
    mailbox.reserve(REF,AT)  # Existing intent must finish via its original route.
    root=mailbox.root
    runner=Mock(return_value=Mock(returncode=0))
    with patch("gway_agent_ops.nonblocking.resolve",return_value={"labels":[]}), \
         patch("gway_agent_ops.nonblocking._launch_prerequisites",return_value="/usr/bin/agent"), \
         patch("gway_agent_ops.nonblocking._same_user_runtime_dir",return_value=None):
        first=submit(REF,AT,state_dir=root,runner=runner,trace_id="b"*32)
        assert first["state"]=="busy"
        assert runner.call_count==0
        assert observe(REF,AT,state_dir=root)["state"]=="unknown"
        original=grant(mailbox)
        result=submit(REF,AT,state_dir=root,runner=runner,trace_id="b"*32)
    assert result["state"]=="requested" and runner.call_count==1
    assert observe(REF,AT,state_dir=root)["submission_trace_id"]=="b"*32
    marker=root/"requests"/(_key(REF,timestamp(AT))+".json")
    claim=json.loads(marker.read_text())["coordination_claim"]
    assert claim["token"]==original["token"]
    with admission(REF,AT,state_dir=root) as row:
        assert row["coordination_claim"]==claim
        enqueue(REF,timestamp(AT),state_dir=root,status="finished",exit_code=0)
    assert mailbox.snapshot()==[{**original,"state":"terminal"}]
    mailbox.apply([{**original,"state":"released"}])
    assert mailbox.reserve(REF,AT) is None
    assert mailbox.snapshot()==[]


def test_direct_worker_requires_same_fence(mailbox):
    mailbox.reserve(REF,AT)
    with pytest.raises(Busy):
        with admission(REF,AT,state_dir=mailbox.root):
            pytest.fail("ungranted worker")
    original=grant(mailbox)
    with pytest.raises(RuntimeError):
        with admission(REF,AT,state_dir=mailbox.root):
            raise RuntimeError("worker uncertain")
    assert mailbox.snapshot()==[]
    assert mailbox.reserve("arthexis/example#2",AT) is None
    second=mailbox.snapshot()[0]
    assert second["repo"]==original["repo"] and second["identity"]!=original["identity"]
    mailbox.apply([{**second,"state":"reserved"}])
    assert mailbox.reserve("arthexis/example#2",AT)["identity"]==second["identity"]
    # Reservation retained. A terminal acknowledgement cannot be fabricated by
    # a late grant or a different token.
    with pytest.raises(c.CoordinationError):
        mailbox.apply([{**original,"state":"released"}])


def test_legacy_repo_index_migrates_without_retiring_claims(mailbox):
    import sqlite3
    mailbox.reserve(REF,AT)
    original=grant(mailbox)
    with sqlite3.connect(mailbox.path) as db:
        db.execute("CREATE UNIQUE INDEX active_repo ON intents(repo) WHERE state IN ('pending','reserved','terminal')")
    mailbox.reserve("arthexis/example#2",AT)
    second=mailbox.snapshot()[0]
    assert second["repo"]==original["repo"] and second["identity"]!=original["identity"]
    assert mailbox.reserve(REF,AT)["token"]==original["token"]
    mailbox.apply([{**second,"state":"reserved"}])
    assert mailbox.reserve("arthexis/example#2",AT)["token"]==second["token"]


def test_delayed_grant_cannot_resurrect_terminal(mailbox):
    assert mailbox.reserve(REF,AT) is None
    original=grant(mailbox)
    claim=mailbox.reserve(REF,AT)
    mailbox.terminal(REF,AT,claim)
    mailbox.apply([{**original,"state":"reserved"}])
    assert mailbox.reserve(REF,AT) is None
    assert mailbox.snapshot()==[{**original,"state":"terminal"}]
    mailbox.apply([{**original,"state":"released"}])
    mailbox.apply([{**original,"state":"reserved"}])
    assert mailbox.reserve(REF,AT) is None


def test_local_replay_does_not_create_second_intent(mailbox):
    mailbox.reserve(REF,AT)
    first=mailbox.snapshot()[0]
    assert mailbox.reserve("ARTHEXIS/EXAMPLE#1",AT) is None
    assert mailbox.snapshot()==[first]
    mailbox.apply([{**first,"state":"replayed"}])
    assert mailbox.reserve(REF,AT) is None
    assert mailbox.snapshot()==[]


def test_epoch_and_token_binding(mailbox):
    mailbox.reserve(REF,AT)
    first=mailbox.snapshot()[0]
    with pytest.raises(c.CoordinationError):
        mailbox.apply([{**first,"token":"0"*32,"state":"reserved"}])
    with pytest.raises(c.CoordinationError):
        c.Mailbox(mailbox.root,{**CONFIG,"epoch":"0"*32},node="gway-001").snapshot()
    with pytest.raises(c.CoordinationError):
        c.exchange({"operation":"snapshot","epoch":"0"*32},root=mailbox.root)
    assert mailbox.snapshot()==[first]


def test_removing_config_does_not_bypass_existing_mailbox(tmp_path,monkeypatch):
    c.Mailbox(tmp_path,CONFIG,node="gway-001").reserve(REF,AT)
    monkeypatch.setattr(c,"load_config",lambda:None)
    with pytest.raises(c.CoordinationError):
        c.configured(tmp_path)


def test_general_pickup_gate(monkeypatch):
    monkeypatch.setattr(c,"load_config",lambda:None)
    assert not c.general_pickup_ready()
    monkeypatch.setattr(c,"load_config",lambda:CONFIG)
    assert not c.general_pickup_ready()
    monkeypatch.setattr(c,"load_config",lambda:{**CONFIG,"general_pickup_accepted":True})
    assert c.general_pickup_ready()


def test_owner_retires_grant_without_launch(mailbox):
    mailbox.reserve(REF,AT)
    original=grant(mailbox)
    assert c.reconcile_terminal(REF,AT,root=mailbox.root)["state"]=="coordination_release_recorded"
    assert mailbox.snapshot()==[{**original,"state":"terminal"}]
    assert observe(REF,AT,state_dir=mailbox.root)["state"]=="unknown"


def test_canary_uses_separate_mailbox_and_only_synthetic_refs(tmp_path,monkeypatch):
    root=tmp_path/"canary"
    monkeypatch.setattr(c,"CANARY_ROOT",root)
    def config(path=c.CONFIG,**kwargs):
        return CONFIG if path==c.CANARY_CONFIG else None
    monkeypatch.setattr(c,"load_config",config)
    monkeypatch.setattr(c.socket,"gethostname",lambda:"gway-001")
    result=c.canary("prepare")
    assert result["intents"]==[{"ref":"agentops-canary/synthetic#1","state":"pending"}]
    box=c.Mailbox(root,CONFIG,node="gway-001")
    original=grant(box)
    assert c.canary("retire")["intents"][0]["state"]=="terminal"
    box.apply([{**original,"state":"released"}])
    assert c.canary("status")["intents"][0]["state"]=="released"
    assert c.configured(tmp_path/"production") is None
    assert not (tmp_path/"production").exists()


def test_coordination_configuration_is_outside_provider_manifest_directory():
    assert c.CONFIG.parent == c.CANARY_CONFIG.parent == Path("/etc/gway-agent-ops")
    assert c.CONFIG.name == "coordination.json"
    assert c.CANARY_CONFIG.name == "coordination-canary.json"

def test_isolated_workspaces_do_not_request_remote_issue_exclusivity(tmp_path):
    config = {**CONFIG, "issue_reservations": True}
    first = c.Mailbox(tmp_path / "a", config, node="gway-001")
    second = c.Mailbox(tmp_path / "b", config, node="gway-004")
    first.submission(REF, AT)
    second.submission(REF.upper(), "2026-10-13T15:02:00Z")
    second.submission("arthexis/example#2", AT)
    a, = first.snapshot()
    same, other = second.snapshot()
    assert a["repo"] == same["repo"] == other["repo"]
    assert all("issue_key" not in row for row in (a, same, other))
    assert a["identity"] != same["identity"]
    with pytest.raises(c.CoordinationError):
        first.apply([{**a, "issue_key": c.issue_key(REF), "state":"reserved"}])
    first.apply([{**a, "state":"reserved"}])
    first.terminal(REF, AT, first.reserve(REF, AT))
    assert first.snapshot() == [{**a, "state":"terminal"}]
    first.apply([{**a, "state":"released"}])
    assert first.snapshot() == []

def test_existing_unscoped_intent_is_not_rewritten(tmp_path):
    old = c.Mailbox(tmp_path, CONFIG, node="gway-001")
    old.submission(REF, AT)
    a, = old.snapshot()
    new = c.Mailbox(tmp_path, {**CONFIG, "issue_reservations":True}, node="gway-001")
    assert new.snapshot() == [a]

def test_direct_local_worker_without_mailbox_grant(tmp_path, monkeypatch):
    box = c.Mailbox(tmp_path, {**CONFIG, "issue_reservations": True}, node="gway-001")
    monkeypatch.setattr(c, "configured", lambda root: box)
    monkeypatch.setattr("gway_agent_ops.managed_app_server.enabled", lambda: False)
    with patch("gway_agent_ops.capacity.issue_mode", return_value=True), \
         patch.object(box, "reserve", side_effect=AssertionError("unexpected grant")):
        with admission(REF, AT, state_dir=tmp_path) as accepted:
            assert "coordination_claim" not in accepted
        assert box.snapshot() == []

def test_only_installed_destination_confirms_cut_to_new_watchtower(mailbox):
    from gway_agent_ops.upgrade_dispatch import cut_pending
    root=mailbox.root
    query={"operation":"apply","epoch":CONFIG["epoch"],"decisions":[]}
    old={"epoch":CONFIG["epoch"],"node":mailbox.node,"applied":0}
    assert c.exchange(query,root=root)==old
    mailbox.reserve(REF,AT)
    stale,=mailbox.snapshot()
    assert c.exchange(query,root=root)==old
    cut_pending(root,home=root)
    # Older Watchtower callers still see the original snapshot contract.
    assert c.exchange({"operation":"snapshot","epoch":CONFIG["epoch"]},root=root)=={
        "epoch":CONFIG["epoch"],"node":mailbox.node,"intents":[]}
    for _ in range(2):
        assert c.exchange(query,root=root)=={**old,"dispatch_cut":True}
    with pytest.raises(ValueError):
        c.exchange({**query,"decisions":[{**stale,"state":"reserved"}]},root=root)
    assert mailbox.snapshot()==[]
    (root/"dispatch-cutoff.json").write_text("{}")
    with pytest.raises(ValueError):
        c.exchange(query,root=root)
