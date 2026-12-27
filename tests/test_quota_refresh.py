"""Real projection, authority, owner locks and retry state. No Codex or pickup."""
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gway_agent_ops import codex_budget, pickup_budget as live
from gway_agent_ops import quota_display as display, quota_refresh as refresh
from gway_agent_ops.adaptive_budget import context_id


def reply(plan="prolite", account="one"):
    now = datetime.now(timezone.utc)
    def window(minutes):
        return {"windowDurationMins": minutes, "usedPercent": 9,
                "resetsAt": (now + timedelta(hours=2)).timestamp()}
    return {"ordinaryUsageAllowed": True, "accountId": account,
            "rateLimits": {"limitId": "codex", "planType": plan,
                           "primary": window(10080),
                           "secondary": window(300) if plan == "plus" else None}}


@pytest.fixture
def owner(tmp_path, monkeypatch):
    volatile = tmp_path / "volatile"
    volatile.mkdir(mode=0o700)
    home = tmp_path / "owner"
    locks = [home / ".local/share/gway-agent-ops/.deploy.lock",
             home / ".local/share/gway-agent-ops/dispatch/quota-probe.lock"]
    for path in locks:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600)
    auth = home / "auth.json"
    def switch(name):
        auth.write_text(json.dumps({"tokens": {"account_id": name}}))
        auth.chmod(0o600)
    switch("one")
    context = {"codex_home": str(home), "environment": {}}
    monkeypatch.setattr(display, "_directory", lambda: volatile)
    monkeypatch.setattr(refresh, "_context", lambda h: context)
    monkeypatch.setattr(refresh, "_ready", lambda: True)
    monkeypatch.setattr(live, "resolve_codex_binary", Mock(return_value="fixture"))
    monkeypatch.setattr(live.subprocess, "Popen", Mock(return_value=Mock()))
    monkeypatch.setattr(live, "Wire", Mock())
    monkeypatch.setattr(live, "initialize", Mock(return_value={}))
    rpc = Mock(return_value=reply())
    monkeypatch.setattr(live, "_rpc", rpc)
    monkeypatch.setattr(codex_budget, "_sessions", lambda root: home / "sessions")
    return SimpleNamespace(home=home, volatile=volatile, context=context,
                           account=context_id(runtime=lambda: context),
                           switch=switch, locks=locks, rpc=rpc,
                           tick=lambda: refresh._tick(home))


@pytest.mark.parametrize("plan", ["plus", "pro", "prolite"])
def test_idle_without_pickup_and_no_lcd_polling(owner, plan):
    owner.rpc.return_value = reply(plan)
    assert owner.tick() == "published"
    budgets = display.read(owner.account)
    assert budgets["weekly"]["remaining_percent"] == 91
    assert budgets["five_hour"]["applicable"] is (plan == "plus")
    for _ in range(20):
        assert codex_budget.read_display_budgets() == budgets
        assert owner.tick() == "fresh"
    assert owner.rpc.call_count == 1
    # A foreground authority check still performs a real RPC.
    owner.rpc.return_value = reply("plus")
    assert live.read_live_budgets_diagnostic(context=owner.context)["stage"] == "ok"
    assert owner.tick() == "fresh"
    assert display.read(owner.account)["weekly"]["plan"] == "plus"
    assert owner.rpc.call_count == 2


def test_due_failure_preserves_observation_and_expires(owner, monkeypatch):
    now = datetime.now(timezone.utc)
    old = live.parse_limits(reply(), observed=now - timedelta(minutes=11))
    assert display.publish(owner.account, old)
    owner.rpc.return_value = reply(account="unmatched")
    clock = Mock(return_value=1000)
    monkeypatch.setattr(refresh, "time", SimpleNamespace(monotonic=clock))
    for delay in (120, 240, 480, 480):
        assert owner.tick() == "unavailable"
        clock.return_value += delay-1
        assert owner.tick() == "backoff"
        clock.return_value += 1
    assert owner.rpc.call_count == 4
    assert display.read(owner.account) == old
    assert display.read(owner.account, now=now + timedelta(minutes=5)) is None
    owner.rpc.return_value = reply()
    assert owner.tick() == "published"
    assert display.read(owner.account) != old


