import json
import os
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from gway_agent_ops import background as b, background_compute as c, external_receipts as e
from gway_agent_ops import mcp_stdio
from test_external_receipts import activation
from test_workspace_parking import managed

TASK = "a" * 32
REPO = "arthexis/example"


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    work = root / "work"
    work.mkdir(mode=0o700)
    script = work / "recipe.py"
    script.write_text(
        "import os, sys, subprocess\nfrom pathlib import Path\n"
        "assert 'GH_TOKEN' not in os.environ\n"
        "subprocess.run(['/usr/bin/cc','input.c','-o',str(Path(sys.argv[1])/'test')],check=True)\n"
        "subprocess.run([str(Path(sys.argv[1])/'test')],check=True)\n"
    )
    (work / "input.c").write_text("int main(void){return 0;}\n")
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    subprocess.run(["git", "-C", str(work), "add", "."], check=True)
    subprocess.run(["git", "-C", str(work), "-c", "user.name=Fixture",
                    "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture"], check=True)
    rev = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
    config = tmp_path / "config" / "background.json"
    config.parent.mkdir(mode=0o700)
    config.write_text(json.dumps({"roots": [str(root)]}))
    config.chmod(0o600)
    monkeypatch.setattr(b, "STATE", tmp_path / "state")
    monkeypatch.setattr(b, "CONFIG", config)
    monkeypatch.setattr(b, "_pressure", lambda *a: None)
    monkeypatch.setitem(b.DEFAULTS, "min_disk_bytes", 1)
    monkeypatch.setattr(c, "cgroup", lambda *a: object())
    monkeypatch.setattr(c, "alone", lambda group: True)
    output = root / "results"
    output.mkdir(mode=0o700)
    target = output / "output"
    recipe = {"schema": 1, "repository": REPO, "workspace": str(work),
              "revision": rev, "script": "recipe.py", "target": str(target),
              "inputs": {name: c.file_hash(work / name) for name in ("recipe.py", "input.c")},
              "policy": dict(b.DEFAULTS)}
    scope = {"schema": 1, "recipes": {"fixture": {
        "workspace": str(work), "output_root": str(output), "policy": {}}}}
    monkeypatch.setattr(c, "approved_file", lambda path: scope if path == c.COMPUTE_POLICY else recipe)
    return recipe, work, target


def start(fixture, **kw):
    recipe, _, target = fixture
    return b.start("compute", "fixture", str(target), sha256=c.digest(recipe),
                   task_id=TASK, **kw)


def raw():
    return b._read(b._task_dir(TASK) / "record.json")


def test_compile_and_exact_receipt(fixture, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "must-not-inherit")
    queued = start(fixture)
    assert queued["state"] == "queued"
    assert start(fixture) == queued
    b.worker(TASK)
    row = b.status(TASK)
    assert row["state"] == "succeeded", row
    assert row["compute_receipt"]["cleanup_verified"]
    assert (fixture[2] / "test").is_file()
    assert start(fixture) == row
    b.worker(TASK)
    assert b.status(TASK) == row
    path = b._task_dir(TASK) / "record.json"
    bad = raw()
    bad["compute_receipt"]["exit_code"] = 1
    b._atomic(path, bad)
    with pytest.raises(b.TaskError, match="compute_receipt_invalid"):
        b.status(TASK)


def test_approval_and_input_revalidation(fixture):
    recipe, work, target = fixture
    with pytest.raises(b.TaskError, match="approval_changed"):
        b.start("compute", "fixture", str(target), sha256="0"*64, task_id=TASK)
    start(fixture)
    (work / "input.c").write_text("changed")
    b.worker(TASK)
    assert b.status(TASK)["error"] == "compute_input_changed"
    assert not target.exists()


def test_cancel_queued_and_resource_denied(fixture, monkeypatch):
    start(fixture)
    b.cancel(TASK)
    b.tick()
    assert b.status(TASK)["state"] == "cancelled"
    assert not fixture[2].exists()


