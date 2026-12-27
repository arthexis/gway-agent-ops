from datetime import datetime, timedelta, timezone
from pathlib import Path

from gway_agent_ops import pickup_runtime as runtime, pickup_store as store
from gway_agent_ops.pickup_budget import parse_limits

REF = "arthexis/gway-agent-ops#126"
NOW = datetime(2026, 11, 27, 8, 0, tzinfo=timezone.utc)
CONFIG = {"schema":1, "node":"gway-001","mode":"canary",
          "cutover": (NOW-timedelta(minutes=10)).isoformat(),
          "issue":REF,"generation":"12"}


def make_fixture(tmp_path):
    labels = ["gway-001"]
    events = [{"id":12,"event":"labeled","label":{"name":"gway-001"},
               "actor":{"login":"arthexis","id":780437},"created_at":(NOW-timedelta(minutes=1)).isoformat()}]
    def resolve(ref):
        return {"state":"open","creator":"arthexis","creator_id":780437,"labels":labels[:]}
    quota = {"rateLimits": {"planType": "plus",
        "primary":{"usedPercent":100,"windowDurationMins":300,"resetsAt":NOW.timestamp()+3600},
        "secondary":{"usedPercent":30,"windowDurationMins":10080,"resetsAt":NOW.timestamp()+86400}}}
    calls = []
    def submit(ref,at,**kwargs):
        reason = kwargs["pickup_preflight"](resolve(ref),Path("/unused"))
        if reason is None:
            calls.append(at)
        return {"state": reason or "requested"}
    args = {"path":tmp_path/"private"/"tasks.sqlite3",
            "config_reader":lambda:CONFIG,"candidate_reader":lambda node:[REF],
            "resolver":resolve,"events_reader":lambda ref:events[:],
            "budget_reader":lambda:parse_limits(quota,observed=NOW),
            "submitter":submit,"observer":lambda *args:{"state":"unknown"},
            "workspace_check":lambda ref:True,"maintenance_check":lambda:False,
            "overlap_check":lambda *args:None,"clock":lambda:NOW}
    return args,labels,events,quota,calls


def test_disabled_is_noop(tmp_path):
    args,_,_,_,calls = make_fixture(tmp_path)
    args["config_reader"] = lambda:None
    assert runtime.tick(**args)["mode"] == "disabled"
    assert not calls and not args["path"].exists()


def test_defers_then_dispatches_once_after_reset(tmp_path):
    args,labels,events,quota,calls = make_fixture(tmp_path)
    assert runtime.tick(**args)["state"] == "budget_exhausted"
    row = store.snapshot(path=args["path"])[0]
    assert row["state"] == "deferred" and not calls
    quota["rateLimits"]["primary"]["usedPercent"] = 0
    assert runtime.tick(**args)["state"] == "requested"
    assert calls == [row["dispatch_at"]]
    assert runtime.tick(**args)["state"] == "requested"
    assert len(calls) == 1
    args["observer"] = lambda ref,at:{"issue":ref,"at":at,"state":"finished",
        "source":runtime.SOURCE,"trigger":runtime.TRIGGER,"delivery_confirmed":True}
    assert runtime.tick(**args)["state"] == "terminal"
    assert len(calls) == 1


def test_hold_and_foreign_history_never_submit(tmp_path):
    args,labels,events,quota,calls = make_fixture(tmp_path)
    labels.append("on-hold")
    assert runtime.tick(**args)["state"] == "on_hold"
    labels.pop()
    events.append({"id":9,"event":"unlabeled","label":{"name":"gway-004"}})
    assert runtime.tick(**args)["state"] == "cross_node_reconciliation_required"
    assert not calls


def test_manual_overlap_does_not_dispatch(tmp_path):
    args,labels,events,quota,calls = make_fixture(tmp_path)
    quota["rateLimits"]["primary"]["usedPercent"] = 0
    args["overlap_check"] = lambda *args:"already_handled"
    assert runtime.tick(**args)["state"] == "handled"
    assert not calls


def test_preflight_hold_after_claim_is_definitive(tmp_path):
    args,labels,events,quota,calls = make_fixture(tmp_path)
    quota["rateLimits"]["primary"]["usedPercent"] = 0
    original = args["submitter"]
    def submit(*a,**kw):
        labels.append("on-hold")
        return original(*a,**kw)
    args["submitter"] = submit
    assert runtime.tick(**args)["state"] == "deferred"
    assert not calls


def test_general_activation_requires_independent_canary_receipt(tmp_path):
    args,labels,events,quota,calls = make_fixture(tmp_path)
    args["config_reader"] = lambda: {**CONFIG,"mode":"enabled",
                                     "canary_issue":REF,"canary_generation":"12"}
    assert runtime.tick(**args)["state"] == "canary_not_accepted"
    assert not calls


def test_fair_scan_cursor(tmp_path):
    args,_,_,_,_ = make_fixture(tmp_path)
    refs = ["arthexis/a#1","arthexis/b#2","arthexis/c#3"]
    assert [store.next_candidate("gway-001",refs,path=args["path"]) for _ in range(4)] == [
        refs[0],refs[1],refs[2],refs[0]]


def test_partial_plus_defers_until_verified_pro(tmp_path):
    args, _, _, quota, calls = make_fixture(tmp_path)
    quota["rateLimits"]["primary"] = None
    assert runtime.tick(**args)["state"] == "budget_unknown"
    assert not calls
    quota["rateLimits"]["planType"] = "pro"
    assert runtime.tick(**args)["state"] == "requested"
    assert len(calls) == 1