def test_switch_during_rpc_and_private_retry_partition(owner):
    def moved(*args):
        owner.switch("two")
        return reply(account="one")
    owner.rpc.side_effect = moved
    assert owner.tick() == "unavailable"
    assert display.read(owner.account) is None
    owner.rpc.side_effect = None
    owner.rpc.return_value = reply(account="two")
    assert owner.tick() == "published"
    assert display.read(owner.account) is None
    for path in owner.volatile.iterdir():
        assert path.stat().st_mode & 0o077 == 0
        assert b'"two"' not in path.read_bytes()


def test_exclusion_lasts_through_read(owner, monkeypatch):
    def inspect(*args):
        for path in owner.locks:
            with path.open() as stream, pytest.raises(BlockingIOError):
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            owner.tick()
        return reply()
    for path in owner.locks:
        with path.open() as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            with pytest.raises(BlockingIOError):
                owner.tick()
    with display.reader_slot(), pytest.raises(BlockingIOError):
        owner.tick()
    monkeypatch.setattr(refresh, "_ready", lambda: False)
    assert owner.tick() == "pressure"
    owner.rpc.assert_not_called()
    monkeypatch.setattr(refresh, "_ready", lambda: True)
    owner.rpc.side_effect = inspect
    assert owner.tick() == "published"
    assert owner.rpc.call_count == 1


@pytest.mark.parametrize("index", [0, 1])
def test_missing_owner_lock_is_never_created(owner, index):
    owner.locks[index].unlink()
    with pytest.raises(FileNotFoundError):
        owner.tick()
    assert not owner.locks[index].exists()
    owner.rpc.assert_not_called()


def test_unit_enforces_volatile_sandbox():
    root = Path(__file__).resolve().parents[1] / "packaging/systemd"
    service = (root / "gway-agent-ops-quota-display.service").read_text()
    for item in ("-IB -m gway_agent_ops.quota_refresh", "ProtectSystem=strict",
                 "PrivateUsers=yes", "ReadWritePaths=%t", "StandardError=null", "StandardOutput=null",
                 "ConditionHost=gway-001", "MemoryMax=", "TimeoutStartSec="):
        assert item in service
    for name in ("auth.json", "config.toml"):
        assert (f"BindReadOnlyPaths=%h/.local/share/gway-agent-ops/codex-home/{name}:"
                f"%t/{refresh.SCRATCH}/{name}") in service
    assert "schedule-tick" not in service
    assert "Persistent=false" in (root / "gway-agent-ops-quota-display.timer").read_text()


def test_release_lock_must_be_canonical(owner):
    lock = owner.locks[0]
    other = lock.rename(lock.with_name("other"))
    lock.symlink_to(other)
    with pytest.raises(ValueError):
        owner.tick()
    owner.rpc.assert_not_called()


