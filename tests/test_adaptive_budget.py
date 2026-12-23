from datetime import datetime, timedelta, timezone
import os

from gway_agent_ops import adaptive_budget as adaptive

NOW = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)
CONTEXT = "a" * 64
CALIBRATION = {"normal_weekly_per_hour": .5, "task_weekly_percent": 5,
               "task_five_hour_percent": 20, "task_minutes": 90,
               "weekly_reserve": 10, "five_hour_reserve": 20}


def budget(now=NOW, weekly=80):
    def window(remaining, hours):
        return {"available": True, "plan": "plus", "applicable": True, "source": "codex_app_server_rate_limits", "remaining_percent": remaining,
                "observed_at": now.isoformat(), "resets_at": (NOW + timedelta(hours=hours)).isoformat()}
    return {"five_hour": window(90, 4), "weekly": window(weekly, 48)}


def history(heavy=False):
    rows = []
    for i in range(73):
        t = NOW - timedelta(hours=72-i)
        remaining = 100 - (max(0, i-66) * 2 if heavy else 0)
        rows.append({"observed_at": t.isoformat(), "context": CONTEXT, "kind": "hourly",
                     "weekly_remaining": remaining, "weekly_reset": (NOW + timedelta(hours=48)).isoformat()})
    return rows


def test_quiet_history_gradually_reduces_forecast_in_shadow_only():
    result = adaptive.shadow(budget(weekly=100), history(), now=NOW, calibration=CALIBRATION)
    assert result["history"] == "sufficient"
    assert 0 < result["baseline_weight"] < 1
    assert result["forecast_normal_weekly_percent"] < 24
    assert result["mode"] == "shadow"
    assert result["task_cost_source"] == "fixed_unverified_attribution"


def test_recent_heavy_use_increases_near_term_forecast():
    quiet = adaptive.shadow(budget(weekly=88), history(), now=NOW, calibration=CALIBRATION)
    heavy = adaptive.shadow(budget(weekly=88), history(heavy=True), now=NOW, calibration=CALIBRATION)
    assert heavy["recent_rate"] > .5
    assert heavy["forecast_normal_weekly_percent"] > quiet["forecast_normal_weekly_percent"]


def test_missing_or_stale_history_does_not_produce_adaptive_decision():
    assert adaptive.shadow(budget(), history()[-5:], now=NOW, calibration=CALIBRATION)["history"] == "insufficient"
    assert adaptive.shadow(budget(), history()[:-5], now=NOW, calibration=CALIBRATION)["adaptive"] is None
    missing = budget()
    missing["weekly"]["available"] = False
    assert adaptive.shadow(missing, history(), now=NOW, calibration=CALIBRATION)["history"] == "budget_unavailable"


def test_reset_and_missing_intervals_are_not_counted_as_usage():
    rows = history()
    for i, row in enumerate(rows):
        row["weekly_reset"] = (NOW + timedelta(days=i+1)).isoformat()
    assert adaptive.shadow(budget(), rows, now=NOW, calibration=CALIBRATION)["valid_intervals"] == 0


def test_small_reset_timestamp_jitter_does_not_discard_a_valid_window():
    rows = history()
    for i, row in enumerate(rows):
        row["weekly_reset"] = (NOW + timedelta(hours=48, seconds=i % 2)).isoformat()
    assert adaptive.shadow(budget(), rows, now=NOW, calibration=CALIBRATION)["valid_intervals"] == 72
    rows[-2]["weekly_reset"] = (NOW - timedelta(seconds=1)).isoformat()
    rows[-1]["weekly_reset"] = (NOW + timedelta(seconds=1)).isoformat()
    assert adaptive.shadow(budget(), rows, now=NOW, calibration=CALIBRATION)["valid_intervals"] == 70