def change_script(fixture, text):
    recipe, work, _ = fixture
    (work / "recipe.py").write_text(text)
    recipe["inputs"]["recipe.py"] = c.file_hash(work / "recipe.py")


def test_nonzero_exit(fixture):
    change_script(fixture, "raise SystemExit(7)\n")
    start(fixture)
    b.worker(TASK)
    assert b.status(TASK)["compute_receipt"]["exit_code"] == 7
    assert b.status(TASK)["state"] == "failed"


def test_deadline(fixture):
    change_script(fixture, "import time; time.sleep(30)\n")
    start(fixture, policy={"deadline_seconds": 2})
    b.worker(TASK)
    assert b.status(TASK)["error"] == "deadline_exceeded"
    assert not fixture[2].exists()


def test_running_cancel(fixture):
    change_script(fixture, "import time; time.sleep(30)\n")
    start(fixture)
    thread = threading.Thread(target=b.worker, args=(TASK,))
    thread.start()
    try:
        end = time.monotonic() + 5
        while b.status(TASK)["state"] != "running" and time.monotonic() < end:
            time.sleep(.02)
        assert b.status(TASK)["state"] == "running"
        b.cancel(TASK)
    finally:
        thread.join(8)
    assert not thread.is_alive()
    assert b.status(TASK)["state"] == "cancelled"
    assert not fixture[2].exists()


def test_resource_denied(fixture, monkeypatch):
    start(fixture)
    monkeypatch.setattr(c, "cgroup", Mock(side_effect=RuntimeError("no cgroup")))
    b.worker(TASK)
    assert b.status(TASK)["state"] == "failed"
    assert not fixture[2].exists()


def test_crash_never_replayed(fixture, monkeypatch):
    start(fixture)
    directory = b._task_dir(TASK)
    row = raw()
    b._save(directory, row, state="running", compute_started=True, launch_attempts=1)
    monkeypatch.setattr(b, "systemd_user_environment", lambda: {})
    launch = Mock(return_value=subprocess.CompletedProcess([], 0, "inactive", ""))
    monkeypatch.setattr(b.subprocess, "run", launch)
    assert b.tick()["reason"] == "compute_execution_unconfirmed"
    assert b.status(TASK)["state"] == "uncertain"
    assert not b.tick()["dispatched"]
    assert launch.call_count == 1
    b.worker(TASK)
    assert b.status(TASK)["state"] == "uncertain"


def test_exact_external_wait(fixture, tmp_path, monkeypatch):
    start(fixture)
    monkeypatch.setattr(e, "enabled", lambda: True)
    token = "b"*32
    watch = "c"*32
    monkeypatch.setenv("GWAY_AGENT_EXTERNAL_AWAIT_CONTEXT", token)
    spec = {"kind": "background", "repository": REPO, "task_id": TASK}
    root = tmp_path / "wait"
    with pytest.raises(ValueError, match="repository_mismatch"):
        e.register(watch, {**spec, "repository": "other/example"}, root=root, token=token)
    e.register(watch, spec, root=root, token=token)
    assert e.observe(watch, root=root) is None
    b.worker(TASK)
    receipt = e.observe(watch, root=root)
    assert receipt["state"] == "succeeded"
    assert receipt["operation"] == "compute"
    assert e.observe(watch, root=root) == receipt
    assert str(fixture[2]) not in str(receipt)