def test_sandbox_keeps_adopted_account_and_refuses_writable_home(tmp_path, monkeypatch):
    from gway_agent_ops import runtime, quota_owner
    monkeypatch.delenv(quota_owner.MODE, raising=False)
    monkeypatch.setenv('CODEX_HOME', '/ignored/ambient')

    home = tmp_path / "owner"
    root = home / ".local/share/gway-agent-ops"
    codex = root / "codex-home"
    root.mkdir(parents=True, mode=0o700)
    codex.mkdir(mode=0o700)
    (codex / "config.toml").touch(mode=0o600)
    auth = codex / "auth.json"
    auth.write_text(json.dumps({"tokens": {"account_id": "one"}}))
    auth.chmod(0o600)
    scratch = tmp_path / refresh.SCRATCH
    scratch.mkdir(mode=0o700)
    monkeypatch.setattr(display, "_directory", lambda: tmp_path)
    monkeypatch.setattr(refresh, "runtime_context", lambda: runtime.runtime_context(root=root, env={}))
    # Simulate mount identity and flags without privileged mounts or copies.
    bound = {scratch / name for name in ("auth.json", "config.toml")}
    for path in bound:
        path.touch(mode=0o600)
    def samefile(target, source):
        return target in bound and source == codex / target.name

    monkeypatch.setattr(Path, "samefile", samefile)
    readonly = {home, str(codex), "/", *bound}
    monkeypatch.setattr(os, "statvfs", lambda p: SimpleNamespace(
        f_flag=os.ST_RDONLY if p in readonly else 0))
    context = refresh._context(home)
    env = context["environment"]
    assert env["HOME"] == env["TMPDIR"] == str(scratch)
    assert env["CODEX_HOME"] == str(scratch)
    assert context["codex_home"] == str(codex)
    assert live.account_matches(reply(), context) is True
    assert live.account_matches(reply(account="foreign"), context) is False
    for path in list(bound):
        readonly.remove(path)
        with pytest.raises(ValueError):
            refresh._context(home)
        readonly.add(path)
        bound.remove(path)
        with pytest.raises(ValueError):
            refresh._context(home)
        bound.add(path)
    monkeypatch.setenv(quota_owner.MODE, "owner")
    monkeypatch.delenv("CODEX_HOME")
    with pytest.raises(quota_owner.IdentityUnavailable, match="missing"):
        refresh._context(home)
    selected = home / "alternate" / "private"
    selected.mkdir(mode=0o700, parents=True)
    monkeypatch.setenv("CODEX_HOME", str(selected))
    # Even a valid directory must match the unit's actual binding.
    with pytest.raises(refresh.SandboxUnavailable):
        refresh._context(home)
    monkeypatch.setattr(Path, "samefile", lambda target, source: (
        target in bound and source == (selected if target.name == "auth.json" else codex) / target.name))
    mounted = scratch / "auth.json"
    mounted.write_text(json.dumps({"tokens": {"account_id": "other"}}))
    with pytest.raises(quota_owner.IdentityUnavailable, match="account_mismatch"):
        refresh._context(home)
    mounted.write_text(json.dumps({"tokens": {"account_id": "one"}}))
    assert refresh._context(home) == context
    monkeypatch.setenv(quota_owner.MODE, "invalid")
    with pytest.raises(quota_owner.IdentityUnavailable):
        refresh._context(home)
    monkeypatch.delenv(quota_owner.MODE)
    readonly.remove(str(codex))
    with pytest.raises(ValueError):
        refresh._context(home)


@pytest.fixture
def service(owner, monkeypatch):
    # Exercise the production entry point, including its exit code and receipt.
    monkeypatch.setattr(refresh.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=str(owner.home)))
    monkeypatch.setenv("HOME", str(owner.home))
    if os.getuid() == 0:
        pytest.skip("owner user fixture required")

    def run():
        status = refresh.main()
        path = owner.volatile / refresh.RECEIPT
        assert path.stat().st_mode & 0o777 == 0o600
        row = json.loads(path.read_bytes())
        assert set(row) == {"schema", "started_ns", "finished_ns", "outcome", "stage", "reason"}
        assert row["schema"] == 1 and 0 < row["started_ns"] <= row["finished_ns"]
        assert owner.account not in path.read_text()
        return status, row["outcome"], row["stage"], row["reason"]

    return run


def test_zero_exit_alone_does_not_prove_refresh(service, owner, monkeypatch):
    monkeypatch.setattr(refresh, "_ready", lambda: False)
    assert service() == (0, "pressure", "pressure", None)
    owner.rpc.assert_not_called()
    assert display.read(owner.account) is None
    monkeypatch.setattr(refresh, "_ready", lambda: True)
    assert service() == (0, "published", "publication", None)
    assert service() == (0, "fresh", "cache", None)
    owner.rpc.assert_called_once()


@pytest.mark.parametrize("index,stage", enumerate(("release_lock", "probe_lock")))
def test_busy_vs_missing_lock(service, owner, index, stage):
    with owner.locks[index].open() as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert service() == (0, "deferred", stage, "busy")
    owner.locks[index].unlink()
    assert service() == (75, "deferred", stage, "missing")
    assert not owner.locks[index].exists()
    owner.rpc.assert_not_called()