def test_private_sampling_is_deduplicated_and_task_pairs_are_unverified(tmp_path):
    path = tmp_path / "private" / "ledger.sqlite"
    assert adaptive.record(budget(), CONTEXT, path=path, now=NOW)
    assert not adaptive.record(budget(now=NOW + timedelta(minutes=5)), CONTEXT, path=path, now=NOW + timedelta(minutes=5))
    assert adaptive.record(budget(), CONTEXT, kind="task_start", task_id="sample", path=path, now=NOW)
    assert adaptive.record(budget(), CONTEXT, kind="task_end", task_id="sample", duration_seconds=123, path=path, now=NOW)
    rows = adaptive.samples(path=path, context=CONTEXT)
    result = adaptive.summary(rows)
    assert result["hourly_samples"] == 1
    assert result["task_endpoint_pairs_unverified"] == 1
    assert result["latest_task_sample"]["duration_seconds"] == 123
    assert result["latest_task_sample"]["attribution"] == "unverified_account_wide"
    assert adaptive.samples(path=path, context="b" * 64) == []
    assert path.stat().st_mode & 0o077 == 0


def test_failed_hourly_reads_are_rate_limited_per_runtime_context(tmp_path):
    path = tmp_path / "private" / "ledger.sqlite"
    assert adaptive.reserve_hourly(CONTEXT, path=path, now=NOW)
    assert not adaptive.reserve_hourly(CONTEXT, path=path, now=NOW + timedelta(minutes=9))
    assert adaptive.reserve_hourly(CONTEXT, path=path, now=NOW + timedelta(minutes=10))
    assert adaptive.reserve_hourly("b" * 64, path=path, now=NOW + timedelta(minutes=10))


def test_task_endpoint_delta_is_unknown_across_a_reset(tmp_path):
    path = tmp_path / "private" / "ledger.sqlite"
    start = budget()
    end = budget(now=NOW + timedelta(minutes=10), weekly=75)
    end["five_hour"]["resets_at"] = (NOW + timedelta(hours=5)).isoformat()
    assert adaptive.record(start, CONTEXT, kind="task_start", task_id="run", path=path, now=NOW)
    assert adaptive.record(end, CONTEXT, kind="task_end", task_id="run", path=path, now=NOW + timedelta(minutes=10))
    result = adaptive.summary(adaptive.samples(path=path, context=CONTEXT))["latest_task_sample"]
    assert result["five_hour_delta_percent"] is None
    assert result["weekly_delta_percent"] == 5
    assert result["attribution"] == "unverified_account_wide"


def test_scheduler_sampler_collects_once_without_creating_agent_work(tmp_path, monkeypatch):
    from gway_agent_ops import self_select_runtime as runtime, self_select_store as store
    path = tmp_path / "private" / "ledger.sqlite"
    now = datetime.now(timezone.utc)
    store.create(path=path, now=now)
    monkeypatch.setattr(adaptive, "context_id", lambda: CONTEXT)
    calls = []
    def reader():
        calls.append(1)
        observed = datetime.now(timezone.utc)
        def window(hours):
            return {"available": True, "plan": "plus", "applicable": True, "source": "codex_app_server_rate_limits", "remaining_percent": 80,
                    "observed_at": observed.isoformat(), "resets_at": (observed + timedelta(hours=hours)).isoformat()}
        return {"five_hour": window(4), "weekly": window(48)}
    assert runtime.sample_hourly(path=path, now=now, reader=reader)
    assert not runtime.sample_hourly(path=path, now=datetime.now(timezone.utc), reader=reader)
    assert calls == [1]
    assert store.inspect(path=path)["claims"] == []