@pytest.mark.parametrize("outcome", ["succeeded", "failed", "cancelled"])
def test_managed_compute_releases_model_until_exact_terminal(fixture, managed, activation, monkeypatch, outcome):
    from test_external_receipts import make_waiting
    from test_quota_resume import ACCOUNT, fresh_probe, queue, worker
    from test_workspace_parking import REF, AT
    from gway_agent_ops import quota_probe as probe, capacity, observation
    if outcome == "failed":
        change_script(fixture, "raise SystemExit(7)\n")
    start(fixture)
    waiting = make_waiting(managed, monkeypatch,
                           {"kind": "background", "repository": REPO, "task_id": TASK})
    root, _, box, _, _ = waiting
    accepted = (root / "accepted.jsonl").read_bytes()
    assert observation.observe(REF, AT, state_dir=root)["state"] == "external_waiting"
    assert capacity.unresolved(root) == []
    assert probe._demand(root) == set()
    fresh_probe(root, box, "c"*64)
    with pytest.raises(ValueError, match="receipt_pending"):
        queue(root)
    if outcome == "cancelled":
        b.cancel(TASK)
    b.worker(TASK)
    assert b.status(TASK)["state"] == outcome
    assert e.sweep(root) == {"observed": 1, "terminal": 1}
    assert e.sweep(root) == {"observed": 0, "terminal": 0}
    assert probe._demand(root) == {ACCOUNT}
    fresh_probe(root, box, "d"*64)
    queue(root)
    assert worker(waiting, turn="12345678-1234-1234-1234-123456789abf")["state"] == "finished"
    assert (root / "accepted.jsonl").read_bytes() == accepted


def test_changed_identity_and_workspace_fence(fixture):
    recipe, _, target = fixture
    start(fixture)
    with pytest.raises(b.TaskError, match="task_identity_conflict"):
        start(fixture, policy={"deadline_seconds": 10})
    other = target.with_name("other")
    recipe["target"] = str(other)
    with pytest.raises(b.TaskError, match="compute_workspace_busy"):
        b.start("compute", "fixture", str(other), sha256=c.digest(recipe), task_id="b"*32)


def test_approval_revoked_before_worker(fixture, monkeypatch):
    start(fixture)
    monkeypatch.setattr(c, "approved_file", Mock(side_effect=FileNotFoundError))
    b.worker(TASK)
    assert b.status(TASK)["state"] == "failed"
    assert not fixture[2].exists()


def test_protected_approval_path_denies_user_writable(tmp_path):
    path = tmp_path / "recipe.json"
    path.write_text("{}")
    path.chmod(0o666)
    with pytest.raises(b.TaskError, match="compute_approval_unsafe"):
        c.approved_file(path)


def test_approval_caps(fixture):
    recipe, _, _ = fixture
    recipe["policy"]["deadline_seconds"] = 60
    with pytest.raises(b.TaskError, match="compute_policy_exceeds_approval"):
        start(fixture)
    assert start(fixture, policy={"deadline_seconds": 30})["state"] == "queued"


def test_mcp_compute_scope_and_contract(fixture):
    recipe, _, target = fixture
    by_name = {tool["name"]: tool for tool in mcp_stdio.TOOLS}
    assert "compute" in by_name["task_start"]["inputSchema"]["properties"]["operation"]["enum"]
    assert by_name["task_start"]["annotations"]["readOnlyHint"] is False
    args = {"operation": "compute", "source": "fixture", "target": str(target),
            "task_id": TASK, "sha256": c.digest(recipe)}
    assert mcp_stdio.call_tool("task_start", args)["state"] == "queued"
    assert mcp_stdio.call_tool("task_status", {"task_id": TASK})["operation"] == "compute"


@pytest.mark.parametrize("field,value", [
    ("task_id", "b"*32), ("compute_repository", "other/example"),
    ("compute_workspace", "f"*64), ("created_at", 1),
])
def test_immutable_identity_corruption_not_executed(fixture, field, value):
    start(fixture)
    path = b._task_dir(TASK) / "record.json"
    row = raw()
    row[field] = value
    b._atomic(path, row)
    with pytest.raises(b.TaskError, match="compute_request_invalid"):
        b.status(TASK)
    with pytest.raises(b.TaskError, match="compute_request_invalid"):
        b.worker(TASK)
    assert b._read(path) == row
    assert not fixture[2].exists()