def test_unrelated_publication_and_stale_box_marker_do_not_gate_reader(service, owner):
    state = owner.home / ".local/state"
    marker = state / "gway-box-owner-reservation/active.json"
    marker.parent.mkdir(parents=True)
    marker.write_bytes(b"private sentinel")
    remote = state / "gway-remote/deploy.lock"
    remote.parent.mkdir()
    (state/"maintenance.uncertain").touch()
    with remote.open("w") as held, (state/"maintenance.lock").open("w") as maintenance:
        for stream in (held,maintenance):
            fcntl.flock(stream,fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert service() == (0, "published", "publication", None)
    assert marker.read_bytes() == b"private sentinel"
    owner.rpc.assert_called_once()


def test_account_mismatch_unavailable_then_backoff(service, owner):
    owner.rpc.return_value = reply(account="other")
    assert service() == (75, "unavailable", "quota_authority", "account_mismatch")
    assert service() == (0, "backoff", "retry", None)
    assert display.read(owner.account) is None
    owner.rpc.assert_called_once()


def test_dropped_publication_after_valid_rpc(service, owner, monkeypatch):
    monkeypatch.setattr(display, "publish", lambda *a, **kw: False)
    assert service() == (75, "unavailable", "publication", None)
    assert display.read(owner.account) is None


def test_untrusted_result_and_exception_never_enter_receipt(service, owner, monkeypatch):
    secret = "private-sentinel"
    monkeypatch.setattr(live, "_live_diagnostic", lambda **kw: dict(stage=secret, reason=secret))
    assert service() == (75, "unavailable", "rpc", "unavailable")
    monkeypatch.setattr(refresh, "_context", Mock(side_effect=refresh.SandboxUnavailable(secret)))
    assert service() == (75, "deferred", "sandbox", "unsafe")
    monkeypatch.setattr(refresh, "_context", Mock(side_effect=PermissionError(secret)))
    assert service() == (75, "deferred", "runtime_context", "permission")


def test_no_persistent_fallback_for_unavailable_runtime(service, owner, monkeypatch):
    monkeypatch.setattr(display, "_directory", Mock(side_effect=ValueError("unsafe")))
    assert refresh.main() == 74
    assert not list(owner.volatile.iterdir())
    owner.rpc.assert_not_called()


def test_private_dropin_uses_only_explicit_owner_home(tmp_path):
    from gway_agent_ops import quota_owner as owner_config

    home = tmp_path / "different-owner"
    original = home / ".local/share/gway-agent-ops/codex-home"
    selected = home / "another" / "session"
    for path in (original, selected):
        path.mkdir(mode=0o700, parents=True)
        auth = path / "auth.json"
        auth.touch(mode=0o600)
        auth.write_text(json.dumps({"tokens": {"account_id": "synthetic"}}))
    env = {"CODEX_HOME": str(selected), "NO_IMPORT": "forbidden"}
    rendered = owner_config.dropin(home, env)
    assert f"Environment=CODEX_HOME={selected}\n" in rendered
    assert f"BindReadOnlyPaths={selected}/auth.json:" in rendered
    assert f"{selected}/config.toml" not in rendered
    assert "forbidden" not in rendered and "synthetic" not in rendered
    (home / "alias").symlink_to(selected)
    for value in ("", "relative", str(tmp_path), str(home / "alias"), "/tmp/%t", str(selected) + "\nX"):
        with pytest.raises(ValueError):
            owner_config.dropin(home, {"CODEX_HOME": value})
    selected.chmod(0o755)
    with pytest.raises(ValueError):
        owner_config.dropin(home, env)
    selected.chmod(0o700)
    auth.write_text(json.dumps({"tokens": {"account_id": "another"}}))
    with pytest.raises(owner_config.IdentityUnavailable, match="account_mismatch"):
        owner_config.dropin(home, env)


@pytest.mark.parametrize("plan", ["plus", "pro", "prolite"])
def test_service_renews_across_original_expiry_without_manual_prime(service, owner, monkeypatch, plan):
    start = datetime.now(timezone.utc).replace(microsecond=0)
    clock = [start]

    class ControlledDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    for module in (live, display, refresh):
        monkeypatch.setattr(module, "datetime", ControlledDateTime)
    owner.rpc.return_value = reply(plan)
    publish = Mock(wraps=display.publish)
    monkeypatch.setattr(display, "publish", publish)
    assert display.read(owner.account) is None
    for seconds, expected, calls in (
        (0, "published", 1), (599, "fresh", 1), (600, "published", 2),
        (901, "fresh", 2), (1199, "fresh", 2), (1200, "published", 3),
        (1501, "fresh", 3),
    ):
        clock[0] = start + timedelta(seconds=seconds)
        assert service()[:2] == (0, expected)
        projection = display.read(owner.account)
        observed = datetime.fromisoformat(projection["weekly"]["observed_at"])
        assert observed == start + timedelta(minutes=10 * (calls - 1))
        assert clock[0] < observed + timedelta(minutes=15)
        assert projection["weekly"]["plan"] == plan
        assert projection["five_hour"]["applicable"] is (plan == "plus")
        assert owner.rpc.call_count == publish.call_count == calls
