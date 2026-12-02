import hashlib
import io
import json
import os
from pathlib import Path
import tarfile
import zipfile

import pytest

from gway_agent_ops import background as b
from gway_agent_ops import background_archive as native
from gway_agent_ops import mcp_stdio


@pytest.fixture
def setup(tmp_path, monkeypatch):
    state, config, output = tmp_path / "state", tmp_path / "config.json", tmp_path / "output"
    output.mkdir(mode=0o700)
    config.write_text(json.dumps({"roots": [str(output)], "hosts": ["example.org"], "remote_enabled": False}))
    config.chmod(0o600)
    monkeypatch.setattr(b, "STATE", state)
    monkeypatch.setattr(b, "CONFIG", config)
    monkeypatch.setattr(b, "_pressure", lambda *args: None)
    # Tests never require the real host's disk reserve, network or systemd.
    monkeypatch.setitem(b.DEFAULTS, "min_disk_bytes", 1)
    return output, config


def zip_fixture(path, names=("one.txt", "nested/two.txt")):
    with zipfile.ZipFile(path, "w") as archive:
        for name in names:
            archive.writestr(name, b"hello")
    return path


def start_extract(output, archive, **kwargs):
    return b.start("extract", str(archive), str(output / "result"), **kwargs)


def test_extract_idempotent_and_terminal_receipt(setup):
    output, _ = setup
    archive = zip_fixture(output / "a.zip")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    task = start_extract(output, archive, sha256=digest, task_id="a"*32)
    assert task["state"] == "queued" and "source" not in task
    assert start_extract(output, archive, sha256=digest, task_id="a"*32) == task
    with pytest.raises(b.TaskError, match="task_target_busy"):
        start_extract(output, archive)
    b.worker(task["task_id"])
    receipt = b.status(task["task_id"])
    assert receipt["state"] == "succeeded"
    assert receipt["archive_sha256"] == digest and receipt["files_done"] == 2
    assert (output / "result/nested/two.txt").read_bytes() == b"hello"
    assert start_extract(output, archive, sha256=digest, task_id="a"*32) == receipt
    b.worker(task["task_id"])
    assert b.status(task["task_id"]) == receipt


@pytest.mark.parametrize("name", ["../escape", "/etc/escape", "a/../../escape", "a\\escape"])
def test_unsafe_archive_never_published(setup, name):
    output, _ = setup
    task = start_extract(output, zip_fixture(output / "a.zip", (name,)))
    b.worker(task["task_id"])
    assert b.status(task["task_id"])["state"] == "failed"
    assert not (output / "result").exists()


def test_wrong_hash_and_cancel(setup):
    output, _ = setup
    archive = zip_fixture(output / "a.zip")
    task = start_extract(output, archive, sha256="0"*64)
    b.worker(task["task_id"])
    assert b.status(task["task_id"])["error"] == "sha256_mismatch"
    task = start_extract(output, archive)
    b.cancel(task["task_id"])
    b.worker(task["task_id"])
    assert b.status(task["task_id"])["state"] == "cancelled"
    assert not (output / "result").exists()


def test_owner_caps_and_scope(setup):
    output, config = setup
    archive = zip_fixture(output / "a.zip")
    with pytest.raises(b.TaskError, match="exceeds_owner_limit"):
        start_extract(output, archive, policy={"bytes_per_second": 2_000_000})
    with pytest.raises(b.TaskError, match="remote_background_disabled"):
        mcp_stdio.call_tool("task_start", {"operation": "extract", "source": str(archive),
                           "target": str(output / "result"), "task_id": "b"*32})
    data = json.loads(config.read_text())
    data["remote_enabled"] = True
    config.write_text(json.dumps(data))
    task = mcp_stdio.call_tool("task_start", {"operation": "extract", "source": str(archive),
                             "target": str(output / "result"), "task_id": "b"*32})
    assert task["task_id"] == "b"*32
    by_name = {row["name"]: row for row in mcp_stdio.TOOLS}
    assert by_name["task_start"]["annotations"]["readOnlyHint"] is False
    assert by_name["task_cancel"]["annotations"]["readOnlyHint"] is False
    assert by_name["task_status"]["annotations"]["readOnlyHint"] is True


def test_reject_remote_addresses_and_query(setup, monkeypatch):
    output, _ = setup
    for url in ("http://example.org/a", "https://example.org/a?token=secret",
                "https://other.example/a", "https://user@example.org/a"):
        with pytest.raises(b.TaskError, match="download_source_not_allowed"):
            b.start("download", url, str(output / "result"))
    monkeypatch.setattr(b.socket, "getaddrinfo", lambda *a, **kw: [(0,0,0,"",("127.0.0.1",443))])
    with pytest.raises(b.TaskError, match="download_address_not_allowed"):
        b._public_ips("example.org")


def test_native_tar_and_reject_links(setup):
    if not native.C.util.find_library("archive"):
        pytest.skip("native libarchive not available")
    output, _ = setup
    source = output / "a.tar"
    with tarfile.open(source, "w") as archive:
        entry = tarfile.TarInfo("nested/one")
        entry.size = 5
        archive.addfile(entry, io.BytesIO(b"hello"))
    task = start_extract(output, source)
    b.worker(task["task_id"])
    assert b.status(task["task_id"])["state"] == "succeeded"
    assert (output / "result/nested/one").read_bytes() == b"hello"
    with tarfile.open(source, "w") as archive:
        entry = tarfile.TarInfo("link")
        entry.type = tarfile.SYMTYPE
        entry.linkname = "/etc/passwd"
        archive.addfile(entry)
    task = b.start("extract", str(source), str(output / "bad"))
    b.worker(task["task_id"])
    assert b.status(task["task_id"])["error"] == "unsafe_archive_entry"
    assert not (output / "bad").exists()