def test_missing_receipt_never_wakes(fixture, tmp_path, monkeypatch):
    start(fixture)
    monkeypatch.setattr(e, "enabled", lambda: True)
    token, watch = "b"*32, "c"*32
    monkeypatch.setenv("GWAY_AGENT_EXTERNAL_AWAIT_CONTEXT", token)
    root = tmp_path / "wait"
    e.register(watch, {"kind": "background", "repository": REPO, "task_id": TASK},
               root=root, token=token)
    row = raw()
    b._save(b._task_dir(TASK), row, state="succeeded")
    with pytest.raises(b.TaskError, match="compute_receipt_invalid"):
        e.observe(watch, root=root)
    assert e._load(root, watch)["state"] == "pending"


def test_manager_unavailable_no_launch(fixture, monkeypatch):
    start(fixture)
    monkeypatch.setattr(b, "systemd_user_environment", lambda: {})
    launch = Mock(return_value=subprocess.CompletedProcess([], 1, "", "no bus"))
    monkeypatch.setattr(b.subprocess, "run", launch)
    assert b.tick()["reason"] == "compute_manager_unavailable"
    assert raw().get("launch_attempts", 0) == 0
    assert all(call.args[0][0] == "systemctl" for call in launch.call_args_list)


def test_uncertain_wait_fails_immediately(fixture):
    start(fixture)
    c.unknown(b._task_dir(TASK), raw())
    with pytest.raises(b.TaskError, match="compute_execution_unconfirmed"):
        b.wait(TASK)


def test_compute_requires_explicit_identity(fixture):
    recipe, _, target = fixture
    with pytest.raises(b.TaskError, match="compute_task_id_required"):
        b.start("compute", "fixture", str(target), sha256=c.digest(recipe))


def test_nonempty_unit_never_claims_cleanup(fixture, monkeypatch):
    start(fixture)
    monkeypatch.setattr(c, "alone", lambda group: False)
    b.worker(TASK)
    row = b.status(TASK)
    assert row["state"] == "uncertain"
    assert "compute_receipt" not in row
    assert not fixture[2].exists()


def test_compute_scope_preserves_archive_policy(fixture):
    recipe, work, target = fixture
    archive_root = work.parent / "archives"
    archive_root.mkdir(mode=0o700)
    b.CONFIG.write_text(json.dumps({"roots":[str(archive_root)], "policy":{
        "worker_cpu_percent": 40, "worker_memory_bytes": 134217728}}))
    scope = c.approved_file(c.COMPUTE_POLICY)
    scope["recipes"]["fixture"]["policy"] = {"worker_cpu_percent":100,
                                             "worker_memory_bytes":2147483648}
    recipe["policy"].update(scope["recipes"]["fixture"]["policy"])
    before = b._policy()
    row = start(fixture, policy={"worker_cpu_percent":100,"worker_memory_bytes":2147483648})
    assert row["policy"]["worker_memory_bytes"] == 2147483648
    assert b._policy() == before
    with pytest.raises(b.TaskError, match="task_path_not_allowed"):
        b.start("download","https://example.org/input.zip",str(target.with_name("archive")))
    with pytest.raises(b.TaskError, match="task_policy_exceeds_owner_limit"):
        b.start("download","https://example.org/input.zip",str(archive_root/"output"),
                policy={"worker_memory_bytes":2147483648})
    assert b.start("download","https://example.org/input.zip",
                   str(archive_root/"output"))["policy"]["worker_cpu_percent"] == 40


def test_missing_compute_policy_does_not_disable_archives(fixture, monkeypatch):
    _, work, target = fixture
    monkeypatch.setattr(c,"approved_file",Mock(side_effect=FileNotFoundError))
    with pytest.raises(b.TaskError,match="compute_policy_not_configured"):
        start(fixture)
    assert b.start("download","https://example.org/input.zip",str(target))["state"] == "queued"