def test_account_hash_survives_refresh_and_separates_accounts(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    auth = home / "auth.json"
    auth.write_text('{"tokens":{"account_id":"account-one","access_token":"synthetic-secret"}}')
    auth.chmod(0o600)
    runtime = lambda: {"codex_home": str(home)}
    first = adaptive.context_id(runtime=runtime)
    replacement = home / "new"
    replacement.write_text('{"tokens":{"account_id":"account-one","access_token":"refreshed-secret"}}')
    replacement.chmod(0o600)
    os.replace(replacement, auth)
    assert adaptive.context_id(runtime=runtime) == first
    replacement.write_text('{"tokens":{"account_id":"account-two"}}')
    replacement.chmod(0o600)
    os.replace(replacement, auth)
    assert adaptive.context_id(runtime=runtime) != first
    assert "account-one" not in first and "synthetic" not in first


def test_shadow_failure_does_not_change_the_fixed_decision(monkeypatch):
    from gway_agent_ops import self_select_runtime as runtime
    monkeypatch.setattr(adaptive, "context_id", lambda: (_ for _ in ()).throw(IndexError("unavailable")))
    observed = budget(now=NOW, weekly=90)
    result = runtime.budget(now=NOW, reader=lambda: observed, profile_reader=lambda: CALIBRATION)
    assert result["spare"] is True
    assert result["adaptive_shadow"]["history"] == "unavailable"


def test_changed_context_during_live_read_discards_observation_and_shadow(tmp_path, monkeypatch):
    from gway_agent_ops import self_select_runtime as runtime, self_select_store as store
    path = tmp_path / "private" / "ledger.sqlite"
    now = datetime.now(timezone.utc)
    store.create(path=path, now=now)
    values = iter([CONTEXT, "b" * 64])
    monkeypatch.setattr(adaptive, "context_id", lambda: next(values))
    def reader():
        observed = datetime.now(timezone.utc)
        def window(hours):
            return {"available": True, "plan": "plus", "applicable": True, "source": "codex_app_server_rate_limits", "remaining_percent": 80,
                    "observed_at": observed.isoformat(), "resets_at": (observed + timedelta(hours=hours)).isoformat()}
        return {"five_hour": window(4), "weekly": window(48)}
    assert not runtime.sample_hourly(path=path, now=now, reader=reader)
    assert adaptive.samples(path=path, context=CONTEXT) == []
    values = iter([CONTEXT, "b" * 64])
    result = runtime.budget(reader=reader, profile_reader=lambda: CALIBRATION)
    assert result["adaptive_shadow"]["history"] == "unavailable"
    assert result["spare"] is False
    assert result["reason"] == "budget_unknown"


def test_adaptive_disagreement_does_not_change_fixed_dispatch(monkeypatch):
    from gway_agent_ops import self_select_runtime as runtime
    monkeypatch.setattr(adaptive, "context_id", lambda: CONTEXT)
    monkeypatch.setattr(adaptive, "samples", lambda **kwargs: [])
    monkeypatch.setattr(adaptive, "shadow", lambda *args, **kwargs: {
        "mode": "shadow", "history": "sufficient", "adaptive": {"spare": False}})
    result = runtime.budget(now=NOW, reader=lambda: budget(now=NOW, weekly=90),
                            profile_reader=lambda: CALIBRATION)
    assert result["spare"] is True
    assert result["adaptive_shadow"]["adaptive"]["spare"] is False


def test_status_exposes_fixed_decision_and_shadow_without_raw_samples(monkeypatch, capsys):
    import json
    from gway_agent_ops import cli, self_select_runtime as runtime, self_select_store as store
    monkeypatch.setattr(cli, "load_runtime_environment", lambda: ())
    monkeypatch.setattr(store, "inspect", lambda: {"schedule": {"state": "active"}, "claims": []})
    monkeypatch.setattr(runtime, "profile", lambda: CALIBRATION)
    monkeypatch.setattr(runtime, "budget", lambda: {"spare": True, "adaptive_shadow": {"mode": "shadow", "adaptive": None}})
    monkeypatch.setattr(adaptive, "context_id", lambda: CONTEXT)
    monkeypatch.setattr(adaptive, "samples", lambda **kwargs: [])
    assert cli.main(["self-select-status", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)["data"]
    assert result["budget_estimate"]["spare"] is True
    assert result["budget_estimate"]["adaptive_shadow"]["mode"] == "shadow"
    assert result["adaptive_observations"]["hourly_samples"] == 0
    assert CONTEXT not in json.dumps(result)
