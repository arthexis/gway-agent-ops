"""Owner-scoped deterministic background work. No model calls or shell commands.

Linux user-systemd runs a pinned worker; scheduler reconciles abandoned workers.
State, partial downloads and staging are private. Remote and local requests use
the same built-in filesystem and public HTTPS policy, with optional owner restrictions.
"""
from __future__ import annotations

import contextlib
import ctypes
import fcntl
import hashlib
import heapq
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import ssl
import stat
import struct
import subprocess
import sys
import time
import uuid
import zipfile
import zlib
from urllib.parse import urlsplit

from .dispatch import _private_directory
from .runtime import systemd_user_environment
from .slow_mode import resource_properties
from .task_list_contract import TASK_LIST_CURSOR, TASK_LIST_DEFAULT_PAGE, TASK_LIST_MAX

STATE = Path.home() / ".local/share/gway-agent-ops/background"
CONFIG = Path.home() / ".config/gway-agent-ops/background.json"
DOWNLOAD_ROOT = Path.home() / ".local/share/gway-agent-downloads"
TERMINAL = {"succeeded", "failed", "cancelled"}
ID = re.compile(r"[0-9a-f]{32}\Z")
SHA = re.compile(r"[0-9a-f]{64}\Z")
DEFAULTS = {
    "bytes_per_second": 1_000_000, "max_load": 3.0,
    "max_iowait": 15.0, "min_ram_bytes": 768 * 2**20,
    "min_disk_bytes": 8 * 2**30, "max_archive_bytes": 16 * 2**30,
    "max_output_bytes": 32 * 2**30, "max_files": 100_000,
    "max_ratio": 1000, "deadline_seconds": 24 * 3600,
    "worker_memory_bytes": 512 * 2**20, "worker_cpu_percent": 75,
}
MINIMUM = {"min_ram_bytes", "min_disk_bytes"}
CHUNK = 256 * 1024


class TaskError(ValueError):
    pass


def fail(code):
    raise TaskError(code)


def _private_file(path):
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        fail("unsafe_task_file")


def _root():
    _private_directory(STATE)
    return STATE


