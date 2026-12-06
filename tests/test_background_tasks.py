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
    state, config, output = tmp_path / "state", tmp_path / "config" / "background.json", tmp_path / "output"
    output.mkdir(mode=0o700)
    config.parent.mkdir(mode=0o700)
    config.write_text(json.dumps({"roots": [str(output)], "hosts": ["example.org"]}))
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
    data = json.loads(config.read_text())
    data["remote_enabled"] = False
    config.write_text(json.dumps(data))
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


def test_zero_config_cli_mcp_and_tick(setup, monkeypatch, capsys):
    from gway_agent_ops.background_cli import add_arguments, run
    from gway_agent_ops import continuation as c
    import argparse
    output, config = setup
    config.unlink()
    root = output / "downloads"
    monkeypatch.setattr(b, "DOWNLOAD_ROOT", root)
    assert b.tick() == {"enabled": True, "dispatched": False}
    assert c.enabled()
    assert not root.exists() and not b.STATE.exists()
    parser = argparse.ArgumentParser()
    add_arguments(parser)
    args = parser.parse_args(["download", "https://cdn.example.net/a.zip",
                              "--target", str(root / "download"), "--json"])
    assert run(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["data"]["state"] == "queued"
    assert root.stat().st_mode & 0o777 == 0o700
    archive = zip_fixture(root / "input.zip")
    task = mcp_stdio.call_tool("task_start", dict(operation="extract", source=str(archive),
        target=str(root / "extracted"), task_id="e"*32))
    assert task["state"] == "queued"
    assert mcp_stdio.call_tool("task_status", {"task_id": "e"*32})["state"] == "queued"
    b.worker("e"*32)
    assert b.status("e"*32)["state"] == "succeeded"
    assert (root / "extracted/one.txt").read_bytes() == b"hello"
    assert not config.exists()
    with pytest.raises(ValueError, match="invalid_arguments"):
        mcp_stdio.call_tool("task_start", dict(operation="extract", source=str(archive),
            target=str(root / "another"), task_id=None))
    mcp_stdio.call_tool("task_cancel", {"task_id": result["data"]["task_id"]})
    assert b.tick()["dispatched"] is False


def test_workspace_from_protected_runtime_not_ambient(setup, monkeypatch, tmp_path):
    from gway_agent_ops import environment
    import subprocess
    output, config = setup
    config.unlink()
    monkeypatch.setattr(b, "DOWNLOAD_ROOT", output / "downloads")
    workspace = tmp_path / "workspaces"
    repo = workspace / "arthexis" / "aeon-score"
    repo.mkdir(parents=True, mode=0o700)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                    "https://github.com/arthexis/aeon-score.git"], check=True)
    runtime = tmp_path / "runtime.env"
    runtime.write_text("GWAY_AGENT_WORKSPACE_ROOT=" + str(workspace) + "\n")
    runtime.chmod(0o600)
    monkeypatch.setattr(environment, "CONFIGURATION", runtime)
    monkeypatch.setenv("GWAY_AGENT_WORKSPACE_ROOT", str(output))
    archive = zip_fixture(repo / "input.zip")
    monkeypatch.chdir(repo)
    job = b.start("extract", "input.zip", "instruments")
    b.worker(job["task_id"])
    assert b.status(job["task_id"])["state"] == "succeeded"
    for unsafe in (output / "unapproved", repo / ".git" / "malicious",
                   workspace / "arthexis" / "not-a-checkout" / "bad"):
        with pytest.raises((b.TaskError, OSError)):
            b.start("download", "https://example.org/a.zip", str(unsafe))
    exposed = repo / "shared"
    exposed.mkdir(mode=0o777)
    exposed.chmod(0o777)
    with pytest.raises(b.TaskError, match="unsafe_task_path"):
        b.start("download", "https://example.org/a.zip", str(exposed / "bad"))
    link = repo / "escape"
    link.symlink_to(output, target_is_directory=True)
    with pytest.raises(b.TaskError, match="unsafe_task_path"):
        b.start("download", "https://example.org/a.zip", str(link / "bad"))
    runtime.chmod(0o644)
    with pytest.raises(ValueError):
        b.start("download", "https://example.org/a.zip", str(repo / "rejected"))


@pytest.mark.parametrize("address", ["127.0.0.1", "10.1.2.3", "169.254.169.254",
    "100.64.0.1", "224.0.0.1", "::1", "::ffff:127.0.0.1", "ff02::1",
    "64:ff9b::a00:1", "fe80::1"])