def test_preflight_defers_when_new_read_loses_authority(tmp_path):
    args, _, _, quota, calls = make_fixture(tmp_path)
    quota["rateLimits"].update(planType="pro", primary=None)
    reads = iter([args["budget_reader"](), {}])
    args["budget_reader"] = lambda: next(reads)
    assert runtime.tick(**args)["state"] == "deferred"
    assert not calls

def test_only_agentops_publication_pauses_pickup(tmp_path,monkeypatch):
    import fcntl
    monkeypatch.setattr(Path,"home",lambda:tmp_path)
    other=tmp_path/".local/state/maintenance.lock"
    release=tmp_path/".local/share/gway-agent-ops/.deploy.lock"
    for path in (other,release):
        path.parent.mkdir(parents=True)
        path.touch(mode=0o600)
    with other.open() as unrelated, release.open() as own:
        fcntl.flock(unrelated,fcntl.LOCK_EX)
        assert not runtime._maintenance()
        fcntl.flock(own,fcntl.LOCK_EX)
        assert runtime._maintenance()


def test_hold_during_first_quota_read_never_claims_then_resumes(tmp_path):
    args, labels, _, quota, calls = make_fixture(tmp_path)
    quota["rateLimits"]["primary"]["usedPercent"] = 0
    read = args["budget_reader"]

    def hold():
        labels.append("ON-HOLD")
        return read()

    args["budget_reader"] = hold
    assert runtime.tick(**args)["state"] == "on_hold"
    assert not args["path"].exists() and not calls
    labels.pop()
    args["budget_reader"] = read
    assert runtime.tick(**args)["processed"] == 1
    assert runtime.tick(**args)["processed"] == 0
    assert len(calls) == 1


def test_reassignment_during_final_quota_read_never_launches(tmp_path):
    args, labels, _, quota, calls = make_fixture(tmp_path)
    quota["rateLimits"]["primary"]["usedPercent"] = 0
    read = args["budget_reader"]
    observed = []

    def move():
        observed.append(True)
        if len(observed) == 2:
            labels[:] = ["gway-004"]
        return read()

    args["budget_reader"] = move
    assert runtime.tick(**args)["processed"] == 0
    assert len(observed) == 2 and not calls


def test_permission_change_and_wrong_author_fail_before_claim(tmp_path):
    args, _, events, quota, calls = make_fixture(tmp_path)
    quota["rateLimits"]["primary"]["usedPercent"] = 0
    resolve = args["resolver"]
    args["resolver"] = lambda ref: dict(resolve(ref), creator_id=780437.0)
    assert runtime.tick(**args)["state"] == "untrusted_issue"
    args["resolver"] = resolve
    events[0]["actor"]["type"] = "Bot"
    assert runtime.tick(**args)["state"] == "unauthorized_assignment"
    events[0]["actor"]["type"] = "User"

    def revoke(ref):
        events[0]["actor"]["id"] = 123
        return True

    args["workspace_check"] = revoke
    assert runtime.tick(**args)["state"] == "assignment_changed"
    assert not calls and not args["path"].exists()


def test_task_overlap_uses_current_ledger_not_old_dispatch(tmp_path):
    from gway_agent_ops.task_ledger import TaskLedger
    path = tmp_path / "private" / "tasks.sqlite3"
    with TaskLedger(path) as ledger:
        ledger.db.execute("INSERT INTO tasks(issue,state,created_at,updated_at) VALUES(?, 'running', ?, ?)",
                          (REF, NOW.isoformat(), NOW.isoformat()))
    root = tmp_path / "dispatch"
    root.mkdir()
    (root / "accepted.jsonl").write_text('{"issue":"'+REF+'","at":"2026-11-27T08:00:00Z"}\n')
    assert runtime._overlap(REF, NOW, root, path) == "explicit_approval"
    with TaskLedger(path) as ledger:
        ledger.db.execute("UPDATE tasks SET state='finished'")
    assert runtime._overlap(REF, NOW, root, path) is None


def test_pickup_submission_never_falls_back_to_a_remote_claim(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from gway_agent_ops import coordination, nonblocking, stale_recovery
    args, _, _, quota, calls = make_fixture(tmp_path)
    quota["rateLimits"]["primary"]["usedPercent"] = 0
    root = tmp_path / "dispatch"
    forbidden = Mock(side_effect=AssertionError("legacy coordination or launch"))
    monkeypatch.setattr(stale_recovery, "reconcile_pending", forbidden)
    monkeypatch.setattr(stale_recovery, "reconcile_orphan_grants", forbidden)
    monkeypatch.setattr(coordination, "reserve_submission", forbidden)
    monkeypatch.setattr(coordination, "configured", lambda root: None)
    monkeypatch.setattr(nonblocking, "_launch_prerequisites", lambda: "/fixture/agent")
    monkeypatch.setattr(nonblocking, "resolve", args["resolver"])
    args["overlap_check"] = runtime._overlap
    args["submitter"] = lambda ref, at, **kw: nonblocking.submit(
        ref, at, state_dir=root, runner=forbidden, **kw)
    result = runtime.tick(**args)
    assert result["state"] == "deferred" and result["reason"] == "busy"
    assert not calls and not list((root / "requests").glob("*.json"))
    forbidden.assert_not_called()
