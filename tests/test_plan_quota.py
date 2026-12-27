"""Full RPC fixtures only. No Codex process, account or network required."""
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import Mock

import pytest

from gway_agent_ops import adaptive_budget, codex_budget, pickup_budget, quota_probe
from gway_agent_ops.contracts import status_data
from gway_agent_ops.pickup_policy import budget_decision
from gway_agent_ops.spare_budget import estimate


@pytest.fixture
def probe(monkeypatch):
    monkeypatch.setattr(pickup_budget, "runtime_context", lambda: {"environment": {}})
    monkeypatch.setattr(pickup_budget, "resolve_codex_binary", Mock(return_value="fixture"))
    monkeypatch.setattr(pickup_budget.subprocess, "Popen", Mock(return_value=Mock()))
    monkeypatch.setattr(pickup_budget, "Wire", Mock())
    monkeypatch.setattr(pickup_budget, "initialize", Mock(return_value={"userAgent": "codex-cli/1.2.3 private"}))
    monkeypatch.setattr(pickup_budget, "account_matches", lambda *a: True)

    def read(bucket, **extra):
        rpc = Mock(return_value={"rateLimits": bucket, "ordinaryUsageAllowed": True, **extra})
        monkeypatch.setattr(pickup_budget, "_rpc", rpc)
        result = pickup_budget.read_live_budgets_diagnostic()
        assert rpc.call_count == 1 and rpc.call_args.args[-1] == "account/rateLimits/read"
        assert "private" not in json.dumps(result)
        return result
    return read


def window(minutes=10080, used=10, hours=24):
    return {"windowDurationMins": minutes, "usedPercent": used,
            "resetsAt": (datetime.now(timezone.utc) + timedelta(hours=hours)).timestamp()}


def pro():
    return {"limitId": "codex", "planType": "pro", "primary": window(), "secondary": None}


@pytest.mark.parametrize("slot", ["primary", "secondary"])
def test_pro_full_read(probe, slot, tmp_path):
    bucket = dict(pro(), primary=None)
    bucket[slot] = window()
    result = probe(bucket)
    now = datetime.now(timezone.utc)
    assert result["app_server_version"] == "1.2.3"
    assert result["authority"]["observed_window_minutes"] == [10080]
    assert result["authority"]["applicable_windows"] == ["weekly"]
    assert quota_probe.classify(result, now=now) == "eligible"
    data = result["budgets"]
    short = data["five_hour"]
    assert not short["applicable"] and not short["available"]
    assert short["remaining_percent"] is short["resets_at"] is None
    forecast = estimate(data, now=now, task_minutes=30, normal_weekly_per_hour=1, task_weekly_percent=5)
    assert forecast["spare"] and "five_hour_reserve_percent" not in forecast
    assert not any(k.startswith("scenario_") for k in forecast)
    assert budget_decision(data, now=now + timedelta(minutes=6)) == "budget_stale"
    path = tmp_path / "private" / "ledger.sqlite"
    assert adaptive_budget.record(data, "a"*64, path=path, now=now)
    assert adaptive_budget.samples(path=path, context="a"*64)[0]["short_remaining"] is None
    assert not adaptive_budget.samples(path=path, context="b"*64)


@pytest.mark.parametrize("changes", [
    {"planType": None}, {"planType": "unknown"}, {"planType": "plus"},
    {"limitId": "other"}, {"spendControlReached": True}, {"rateLimitReachedType": "other"},
    {"primary": None}, {"secondary": window()}, {"secondary": window(300)},
    {"primary": window(60)}, {"primary": window(used=True)}, {"primary": window(used=-1)},
    {"primary": window(hours=200)}, {"primary": window(hours=-1)}, {"primary": window(used=100)},
])
def test_no_unsafe_dispatch(probe, changes):
    result = probe({**pro(), **changes})
    now = datetime.now(timezone.utc)
    assert quota_probe.classify(result, now=now) != "eligible"
    assert budget_decision(result["budgets"], now=now) != "eligible"


def test_reordered_plus_and_conflicting_evidence(probe):
    bucket = dict(pro(), planType="plus", secondary=window(300, hours=4))
    assert probe(bucket)["stage"] == "ok"
    assert probe(bucket, planType="pro")["reason"] == "plan_unverified"
    assert probe(pro(), ordinaryUsageAllowed=False)["reason"] == "ordinary_usage_denied"
    assert probe(pro(), rateLimitsByLimitId={"codex": bucket})["reason"] == "quota_bucket_conflict"