def test_zero_config_public_https_denies_nonpublic_resolution(monkeypatch, address):
    monkeypatch.setattr(b.socket, "getaddrinfo", lambda *a, **kw: [
        (0,0,0,"",("8.8.8.8",443)), (0,0,0,"",(address,443))])
    with pytest.raises(b.TaskError, match="download_address_not_allowed"):
        b._public_ips("public.example")


def test_zero_config_url_and_optional_restrictions(setup, monkeypatch):
    from gway_agent_ops import continuation as c
    output, config = setup
    config.unlink()
    monkeypatch.setattr(b, "DOWNLOAD_ROOT", output / "downloads")
    assert b._url("https://cdn.example.net/archive.zip", None).hostname == "cdn.example.net"
    for source in ("https://127.0.0.1/a", "https://[::1]/a", "https://localhost/a",
                   "https://host.local/a", "https://user@example.org/a",
                   "http://example.org/a", "https://example.org:8443/a"):
        with pytest.raises(b.TaskError):
            b._url(source, None)
    config.write_text(json.dumps({"hosts": [], "remote_enabled": False, "continuations_enabled": False}))
    config.chmod(0o600)
    assert not c.enabled()
    with pytest.raises(b.TaskError, match="remote_background_disabled"):
        b.require_remote_enabled()
    with pytest.raises(b.TaskError, match="download_source_not_allowed"):
        b.start("download", "https://example.org/a", str(b.DOWNLOAD_ROOT / "bad"))
    config.chmod(0o644)
    with pytest.raises(b.TaskError, match="unsafe_task_file"):
        b._policy()


def test_unmanaged_yield_does_not_queue(setup, monkeypatch, capsys):
    import argparse
    from gway_agent_ops.background_cli import add_arguments, run
    output, config = setup
    config.unlink()
    monkeypatch.setattr(b, "DOWNLOAD_ROOT", output / "downloads")
    monkeypatch.delenv("GWAY_AGENT_YIELD_CONTEXT", raising=False)
    parser = argparse.ArgumentParser()
    add_arguments(parser)
    args = parser.parse_args(["download", "https://cdn.example.net/a.zip", "--target",
                              str(b.DOWNLOAD_ROOT / "bad"), "--yield", "--json"])
    assert run(args) == 1
    assert "managed_yield_context_required" in capsys.readouterr().out
    assert not b.STATE.exists()


def test_status_missing_state_or_task_does_not_create_directories(setup):
    task_id = "c" * 32
    with pytest.raises(b.TaskError, match="invalid_task_id"):
        b.status("../invalid")
    assert not b.STATE.exists()
    with pytest.raises(b.TaskError, match="task_not_found"):
        b.status(task_id)
    assert not b.STATE.exists()
    b.STATE.mkdir(mode=0o700)
    with pytest.raises(b.TaskError, match="task_not_found"):
        b.status(task_id)
    assert list(b.STATE.iterdir()) == []


def test_status_rejects_existing_symlinks_and_insecure_modes(setup, tmp_path):
    target = tmp_path / "outside"
    target.mkdir(mode=0o700)
    task_id = "c" * 32
    b.STATE.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="not a regular directory"):
        b.status(task_id)
    b.STATE.unlink()
    b.STATE.mkdir(mode=0o700)
    task = b.STATE / task_id
    task.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="not a regular directory"):
        b.status(task_id)
    task.unlink()
    task.mkdir(mode=0o755)
    with pytest.raises(PermissionError, match="owned and private"):
        b.status(task_id)
    assert list(target.iterdir()) == []


def test_status_preserves_existing_receipt_projection_without_mkdir(setup, monkeypatch):
    task_id = "c" * 32
    task = b.STATE / task_id
    b.STATE.mkdir(mode=0o700)
    task.mkdir(mode=0o700)
    receipt = {"task_id": task_id, "state": "succeeded", "target": "/synthetic/target"}
    record = task / "record.json"
    record.write_text(json.dumps({**receipt, "source": "synthetic", "digest": "synthetic"}))
    record.chmod(0o600)
    def unexpected(*args, **kwargs):
        pytest.fail("status attempted to create a directory")
    monkeypatch.setattr(Path, "mkdir", unexpected)
    assert b.status(task_id) == receipt