def test_compute_exact_workspace_and_output(fixture):
    recipe, work, target = fixture
    donor = work.parent / "private-donor"
    donor.mkdir(mode=0o700)
    recipe["workspace"] = str(donor)
    with pytest.raises(b.TaskError,match="compute_workspace_not_authorized"):
        start(fixture)
    recipe["workspace"] = str(work)
    subdir = target.parent / "nested"
    subdir.mkdir(mode=0o700)
    recipe["target"] = str(subdir / "output")
    with pytest.raises(b.TaskError,match="compute_output_not_authorized"):
        b.start("compute","fixture",recipe["target"],task_id=TASK,sha256=c.digest(recipe))
    recipe["target"] = str(target)
    scope = c.approved_file(c.COMPUTE_POLICY)
    scope["recipes"]["fixture"]["output_root"] = str(work.parent)
    with pytest.raises(b.TaskError,match="compute_scope_overlap"):
        start(fixture)


def test_revoked_compute_scope_never_dispatched(fixture, monkeypatch):
    start(fixture)
    c.approved_file(c.COMPUTE_POLICY)["recipes"].clear()
    monkeypatch.setattr(b,"systemd_user_environment",lambda:{})
    run=Mock(return_value=subprocess.CompletedProcess([],0,"inactive",""))
    monkeypatch.setattr(b.subprocess,"run",run)
    result=b.tick()
    assert result["reason"]=="compute_authorization_failed"
    assert b.status(TASK)["error"]=="compute_recipe_not_authorized"
    assert run.call_count==1


def test_compute_limits_cannot_exceed_scope(fixture):
    recipe, _, _ = fixture
    scope=c.approved_file(c.COMPUTE_POLICY)
    scope["recipes"]["fixture"]["policy"]={"worker_memory_bytes":134217728}
    recipe["policy"]["worker_memory_bytes"]=2147483648
    with pytest.raises(b.TaskError,match="task_policy_exceeds_owner_limit"):
        start(fixture,policy={"worker_memory_bytes":2147483648})


def test_compute_policy_preserves_implicit_archive_defaults(fixture, monkeypatch):
    recipe, work, target = fixture
    b.CONFIG.unlink()
    before=b._policy()
    assert before[0] is None
    monkeypatch.setattr(b,"_workspace_for",lambda path:None)
    monkeypatch.setattr(b,"DOWNLOAD_ROOT",work.parent/"downloads")
    scope=c.approved_file(c.COMPUTE_POLICY)
    scope["recipes"]["fixture"]["policy"]={"worker_memory_bytes":2147483648}
    recipe["policy"]["worker_memory_bytes"]=2147483648
    assert start(fixture)["policy"]["worker_memory_bytes"]==2147483648
    assert b._policy()==before
    with pytest.raises(b.TaskError,match="task_path_not_allowed"):
        b.start("download","https://example.org/input.zip",str(target.with_name("archive")))
    assert b.start("download","https://example.org/input.zip",
                   str(b.DOWNLOAD_ROOT/"output"))["policy"]["worker_memory_bytes"]==before[2]["worker_memory_bytes"]


def test_running_authorization_revocation(fixture):
    change_script(fixture,"import time; time.sleep(30)\n")
    start(fixture)
    scope=c.approved_file(c.COMPUTE_POLICY)
    thread=threading.Thread(target=b.worker,args=(TASK,))
    thread.start()
    try:
        end=time.monotonic()+5
        while b.status(TASK)["state"]!="running" and time.monotonic()<end:
            time.sleep(.02)
        assert b.status(TASK)["state"]=="running"
        scope["recipes"].clear()
    finally:
        thread.join(10)
    assert not thread.is_alive()
    row=b.status(TASK)
    assert row["state"]=="failed"
    assert row["error"]=="compute_authorization_revoked"
    assert row["compute_receipt"]["cleanup_verified"]
    assert not fixture[2].exists()