@contextlib.contextmanager
def _lock(path, *, nonblocking=False):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        _private_file(path)
        fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def _read_lock(path):
    """Share an existing writer lock without opening it for writes or creating it."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or st.st_mode & 0o077 or st.st_nlink != 1):
            fail("unsafe_task_file")
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _atomic(path, record):
    tmp = path.with_name("." + uuid.uuid4().hex)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(record, stream, sort_keys=True, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        _sync_dir(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read(path):
    _private_file(path)
    return json.loads(path.read_text())


def _task_dir(task_id, *, create_root=True):
    if type(task_id) is not str or not ID.fullmatch(task_id):
        fail("invalid_task_id")
    try:
        root = _root() if create_root else STATE
        if not create_root:
            _private_directory(root, create=False)
        path = root / task_id
        if not path.exists():
            fail("task_not_found")
        _private_directory(path, create=create_root)
    except FileNotFoundError:
        fail("task_not_found")
    return path


def _config():
    """Optional, private owner overrides. An invalid present file fails closed."""
    try:
        config = _read(CONFIG)
    except FileNotFoundError:
        return {}
    if type(config) is not dict or set(config) - {"roots", "hosts", "policy", "remote_enabled", "continuations_enabled"}:
        fail("invalid_task_policy")
    if any(type(config.get(flag, True)) is not bool for flag in ("remote_enabled", "continuations_enabled")):
        fail("invalid_task_policy")
    return config


def _policy(overrides=None):
    if overrides is None:
        overrides = {}
    if type(overrides) is not dict or set(overrides) - DEFAULTS.keys():
        fail("invalid_task_policy")
    config = _config()
    # An omitted field selects the safe built-in policy. An explicit host list
    # (including []) remains a restriction, not a wildcard.
    roots, hosts = config.get("roots"), config.get("hosts")
    if "roots" in config and (type(roots) is not list or not roots
                              or any(type(r) is not str or not Path(r).is_absolute() for r in roots)):
        fail("invalid_task_policy")
    if "hosts" in config and (type(hosts) is not list or any(
            type(h) is not str or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", h) for h in hosts)):
        fail("invalid_task_policy")
    limits = dict(DEFAULTS)
    owner_policy = config.get("policy", {})
    if type(owner_policy) is not dict:
        fail("invalid_task_policy")
    for key, value in owner_policy.items():
        if key not in limits or not _valid_number(key, value):
            fail("invalid_task_policy")
        limits[key] = value
    for key, value in overrides.items():
        if not _valid_number(key, value):
            fail("invalid_task_policy")
        if (key in MINIMUM and value < limits[key]) or (key not in MINIMUM and value > limits[key]):
            fail("task_policy_exceeds_owner_limit")
        limits[key] = value
    return roots, hosts, limits


def require_remote_enabled():
    _policy()
    if _config().get("remote_enabled", True) is not True:
        fail("remote_background_disabled")


def _valid_number(key, value):
    if key in ("max_load", "max_iowait"):
        return type(value) in (int, float) and 0 < value <= (100 if key == "max_iowait" else 10000)
    if key == "worker_cpu_percent":
        return type(value) is int and 1 <= value <= 100
    if key == "worker_memory_bytes":
        return type(value) is int and 64 * 2**20 <= value <= 16 * 2**30
    if key == "deadline_seconds":
        return type(value) is int and 1 <= value <= 7 * 24 * 3600
    return type(value) is int and 0 < value <= 2**50


def _owned_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        fail("unsafe_task_path")


def _workspace_for(path):
    """Only existing checkouts under the owner-configured AgentOps root.

    Never trust cwd, a caller-controlled environment override, or a newly
    supplied root in a request. This is the same protected runtime.env that
    provisions managed issue workspaces.
    """
    from . import environment, workspace
    settings = {}
    environment.load_runtime_environment(environ=settings)
    value = settings.get("GWAY_AGENT_WORKSPACE_ROOT")
    if not value:
        return None
    root = Path(value)
    if not path.is_relative_to(root):
        return None
    if root.resolve() != root or STATE.is_relative_to(root) or root.is_relative_to(STATE) or CONFIG.is_relative_to(root):
        fail("unsafe_task_path")
    parts = path.relative_to(root).parts
    if len(parts) < 3 or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", p) or p.startswith(".") for p in parts[:2]):
        fail("task_path_not_allowed")
    owner = root / parts[0]
    base = owner / parts[1]
    if base.resolve() != base:
        fail("unsafe_task_path")
    for directory in (root, owner, base, base / ".git"):
        _owned_directory(directory)
    origin_config = (base / ".git/config").lstat()
    if (not stat.S_ISREG(origin_config.st_mode) or origin_config.st_uid != os.getuid()
            or origin_config.st_mode & 0o022 or origin_config.st_nlink != 1):
        fail("unsafe_task_path")
    try:
        workspace._validate(base, "/".join(parts[:2]))
    except workspace.WorkspaceError:
        fail("task_workspace_unverified")
    return base


def _path(value, roots, *, target=False):
    if type(value) is not str or not value or len(value) > 4096:
        fail("invalid_task_path")
    path = Path(value).expanduser().absolute()
    if (".." in path.parts or any(p.startswith(".agent-task-") or p == ".git" for p in path.parts)
            or path.resolve() != path):
        fail("unsafe_task_path")
    if roots is None:
        if path != DOWNLOAD_ROOT and path.is_relative_to(DOWNLOAD_ROOT):
            # Lazy creation, only for a task that actually uses the root.
            if DOWNLOAD_ROOT.resolve() != DOWNLOAD_ROOT:
                fail("unsafe_task_path")
            _private_directory(DOWNLOAD_ROOT)
            candidates = [DOWNLOAD_ROOT]
        else:
            base = _workspace_for(path)
            candidates = [base] if base is not None else []
    else:
        candidates = [Path(root) for root in roots]
    for base in candidates:
        if (base.resolve() != base or STATE.is_relative_to(base) or base.is_relative_to(STATE)
                or CONFIG.is_relative_to(base) or base.is_relative_to(CONFIG.parent)):
            fail("unsafe_task_path")
        if path != base and path.is_relative_to(base):
            if roots is not None or base == DOWNLOAD_ROOT:
                # An explicit root must already exist and remain private.
                _owned_directory(base)
                if base.stat().st_mode & 0o077:
                    fail("unsafe_task_path")
            for parent in (path.parent, *path.parent.parents):
                if not parent.is_relative_to(base):
                    break
                _owned_directory(parent)
            if target:
                if path.exists() or path.is_symlink():
                    fail("target_exists")
            else:
                info = path.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_mode & 0o022 or info.st_nlink != 1):
                    fail("invalid_archive")
            return path
    fail("task_path_not_allowed")


def _url(value, hosts):
    if type(value) is not str or len(value) > 4096:
        fail("invalid_download_url")
    try:
        u = urlsplit(value)
        host = u.hostname
        if (u.scheme != "https" or not host or u.username is not None or u.password is not None
                or u.fragment or u.query or (hosts is not None and host not in hosts)
                or u.port not in (None, 443) or "%" in host
                or any(ord(ch) < 33 or ord(ch) == 127 for ch in value)):
            fail("download_source_not_allowed")
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            if ("." not in host or host.endswith((".localhost", ".local", ".internal", ".home.arpa", ".onion"))
                    or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                           for label in host.split("."))):
                fail("download_source_not_allowed")
        else:
            if not _global_address(literal):
                fail("download_address_not_allowed")
    except TaskError:
        raise
    except ValueError:
        fail("download_source_not_allowed")
    return u


def _global_address(ip):
    # is_global alone admits multicast and some transition address ranges.
    if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback
            or ip.is_link_local or ip.is_unspecified):
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if (ip.ipv4_mapped or ip.sixtofour or ip.teredo
                or ip in ipaddress.IPv6Network("64:ff9b::/96")
                or ip in ipaddress.IPv6Network("64:ff9b:1::/48")):
            return False
    return True


def _public_ips(host):
    ips = {row[4][0] for row in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    if not ips or any("%" in ip or not _global_address(ipaddress.ip_address(ip)) for ip in ips):
        fail("download_address_not_allowed")
    return sorted(ips)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def connect(self):
        # TLS still validates the original DNS hostname. No proxy or redirect.
        ip = _public_ips(self.host)[0]
        self.sock = self._context.wrap_socket(
            socket.create_connection((ip, 443), self.timeout), server_hostname=self.host)


def _public(record, task_id=None):
    if record.get("operation") == "compute":
        from .background_compute import verify_receipt
        verify_receipt(record, task_id)
    return {k: v for k, v in record.items() if k not in ("source", "digest")}


def _save(directory, record, **changes):
    record.update(changes, updated_at=time.time())
    _atomic(directory / "record.json", record)


_REQUEST_FIELDS = ("operation","source","target","policy","sha256","extract")


def _request_digest(record):
    return hashlib.sha256(json.dumps({k: record[k] for k in _REQUEST_FIELDS},
                                    sort_keys=True, allow_nan=False).encode()).hexdigest()


def _mark_prelaunch_terminal(record):
    # Only a record from the instrumented producer can establish that neither
    # the scheduler nor a directly invoked worker has started. Never upgrade
    # historical omissions to negative evidence.
    if (type(record.get("launch_attempts")) is int and record["launch_attempts"] == 0
            and record.get("worker_started") is False
            and record.get("compute_started",False) is False):
        record["terminal_before_launch"] = True


def _archive_completion(record):
    """Exact owner-worker terminal evidence; never emitted by the scheduler.

    Archive operations execute reviewed readers and finish their synchronous
    work before recording terminal state. They do not launch recipe payloads.
    Bind the receipt to the immutable request and the exact terminal outcome.
    """
    return {"schema": 1, "task_id": record["task_id"],
            "request_digest": record["digest"], "operation": record["operation"],
            "state": record["state"], "stage": record["stage"],
            "error": record["error"], "launch_attempts": record.get("launch_attempts"),
            "archive_sha256": record.get("archive_sha256")}


def _archive_terminal(directory, record, state, error, **changes):
    # Called exclusively at the normal end of the archive worker, after its
    # I/O contexts unwind. Scheduler cancellations/retry limits must not use it.
    record.update(state=state, error=error, **changes)
    proof = _archive_completion(record)
    _save(directory, record, archive_completion=proof,
          archive_completion_sha256=hashlib.sha256(
              json.dumps(proof, sort_keys=True, allow_nan=False).encode()).hexdigest())


def _archive_completed(record):
    if "archive_completion" in record or "archive_completion_sha256" in record:
        proof = record.get("archive_completion")
        if (type(proof) is not dict or type(proof.get("schema")) is not int
                or record.get("worker_started") is not True
                or record.get("terminal_before_launch") is True
                or json.dumps(proof, sort_keys=True, allow_nan=False) !=
                   json.dumps(_archive_completion(record), sort_keys=True, allow_nan=False)
                or type(record.get("archive_completion_sha256")) is not str
                or hashlib.sha256(json.dumps(proof, sort_keys=True,
                    allow_nan=False).encode()).hexdigest() != record["archive_completion_sha256"]):
            fail("invalid_background_task_record: archive completion")
        # Success also needs the publication's verified archive hash.
        if record["state"] != "succeeded":
            return True
    if record["state"] != "succeeded":
        return False
    # Historical archive workers only wrote succeeded after _publish and
    # after validating the archive hash. This is positive worker-return
    # evidence even before launch counters/retirement receipts existed.
    digest = record.get("archive_sha256")
    if (type(digest) is not str or not SHA.fullmatch(digest)
            or (record["sha256"] is not None and record["sha256"] != digest)):
        fail("invalid_background_task_record: archive completion")
    return True


def maintenance_evidence(record, task_id):
    """Validate owner record and classify launch evidence without reauthorizing.

    This is a historical read of durable state, not a live path/policy check
    or cleanup authority. Missing launch history is not a negative observation.
    """
    def invalid():
        fail("invalid_background_task_record")

    def valid_path(value):
        if type(value) is not str or not value or len(value)>4096 or "\x00" in value:
            return False
        path = Path(value)
        return (path.is_absolute() and str(path)==value and ".." not in path.parts
                and not any(p==".git" or p.startswith(".agent-task-") for p in path.parts))

    def instant(value):
        return type(value) in (int,float) and 0<=value<=sys.float_info.max

    if type(record) is not dict or type(task_id) is not str or not ID.fullmatch(task_id):
        invalid()
    if record.get("task_id")!=task_id:
        invalid()
    state, operation = record.get("state"), record.get("operation")
    if type(state) is not str or state not in TERMINAL:
        fail("unresolved background task")
    if operation not in ("download","extract","compute"):
        invalid()
    source, target = record.get("source"), record.get("target")
    policy, stage = record.get("policy"), record.get("stage")
    sha, extract = record.get("sha256"), record.get("extract")
    if (type(policy) is not dict or set(policy)!=set(DEFAULTS)
            or any(not _valid_number(k,v) for k,v in policy.items())
            or type(extract) is not bool or (operation!="download" and not extract)
            or "sha256" not in record or (sha is not None and (type(sha) is not str or not SHA.fullmatch(sha)))
            or type(record.get("digest")) is not str or not SHA.fullmatch(record["digest"])
            or not valid_path(target) or not instant(record.get("created_at"))
            or not instant(record.get("updated_at")) or record["updated_at"]<record["created_at"]):
        invalid()
    for key in ("bytes_done","files_done"):
        if type(record.get(key)) is not int or record[key]<0:
            invalid()
    error = record.get("error")
    if ("error" not in record or
            (state=="succeeded" and error is not None) or
            (state=="cancelled" and error!="cancelled") or
            (state=="failed" and (type(error) is not str or not error or len(error)>128))):
        invalid()
    if (type(stage) is not str or
            (operation=="compute" and stage!=state) or
            (state=="succeeded" and stage!="succeeded") or
            (operation!="compute" and state!="succeeded" and stage not in
                ("queued","downloading","verifying","extracting","publishing","failed","cancelled"))):
        invalid()

    if "launch_attempts" in record and (type(record["launch_attempts"]) is not int
                                        or not 0<=record["launch_attempts"]<=8):
        invalid()
    for key in ("worker_started","compute_started","terminal_before_launch"):
        if key in record and type(record[key]) is not bool:
            invalid()
    if record.get("worker_started") is False and record.get("compute_started") is True:
        invalid()
    if state=="succeeded" and record.get("worker_started") is False:
        invalid()

    if operation=="compute":
        if "archive_completion" in record or "archive_completion_sha256" in record:
            invalid()
        from .background_compute import RECIPE, verify_receipt
        if (type(source) is not str or not RECIPE.fullmatch(source) or sha is None
                or (state=="succeeded" and record.get("compute_started") is not True)):
            invalid()
        try:
            verify_receipt(record, task_id)
        except (KeyError,TypeError,OverflowError):
            invalid()
    else:
        if any(k in record for k in ("compute_started","compute_repository","compute_workspace",
                                     "compute_receipt","compute_receipt_sha256")):
            invalid()
        if operation=="extract":
            if not valid_path(source):
                invalid()
        else:
            _url(source,None)  # Pure syntax/address policy, no DNS or network.
        if _request_digest(record)!=record["digest"]:
            invalid()

    if operation!="compute" and _archive_completed(record):
        if record.get("terminal_before_launch") is True:
            invalid()
        return "archive_completed"

    if record.get("terminal_before_launch") is True:
        # All negative evidence must be explicit, coherent and written by the
        # scheduler. Old/missing counters or success cannot supply this proof.
        if (record.get("launch_attempts")!=0 or record.get("worker_started") is not False
                or (operation=="compute" and record.get("compute_started") is not False)
                or state=="succeeded" or record["bytes_done"]!=0 or record["files_done"]!=0
                or (operation!="compute" and (stage!="queued" or
                    (state=="failed" and error!="deadline_exceeded")))
                or any(k in record for k in ("archive_sha256","archive_format","download_complete",
                                            "bytes_total","files_total","expanded_bytes","pressure",
                                            "retry_at","transfer_attempts"))):
            invalid()
        return "never_launched"
    if (record.get("launch_attempts",0)>0 or record.get("worker_started") is True
            or record.get("compute_started") is True):
        return "cleanup_required"
    fail("background launch evidence unavailable")


def start(operation, source, target, *, task_id=None, policy=None, sha256=None, extract=True):
    if operation not in ("download", "extract", "compute") or type(extract) is not bool:
        fail("invalid_task_operation")
    if operation in ("extract", "compute") and not extract:
        fail("invalid_task_operation")
    if sha256 is not None and (type(sha256) is not str or not SHA.fullmatch(sha256)):
        fail("invalid_task_sha256")
    if operation == "compute" and task_id is None:
        fail("compute_task_id_required")
    task_id = uuid.uuid4().hex if task_id is None else task_id
    if type(task_id) is not str or not ID.fullmatch(task_id):
        fail("invalid_task_id")
    scope = None
    if operation == "compute":
        from .background_compute import compute_policy
        scope, limits = compute_policy(source, policy)
        roots, hosts = [scope["output_root"]], None
    else:
        roots, hosts, limits = _policy(policy)
    if type(target) is not str or type(source) is not str:
        fail("invalid_task_path")
    target = str(Path(target).expanduser().absolute())
    if operation == "extract":
        source = str(Path(source).expanduser().absolute())
    request = {"operation": operation, "source": source, "target": target,
               "policy": limits, "sha256": sha256, "extract": extract}
    digest = _request_digest(request)
    root = _root()
    with _lock(root / "registry.lock"):
        directory = root / task_id
        if directory.exists():
            _private_directory(directory)
            prior = _read(directory / "record.json")
            if prior.get("operation") == "compute":
                from .background_compute import verify_receipt
                verify_receipt(prior, task_id)
                original = {k: prior[k] for k in request}
                matches = original == request
            else:
                matches = prior["digest"] == digest
            if not matches:
                fail("task_identity_conflict")
            return _public(prior)
        target_path = _path(target, roots, target=True)
        if operation == "download":
            _url(source, hosts)
        elif operation == "compute":
            from .background_compute import validate
            recipe = validate(source, target, sha256, scope, limits)
        else:
            request["source"] = str(_path(source, roots))
        request["target"] = str(target_path)
        # Protect the same target from competing requests, even queued.
        for prior in _all_tasks():
            if (operation == "compute" and prior.get("compute_workspace") ==
                    hashlib.sha256(json.dumps(recipe["workspace"], sort_keys=True).encode()).hexdigest()
                    and prior["state"] not in TERMINAL):
                fail("compute_workspace_busy")
            if prior["target"] == str(target_path) and prior["state"] not in TERMINAL:
                fail("task_target_busy")
        pending = root / ("." + task_id + "-" + uuid.uuid4().hex)
        _private_directory(pending)
        record = dict(request, task_id=task_id, digest=digest, state="queued",
                      stage="queued", bytes_done=0, files_done=0, created_at=time.time(),
                      launch_attempts=0, worker_started=False)
        if operation == "compute":
            from .background_compute import digest as compute_digest, request_digest
            record.update(compute_repository=recipe["repository"], compute_workspace=compute_digest(recipe["workspace"]),
                          compute_started=False)
            record["digest"] = request_digest(record)
        _save(pending, record)
        os.rename(pending, directory)
        _sync_dir(root)
    return _public(record)


def status(task_id):
    return _public(_read(_task_dir(task_id, create_root=False) / "record.json"), task_id)


def _all_tasks():
    rows = []
    for path in sorted(_root().iterdir()):
        if ID.fullmatch(path.name):
            _private_directory(path)
            rows.append(_public(_read(path / "record.json"), path.name))
    return rows


def _read_task_rows():
    """Stream existing receipts without creating directories or lock files."""
    try:
        _private_directory(STATE, create=False)
    except FileNotFoundError:
        return
    for path in STATE.iterdir():
        if ID.fullmatch(path.name):
            _private_directory(path, create=False)
            row = _public(_read(path / "record.json"), path.name)
            created = row.get("created_at")
            if (row.get("task_id") != path.name or type(created) not in (int, float)
                    or not 0 <= created <= sys.float_info.max):
                fail("invalid_task_record")
            yield row


def _task_list_cursor(cursor):
    if type(cursor) is not str or not re.fullmatch(TASK_LIST_CURSOR, cursor):
        fail("invalid_task_cursor")
    _, packed, task_id = cursor.split(".")
    created = struct.unpack(">d", bytes.fromhex(packed))[0]
    if not math.isfinite(created) or created < 0:
        fail("invalid_task_cursor")
    return -created, task_id


def _task_list_key(row):
    # The original tie-breaker was ascending task ID after descending creation time.
    return -float(row["created_at"]), row["task_id"]


def list_tasks(*, limit=None, cursor=None):
    paged = limit is not None or cursor is not None
    if limit is None:
        limit = TASK_LIST_DEFAULT_PAGE if paged else TASK_LIST_MAX
    if type(limit) is not int or not 1 <= limit <= TASK_LIST_MAX:
        fail("invalid_task_list_limit")
    after = _task_list_cursor(cursor) if cursor is not None else None
    eligible = (row for row in _read_task_rows() if after is None or _task_list_key(row) > after)
    rows = heapq.nsmallest(limit + 1, eligible, key=_task_list_key)
    truncated = len(rows) > limit
    result = {"tasks": rows[:limit], "truncated": truncated}
    if paged:
        last = rows[limit - 1] if truncated else None
        result["next_cursor"] = (
            f'v1.{struct.pack(">d", last["created_at"]).hex()}.{last["task_id"]}'
            if last else None
        )
    return result


def cancel(task_id):
    directory = _task_dir(task_id)
    with _lock(directory / "record.lock"):
        record = _read(directory / "record.json")
        if record.get("operation") == "compute":
            from .background_compute import verify_receipt
            verify_receipt(record, task_id)
        if record["state"] not in TERMINAL:
            _atomic(directory / "cancel.json", {"cancelled": True})
            # The worker owns state transitions; cancellation is durable intent.
    return status(task_id)


def wait(task_id):
    while True:
        record = status(task_id)
        if record["state"] in TERMINAL:
            return record
        if record["state"] == "uncertain":
            fail("compute_execution_unconfirmed")
        if time.time() > record["created_at"] + record["policy"]["deadline_seconds"] + 60:
            fail("task_scheduler_unavailable")
        time.sleep(2)


def _iowait():
    def read():
        return [int(i) for i in Path("/proc/stat").read_text().splitlines()[0].split()[1:9]]
    a = read()
    time.sleep(0.2)
    b = read()
    total = sum(y-x for x,y in zip(a,b))
    return 100 * (b[4]-a[4])/total if total > 0 else 0


def _pressure(policy, target, reserve=0):
    memory = next(int(line.split()[1])*1024 for line in
                  Path("/proc/meminfo").read_text().splitlines() if line.startswith("MemAvailable:"))
    if memory < policy["min_ram_bytes"]:
        return "memory"
    if shutil.disk_usage(target.parent).free < policy["min_disk_bytes"] + reserve:
        return "disk"
    if shutil.disk_usage(STATE).free < policy["min_disk_bytes"]:
        return "state_disk"
    if os.getloadavg()[0] > policy["max_load"]:
        return "load"
    if _iowait() > policy["max_iowait"]:
        return "iowait"
    return None


class Guard:
    def __init__(self, directory, record):
        self.directory, self.record = directory, record
        self.policy = record["policy"]
        self.last_check = 0
        self.last_save = 0

    def check(self, stage, reserve=0, *, force=False):
        if (self.directory / "cancel.json").exists():
            fail("cancelled")
        if time.time() >= self.record["created_at"] + self.policy["deadline_seconds"]:
            fail("deadline_exceeded")
        if not force and time.monotonic() - self.last_check < 2:
            return
        while True:
            reason = _pressure(self.policy, Path(self.record["target"]), reserve)
            if reason is None:
                break
            _save(self.directory, self.record, state="waiting_resources", stage=stage, pressure=reason)
            time.sleep(5)
            if (self.directory / "cancel.json").exists():
                fail("cancelled")
            if time.time() >= self.record["created_at"] + self.policy["deadline_seconds"]:
                fail("deadline_exceeded")
        self.last_check = time.monotonic()
        if self.record["state"] != stage:
            _save(self.directory, self.record, state=stage, stage=stage, pressure=None)

    def progress(self, **changes):
        self.record.update(changes)
        if time.monotonic() - self.last_save >= 2:
            _save(self.directory, self.record)
            self.last_save = time.monotonic()


def _download(directory, record, guard, hosts):
    u = _url(record["source"], hosts)
    part = directory / "archive.part"
    meta = directory / "transfer.json"
    headers = {"Accept-Encoding": "identity"}
    offset = part.stat().st_size if part.exists() else 0
    previous = _read(meta) if meta.exists() else {}
    etag = previous.get("etag")
    if offset and offset < previous.get("total", 0) and etag and not etag.startswith("W/"):
        headers.update(Range=f"bytes={offset}-", **{"If-Range": etag})
    else:
        offset = 0
    guard.check("downloading", force=True)
    conn = _PinnedHTTPS(u.hostname, timeout=20, context=ssl.create_default_context())
    try:
        conn.request("GET", u.path or "/", headers=headers)
        response = conn.getresponse()
        if response.status == 206:
            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.getheader("Content-Range", ""))
            if not offset or not match or int(match[1]) != offset or int(match[2]) != int(match[3])-1 or response.getheader("ETag") != etag:
                fail("invalid_range_response")
            total = int(match[3])
        elif response.status == 200:
            offset = 0
            length = response.getheader("Content-Length")
            if length is None or not length.isdecimal():
                fail("download_length_required")
            total = int(length)
        else:
            fail("download_http_error")
        if total > guard.policy["max_archive_bytes"] or total < offset:
            fail("archive_size_limit")
        if response.getheader("Content-Encoding", "identity") != "identity":
            fail("download_encoding_unsupported")
        # Truncate old bytes before committing a new validator.
        with part.open("ab" if offset else "wb") as out:
            out.flush()
            os.fsync(out.fileno())
            _atomic(meta, {"etag": response.getheader("ETag"), "total": total})
            started = time.monotonic()
            done = offset
            while chunk := response.read(CHUNK):
                guard.check("downloading")
                if done + len(chunk) > total:
                    fail("download_length_mismatch")
                if shutil.disk_usage(directory).free < guard.policy["min_disk_bytes"] + len(chunk):
                    fail("download_disk_reserve")
                out.write(chunk)
                done += len(chunk)
                guard.progress(bytes_done=done, bytes_total=total)
                delay = (done-offset)/guard.policy["bytes_per_second"] - (time.monotonic()-started)
                while delay > 0:
                    time.sleep(min(2, delay))
                    guard.check("downloading")
                    delay = (done-offset)/guard.policy["bytes_per_second"] - (time.monotonic()-started)
            out.flush()
            os.fsync(out.fileno())
        if done != total:
            # A truncated response is a retryable transport failure.
            raise OSError("incomplete_download")
        _save(directory, record, bytes_done=done, bytes_total=total, download_complete=True)
        return part
    finally:
        conn.close()


def _hash(path, guard):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK):
            guard.check("verifying")
            digest.update(chunk)
    return digest.hexdigest()


def _entries(archive, policy):
    seen = set()
    total = 0
    entries = []
    for info in archive.infolist():
        name = info.filename
        path = PurePosixPath(name)
        mode = info.external_attr >> 16
        if (not name or path.is_absolute() or ".." in path.parts or "\\" in name
                or str(path) == "." or (mode and stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR))):
            fail("unsafe_archive_entry")
        if len(seen) >= policy["max_files"]:
            fail("archive_expansion_limit")
        if path in seen:
            fail("duplicate_archive_entry")
        seen.add(path)
        if info.is_dir():
            continue
        total += info.file_size
        if (len(entries) >= policy["max_files"] or total > policy["max_output_bytes"]
                or info.file_size > max(1, info.compress_size)*policy["max_ratio"]):
            fail("archive_expansion_limit")
        entries.append((info, path))
    return entries, total


def _crc(path, guard):
    crc, length = 0, 0
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK):
            guard.check("extracting")
            crc = zlib.crc32(chunk, crc)
            length += len(chunk)
    return crc, length


def _extract(archive_path, staging, scratch, guard):
    with zipfile.ZipFile(archive_path) as archive:
        entries, total = _entries(archive, guard.policy)
        guard.progress(files_total=len(entries), expanded_bytes=total)
        # Existing private staged files are independently verified before reuse.
        for i, (info, rel) in enumerate(entries):
            guard.check("extracting", reserve=info.file_size)
            if shutil.disk_usage(staging).free < guard.policy["min_disk_bytes"] + info.file_size:
                guard.check("extracting", reserve=info.file_size, force=True)
            target = staging.joinpath(*rel.parts)
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if target.is_file() and _crc(target, guard) == (info.CRC, info.file_size):
                guard.progress(files_done=i+1)
                continue
            target.unlink(missing_ok=True)
            temp = scratch / uuid.uuid4().hex
            try:
                with archive.open(info) as src, temp.open("xb") as out:
                    size = 0
                    while chunk := src.read(CHUNK):
                        guard.check("extracting")
                        size += len(chunk)
                        if size > info.file_size:
                            fail("archive_length_mismatch")
                        if shutil.disk_usage(staging).free < guard.policy["min_disk_bytes"] + len(chunk):
                            guard.check("extracting", reserve=len(chunk), force=True)
                        out.write(chunk)
                    out.flush()
                    os.fsync(out.fileno())
                if size != info.file_size:
                    fail("archive_length_mismatch")
                os.replace(temp, target)
                _sync_dir(target.parent)
            finally:
                temp.unlink(missing_ok=True)
            guard.progress(files_done=i+1)


def _extract_native(archive_path, staging, scratch, guard):
    from .background_archive import Archive, ArchiveError

    seen = set()
    expanded = files = 0
    compressed = max(1, archive_path.stat().st_size)
    with Archive(archive_path) as archive:
        for name, is_dir, size in archive.entries():
            guard.check("extracting")
            rel = PurePosixPath(name)
            if (not name or rel.is_absolute() or ".." in rel.parts or "\\" in name
                    or str(rel) == "." or rel in seen):
                fail("unsafe_archive_entry")
            if len(seen) >= guard.policy["max_files"]:
                fail("archive_expansion_limit")
            seen.add(rel)
            target = staging.joinpath(*rel.parts)
            if is_dir:
                target.mkdir(parents=True, exist_ok=True, mode=0o700)
                continue
            expanded += size
            if expanded > guard.policy["max_output_bytes"] or expanded > compressed*guard.policy["max_ratio"]:
                fail("archive_expansion_limit")
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # A native reader must stream solid RAR entries in sequence, even
            # when their previously verified outputs can be reused.
            checkpoint = scratch / (hashlib.sha256(str(rel).encode()).hexdigest() + ".json")
            reuse = False
            if checkpoint.exists() and target.is_file():
                prior = _read(checkpoint)
                reuse = (prior.get("size") == size and target.stat().st_size == size
                         and _hash_stage(target, guard) == prior.get("sha256"))
            if not reuse:
                guard.check("extracting", reserve=size, force=True)
            temp = scratch / uuid.uuid4().hex
            try:
                digest = hashlib.sha256()
                count = 0
                with contextlib.nullcontext(None) if reuse else temp.open("xb") as out:
                    for chunk in archive.chunks(CHUNK):
                        guard.check("extracting")
                        count += len(chunk)
                        if count > size:
                            fail("archive_length_mismatch")
                        digest.update(chunk)
                        if out is not None:
                            if shutil.disk_usage(staging).free < guard.policy["min_disk_bytes"] + len(chunk):
                                fail("extraction_disk_reserve")
                            out.write(chunk)
                    if out is not None:
                        out.flush()
                        os.fsync(out.fileno())
                if count != size:
                    fail("archive_length_mismatch")
                if reuse:
                    if digest.hexdigest() != prior["sha256"]:
                        fail("archive_checkpoint_mismatch")
                else:
                    os.replace(temp, target)
                    _sync_dir(target.parent)
                    _atomic(checkpoint, {"size": size, "sha256": digest.hexdigest()})
            finally:
                temp.unlink(missing_ok=True)
            files += 1
            guard.progress(files_done=files, expanded_bytes=expanded)
        if archive.format is None:
            fail("archive_format_unconfirmed")
        guard.progress(files_total=files, archive_format=archive.format.decode("ascii", "replace"))


def _hash_stage(path, guard):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK):
            guard.check("extracting")
            digest.update(chunk)
    return digest.hexdigest()


def _publish(source, target):
    # Atomic no-replace, including against noncooperating writers. Linux only.
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        fail("atomic_publish_unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1):
        fail("atomic_publish_failed")
    _sync_dir(target.parent)


def worker(task_id):
    directory = _task_dir(task_id)
    with _lock(_root() / "worker.lock", nonblocking=True):
        record = _read(directory / "record.json")
        if record["state"] in TERMINAL:
            return
        # Direct workers need the same durable start evidence as scheduler
        # launches. Persist before any operation can affect protected files.
        # Do not change malformed compute identity/receipt evidence.
        if record["operation"] == "compute":
            from .background_compute import verify_receipt
            verify_receipt(record, task_id)
        with _lock(directory / "record.lock"):
            _save(directory, record, worker_started=True)
        if record["operation"] == "compute":
            from .background_compute import worker as compute_worker
            compute_worker(directory, record)
            return
        guard = Guard(directory, record)
        try:
            roots, hosts, _ = _policy(record["policy"])
            target = Path(record["target"])
            # A crash after the no-replace rename is ambiguous, never overwrite.
            if record["state"] == "publishing" and target.exists():
                # Require an independently matching receipt; never guess success.
                fail("publish_reconciliation_required")
            _path(str(target), roots, target=True)
            if (directory / "cancel.json").exists():
                fail("cancelled")
            if record.get("retry_at", 0) > time.time():
                return
            guard.check("verifying" if record["operation"] == "extract" else "downloading", force=True)
            if record["operation"] == "download":
                archive = directory / "archive.part"
                if not record.get("download_complete"):
                    try:
                        archive = _download(directory, record, guard, hosts)
                    except (OSError, http.client.HTTPException) as exc:
                        if isinstance(exc, ssl.SSLCertVerificationError):
                            fail("download_tls_failed")
                        attempts = record.get("transfer_attempts", 0) + 1
                        if attempts >= 5:
                            fail("download_retry_limit")
                        _save(directory, record, state="retry_backoff", stage="downloading",
                              transfer_attempts=attempts, retry_at=time.time() + min(300, 15*2**attempts))
                        return
            else:
                archive = _path(record["source"], roots)
            if archive.stat().st_size > guard.policy["max_archive_bytes"]:
                fail("archive_size_limit")
            guard.check("verifying", force=True)
            digest = _hash(archive, guard)
            if record["sha256"] and digest != record["sha256"]:
                fail("sha256_mismatch")
            if record.get("archive_sha256") not in (None, digest):
                fail("archive_changed")
            _save(directory, record, archive_sha256=digest)
            staging = target.parent / (".agent-task-" + task_id)
            _private_directory(staging)
            if record["extract"]:
                scratch = target.parent / (".agent-task-tmp-" + task_id)
                _private_directory(scratch)
                if zipfile.is_zipfile(archive):
                    _extract(archive, staging, scratch, guard)
                    guard.progress(archive_format="ZIP")
                else:
                    from .background_archive import ArchiveError
                    try:
                        _extract_native(archive, staging, scratch, guard)
                    except ArchiveError as exc:
                        fail(str(exc))
                guard.check("verifying", force=True)
                if _hash(archive, guard) != digest:
                    fail("archive_changed")
                source = staging
            else:
                source = staging / "download"
                with archive.open("rb") as inp, source.open("wb") as out:
                    while chunk := inp.read(CHUNK):
                        guard.check("extracting", reserve=len(chunk))
                        if shutil.disk_usage(staging).free < guard.policy["min_disk_bytes"] + len(chunk):
                            guard.check("extracting", reserve=len(chunk), force=True)
                        out.write(chunk)
                    out.flush()
                    os.fsync(out.fileno())
            guard.check("publishing", force=True)
            with _lock(directory / "record.lock"):
                if (directory / "cancel.json").exists():
                    fail("cancelled")
                _publish(source, target)
                _archive_terminal(directory, record, "succeeded", None, stage="succeeded")
        except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, http.client.HTTPException) as exc:
            code = str(exc) if type(exc) is TaskError else "background_operation_failed"
            with _lock(directory / "record.lock"):
                _archive_terminal(directory, record, "cancelled" if code == "cancelled" else "failed", code)


def tick():
    """One bounded scheduler dispatch. No model, no long-running RPC."""
    _policy()
    if not STATE.exists() and not STATE.is_symlink():
        return {"enabled": True, "dispatched": False}
    with _lock(_root() / "registry.lock"):
        try:
            with _lock(_root() / "worker.lock", nonblocking=True):
                candidates = sorted((r for r in _all_tasks() if r["state"] not in TERMINAL and r["state"] != "uncertain"),
                                    key=lambda r: r["created_at"])
                if not candidates:
                    return {"enabled": True, "dispatched": False}
                selected = candidates[0]
                task_id = selected["task_id"]
                directory = _task_dir(task_id)
                with _lock(directory / "record.lock"):
                    record = _read(directory / "record.json")
                    compute = record["operation"] == "compute"
                    if compute:
                        from .background_compute import verify_receipt
                        verify_receipt(record, task_id)
                    launched = compute and (record.get("launch_attempts", 0) > 0 or record.get("compute_started")
                                            or record.get("worker_started"))
                    if (directory / "cancel.json").exists() and not launched:
                        _mark_prelaunch_terminal(record)
                        if compute:
                            from .background_compute import receipt
                            receipt(directory, record, "cancelled", "cancelled")
                        else:
                            _save(directory, record, state="cancelled", error="cancelled")
                        return {"enabled": True, "task_id": task_id, "dispatched": False}
                    if time.time() >= record["created_at"] + record["policy"]["deadline_seconds"] and not launched:
                        _mark_prelaunch_terminal(record)
                        if compute:
                            from .background_compute import receipt
                            receipt(directory, record, "failed", "deadline_exceeded")
                        else:
                            _save(directory, record, state="failed", error="deadline_exceeded")
                        return {"enabled": True, "task_id": task_id, "dispatched": False}
                    if record.get("retry_at", 0) > time.time():
                        return {"enabled": True, "task_id": task_id, "dispatched": False, "reason": "retry_backoff"}
            # Release the worker lock before launch; keep registry lock and unit identity.
            unit = "gway-background-" + task_id
            env = systemd_user_environment()
            live = subprocess.run(["systemctl", "--user", "show", "--property=ActiveState",
                                   "--value", unit + ".service"], env=env,
                                  capture_output=True, text=True, timeout=5)
            if live.returncode == 0 and live.stdout.strip() in ("active", "activating", "deactivating", "reloading"):
                return {"enabled": True, "task_id": task_id, "dispatched": False, "reason": "worker_active"}
            # Persist a bounded launch count before I/O. Failed or killed workers
            # can recover checkpoints; repeated crashes cannot loop forever.
            with _lock(_root() / "worker.lock", nonblocking=True), _lock(directory / "record.lock"):
                record = _read(directory / "record.json")
                if record["state"] in TERMINAL:
                    return {"enabled": True, "task_id": task_id, "dispatched": False}
                if record["operation"] == "compute":
                    from .background_compute import verify_receipt
                    verify_receipt(record, task_id)
                    if live.returncode != 0 and not (record.get("launch_attempts") or record.get("compute_started")
                                                          or record.get("worker_started")):
                        # An unavailable bus is not proof that no unit exists.
                        # systemctl returns nonzero for a missing unit as well; require a
                        # successful manager query before attempting a new dispatch.
                        manager = subprocess.run(["systemctl", "--user", "show", "--property=Version", "--value"],
                                                 env=env, capture_output=True, text=True, timeout=5)
                        if manager.returncode or not manager.stdout.strip():
                            return {"enabled": True, "task_id": task_id, "dispatched": False,
                                    "reason": "compute_manager_unavailable"}
                if record["operation"] == "compute" and (record.get("launch_attempts", 0) or record.get("compute_started")
                                                         or record.get("worker_started")):
                    from .background_compute import unknown
                    unknown(directory, record)
                    return {"enabled": True, "task_id": task_id, "dispatched": False,
                            "reason": "compute_execution_unconfirmed"}
                if record["operation"] == "compute":
                    from .background_compute import authorize_record, receipt
                    try:
                        authorize_record(record)
                    except (OSError, ValueError, RuntimeError, TypeError, KeyError, subprocess.SubprocessError) as exc:
                        _mark_prelaunch_terminal(record)
                        receipt(directory, record, "failed",
                                str(exc) if type(exc) is TaskError else "compute_preflight_failed")
                        return {"enabled": True, "task_id": task_id, "dispatched": False,
                                "reason": "compute_authorization_failed"}
                launches = record.get("launch_attempts", 0) + 1
                if launches > 8:
                    _save(directory, record, state="failed", error="worker_launch_retry_limit")
                    return {"enabled": True, "task_id": task_id, "dispatched": False}
                _save(directory, record, launch_attempts=launches)
            cmd = ["systemd-run", "--user", "--collect", "--quiet",
                   "--unit=" + unit,
                   *resource_properties(record["policy"].get("worker_cpu_percent", DEFAULTS["worker_cpu_percent"]), service=True),
                   "--property=TasksMax=16",
                   *(["--property=KillMode=control-group", "--property=NoNewPrivileges=yes"]
                     if record["operation"] == "compute" else []),
                   "--property=MemoryMax=" + str(record["policy"].get("worker_memory_bytes", DEFAULTS["worker_memory_bytes"])),
                   "--property=RuntimeMaxSec=" + str(max(1, int(record["created_at"] + record["policy"]["deadline_seconds"] - time.time()) + (10 if record["operation"] == "compute" else 0))),
                   str(Path(sys.executable).absolute()), "-I", "-m", "gway_agent_ops.background", task_id]
            from .unit_effect import begin
            requests = STATE.parent / "dispatch" / "requests"
            _private_directory(requests.parent)
            _private_directory(requests)
            with _lock(requests / "submission.lock", nonblocking=True):
                cmd[5:5] = begin(requests, unit)
                result = subprocess.run(cmd, env=env, capture_output=True, timeout=10)
            return {"enabled": True, "task_id": task_id, "dispatched": result.returncode == 0}
        except BlockingIOError:
            return {"enabled": True, "dispatched": False, "reason": "worker_busy"}


if __name__ == "__main__":
    try:
        worker(sys.argv[1])
    except BlockingIOError:
        sys.exit(0)