def test_scheduler_uses_stable_unit_without_holding_worker_lock(setup, monkeypatch):
    output, _ = setup
    task = start_extract(output, zip_fixture(output / "a.zip"))
    monkeypatch.setattr(b, "systemd_user_environment", lambda: {})
    def launch(cmd, **kwargs):
        if cmd[0] == "systemctl":
            return type("Process", (), {"returncode": 1, "stdout": ""})()
        assert "--unit=gway-background-" + task["task_id"] in cmd
        assert "--property=CPUQuota=75%" in cmd
        assert "--property=MemoryMax=536870912" in cmd
        with b._lock(b.STATE / "worker.lock", nonblocking=True):
            pass
        return type("Process", (), {"returncode": 0})()
    monkeypatch.setattr(b.subprocess, "run", launch)
    assert b.tick()["dispatched"]


def test_partial_download_resumes_verified_range(setup, monkeypatch):
    output, _ = setup
    data = b"abcdef"
    requests = []
    class Response:
        def __init__(self, status, headers, content):
            self.status, self.headers, self.content = status, headers, content
        def getheader(self, key, default=None):
            return self.headers.get(key, default)
        def read(self, size):
            chunk, self.content = self.content[:size], self.content[size:]
            return chunk
    responses = iter([
        Response(200, {"Content-Length": "6", "ETag": '"stable"'}, b"abc"),
        Response(206, {"Content-Range": "bytes 3-5/6", "ETag": '"stable"'}, b"def"),
    ])
    class Connection:
        def __init__(self, *args, **kwargs):
            pass
        def request(self, method, path, headers):
            requests.append(headers)
        def getresponse(self):
            return next(responses)
        def close(self):
            pass
    monkeypatch.setattr(b, "_PinnedHTTPS", Connection)
    task = b.start("download", "https://example.org/archive", str(output / "result"),
                   extract=False, sha256=hashlib.sha256(data).hexdigest())
    task_id = task["task_id"]
    b.worker(task_id)
    assert b.status(task_id)["state"] == "retry_backoff"
    directory = b._task_dir(task_id)
    record = b._read(directory / "record.json")
    b._save(directory, record, retry_at=0)
    b.worker(task_id)
    assert b.status(task_id)["state"] == "succeeded"
    assert requests[1]["Range"] == "bytes=3-"
    assert requests[1]["If-Range"] == '"stable"'
    assert (output / "result").read_bytes() == data


def test_zero_configuration_uses_private_data_and_managed_workspaces(setup, monkeypatch):
    output, config = setup
    from gway_agent_ops import environment, continuation
    config.unlink()
    runtime = config.with_name("runtime.env")
    runtime.write_text("GWAY_AGENT_WORKSPACE_ROOT=" + str(output) + "\n")
    runtime.chmod(0o600)
    monkeypatch.setattr(environment, "CONFIGURATION", runtime)
    monkeypatch.setenv("GWAY_AGENT_WORKSPACE_ROOT", str(output.parent))
    roots, hosts, limits = b._policy()
    assert roots == [str(b.STATE.parent / "background-data"), str(output)]
    assert hosts is None and limits == b.DEFAULTS
    assert continuation.enabled()
    b.require_remote_enabled()
    archive = zip_fixture(output / "default.zip")
    task = mcp_stdio.call_tool("task_start", {
        "operation": "extract", "source": str(archive),
        "target": str(output / "result"), "task_id": "d"*32})
    b.worker(task["task_id"])
    assert b.status(task["task_id"])["state"] == "succeeded"
    assert (output / "result/one.txt").read_bytes() == b"hello"
    assert b._url("https://unlisted.example/archive.zip", hosts).hostname == "unlisted.example"
    with pytest.raises(b.TaskError, match="task_path_not_allowed"):
        b.start("download", "https://example.org/a", str(output.parent / "outside"))
    for url in ("http://example.org/a", "https://example.org:444/a",
                "https://example.org/a?token=x", "https://user@example.org/a"):
        with pytest.raises(b.TaskError, match="download_source_not_allowed"):
            b._url(url, hosts)
    for ip in ("127.0.0.1", "192.168.1.1", "169.254.169.254", "224.0.0.1"):
        monkeypatch.setattr(b.socket, "getaddrinfo", lambda *a, **kw: [(0,0,0,"",(ip,443))])
        with pytest.raises(b.TaskError, match="download_address_not_allowed"):
            b._public_ips("unlisted.example")
    assert b.tick() == {"enabled": True, "dispatched": False}
    with pytest.raises(ValueError, match="invalid_arguments"):
        mcp_stdio.call_tool("task_start", {"operation": "extract", "source": str(archive),
                           "target": str(output / "other"), "task_id": None})


def test_explicit_owner_restrictions_preserved(setup):
    output, config = setup
    from gway_agent_ops import continuation
    config.write_text(json.dumps({"roots": [str(output)], "hosts": [],
                                  "remote_enabled": False, "continuations_enabled": False}))
    assert not continuation.enabled()
    with pytest.raises(b.TaskError, match="remote_background_disabled"):
        b.require_remote_enabled()
    with pytest.raises(b.TaskError, match="download_source_not_allowed"):
        b.start("download", "https://example.org/a", str(output / "result"))
    config.chmod(0o644)
    with pytest.raises(b.TaskError, match="unsafe_task_file"):
        b._policy()