def test_account_switch_sparse_log_and_unrelated_bucket(tmp_path):
    root = tmp_path / "sessions"
    root.mkdir()
    auth = tmp_path / "auth.json"
    now = datetime.now(timezone.utc)

    def read(account):
        auth.write_text(json.dumps({"tokens": {"account_id": account}}))
        auth.chmod(0o600)
        return codex_budget.read_display_budgets(root, cache_dir=tmp_path / "cache")

    def event(name, account, bucket, age, minutes, used):
        limits = {"account_id": account, "limit_id": bucket,
                  "primary": {"window_minutes": minutes, "used_percent": used}}
        (root / name).write_text(json.dumps({"type": "event_msg",
            "timestamp": (now - timedelta(seconds=age)).isoformat(),
            "payload": {"type": "token_count", "rate_limits": limits}}))

    event("old.jsonl", "A", "codex", 30, 300, 50)
    event("fresh.jsonl", "B", "codex", 20, 10080, 10)
    event("other.jsonl", "B", "other", 10, 10080, 80)
    assert read("A")["five_hour"]["available"]
    data = read("B")
    assert not data["five_hour"]["available"]
    assert data["weekly"]["remaining_percent"] == 90
    assert budget_decision(data, now=now) == "budget_unknown"
    status = status_data(**data)
    assert set(status["budget"]) == {"five_hour", "weekly"}
    assert status["quota"]["plan"] is None


def test_runtime_home_takes_precedence(tmp_path, monkeypatch):
    from gway_agent_ops import runtime
    monkeypatch.setattr(runtime, "runtime_context", lambda: {"codex_home": str(tmp_path)})
    assert codex_budget._sessions(None) == tmp_path / "sessions"


def test_prolite_001_weekly_primary(probe):
    bucket = dict(pro(), planType="prolite", spendControlReached=False)
    result = probe(bucket, rateLimitsByLimitId={"codex": bucket})
    now = datetime.now(timezone.utc)
    assert result["authority"]["plan"] == "prolite"
    assert result["authority"]["observed_window_minutes"] == [10080]
    assert quota_probe.classify(result, now=now) == "eligible"
    data = result["budgets"]
    assert data["five_hour"]["applicable"] is False
    assert data["five_hour"]["remaining_percent"] is None
    assert estimate(data, now=now, normal_weekly_per_hour=0.5,
                    task_weekly_percent=2, task_minutes=15)["spare"]
    assert probe(bucket, ordinaryUsageAllowed=False)["reason"] == "ordinary_usage_denied"
    for invalid in (dict(bucket, primary=None), dict(bucket, secondary=window(300)),
                    dict(bucket, planType="prolite_unknown"), dict(bucket, primary=window(used=100))):
        assert budget_decision(probe(invalid)["budgets"], now=datetime.now(timezone.utc)) != "eligible"


@pytest.mark.parametrize("plan", ["plus", "pro", "prolite"])
def test_installed_cli_window_contract(probe, monkeypatch, capsys, plan):
    from gway_agent_ops import cli, working_hours
    monkeypatch.setattr(cli, "load_runtime_environment", lambda: None)
    monkeypatch.setattr("gway_agent_ops.admission_status.status", lambda: {"available": True})
    monkeypatch.setattr("gway_agent_ops.pickup_activation.status", lambda: {})
    monkeypatch.setattr("gway_agent_ops.coordination.coordination_status", lambda: {})
    monkeypatch.setattr(working_hours, "schedule", lambda: {"fixture": True})
    monkeypatch.setattr(working_hours, "expected", lambda *args: 6.14)
    plus = plan == "plus"
    bucket = dict(pro(), planType=plan, primary=window(used=50),
                  secondary=window(300, used=50, hours=3) if plus else None)
    raw = probe(bucket)
    monkeypatch.setattr(codex_budget, "read_display_budgets", lambda: raw["budgets"])

    def invoke(*args):
        assert cli.main([*args, "--json"]) == 0
        envelope = json.loads(capsys.readouterr().out)
        assert envelope["command"] == args[0] and envelope["status"] == "ok"
        return envelope["data"]

    rpc = pickup_budget._rpc
    status = invoke("status")
    assert rpc.call_count == 1
    diagnostic = invoke("quota-diagnostic")
    spare = invoke("spare-budget", "--normal-weekly-per-hour", "0.5",
                   "--task-weekly-percent", "2", "--task-minutes", "15",
                   *(["--task-five-hour-percent", "3"] if plus else []))
    assert rpc.call_count == 3
    assert spare["spare"] and ("five_hour_reserve_percent" in spare) == plus
    assert status["quota"] == spare["quota"]
    assert status["quota"]["informational"] is True
    for row in (status["quota"], diagnostic["authority"]):
        assert row["plan"] == plan
        assert row["applicable_windows"] == (["five_hour", "weekly"] if plus else ["weekly"])
    for row in (status, diagnostic, spare):
        windows = row.get("budget", row.get("budgets"))
        assert windows["weekly"]["remaining_percent"] == 50
        assert windows["five_hour"]["remaining_percent"] == (50 if plus else None)
        assert windows["five_hour"]["applicable"] == plus
        pacing = row["budget_pacing"]
        assert pacing["weekly"]["working_linear_expected_used_percent"] == 6.14
        assert pacing["five_hour"]["working_linear_expected_used_percent"] == (6.14 if plus else None)
