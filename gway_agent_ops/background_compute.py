"""Administrator-approved deterministic compute, not an arbitrary command API."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import selectors
import signal
import shutil
import stat
import subprocess
import time

from . import background as b
from .slow_mode import verify_cpu_limit

APPROVALS = Path("/etc/gway-agent-ops/compute-recipes")
COMPUTE_POLICY = Path("/etc/gway-agent-ops/compute-policy.json")
RECIPE = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
LOG_LIMIT = 8 * 2**20
MAX_INPUT = 64 * 2**20


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def approved_file(path):
    # The worker UID cannot grant its own approval.
    for parent in (path.parent, *path.parent.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            b.fail("compute_approval_unsafe")
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
            or info.st_nlink != 1 or info.st_size > 65536):
        b.fail("compute_approval_unsafe")
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                b.fail("compute_approval_duplicate_key")
            result[key] = value
        return result
    return json.loads(path.read_text(), object_pairs_hook=unique)


def file_hash(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(b.CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def private_root(value):
    if type(value) is not str:
        b.fail("compute_scope_invalid")
    path = Path(value)
    if (not path.is_absolute() or str(path) != value or path.resolve() != path
            or any(part == ".git" or part.startswith(".agent-task-") for part in path.parts)
            or path == Path.home() or Path.home().is_relative_to(path)
            or any(path.is_relative_to(p) or p.is_relative_to(path)
                   for p in (b.STATE, b.CONFIG.parent))):
        b.fail("compute_scope_invalid")
    b._owned_directory(path)
    if path.stat().st_mode & 0o077:
        b.fail("compute_scope_not_private")
    return path


def compute_policy(source, overrides=None):
    """Independent, administrator-owned per-recipe authorization.

    No archive roots or limits are consulted or changed.
    """
    if type(source) is not str or not RECIPE.fullmatch(source):
        b.fail("compute_approval_required")
    try:
        config = approved_file(COMPUTE_POLICY)
    except FileNotFoundError as exc:
        raise b.TaskError("compute_policy_not_configured") from exc
    if (type(config) is not dict or set(config) != {"schema", "recipes"}
            or type(config["schema"]) is not int or config["schema"] != 1
            or type(config["recipes"]) is not dict or len(config["recipes"]) > 64):
        b.fail("compute_policy_invalid")
    scope = config["recipes"].get(source)
    if scope is None:
        b.fail("compute_recipe_not_authorized")
    if type(scope) is not dict or set(scope) != {"workspace", "output_root", "policy"}:
        b.fail("compute_policy_invalid")
    work, output = private_root(scope["workspace"]), private_root(scope["output_root"])
    if work.is_relative_to(output) or output.is_relative_to(work):
        b.fail("compute_scope_overlap")
    limits = dict(b.DEFAULTS)
    caps = scope["policy"]
    if type(caps) is not dict or set(caps) - limits.keys():
        b.fail("compute_policy_invalid")
    for k, v in caps.items():
        if not b._valid_number(k, v):
            b.fail("compute_policy_invalid")
        limits[k] = v
    overrides = {} if overrides is None else overrides
    if type(overrides) is not dict or set(overrides) - limits.keys():
        b.fail("invalid_task_policy")
    for k, v in overrides.items():
        if not b._valid_number(k, v):
            b.fail("invalid_task_policy")
        if v < limits[k] if k in b.MINIMUM else v > limits[k]:
            b.fail("task_policy_exceeds_owner_limit")
        limits[k] = v
    return scope, limits


def authorize_record(record):
    """Cheap current authority check; full immutable-input validation stays in the worker."""
    scope, _ = compute_policy(record["source"], record["policy"])
    if (digest(scope["workspace"]) != record["compute_workspace"]
            or Path(record["target"]).parent != Path(scope["output_root"])):
        b.fail("compute_scope_changed")
    try:
        approval = approved_file(APPROVALS / (record["source"] + ".json"))
    except FileNotFoundError as exc:
        raise b.TaskError("compute_approval_revoked") from exc
    if digest(approval) != record["sha256"]:
        b.fail("compute_approval_changed")
    return scope


def validate(source, target, sha256, scope, policy):
    if not RECIPE.fullmatch(source) or not sha256 or scope is None:
        b.fail("compute_approval_required")
    recipe = approved_file(APPROVALS / (source + ".json"))
    if (type(recipe) is not dict or set(recipe) != {
            "schema", "repository", "workspace", "revision", "script", "inputs", "target", "policy"}
            or recipe["schema"] != 1 or digest(recipe) != sha256
            or recipe["target"] != target):
        b.fail("compute_approval_changed")
    from .workspace_access import _repo
    if _repo(recipe["repository"]) != recipe["repository"]:
        b.fail("compute_repository_invalid")
    caps = recipe["policy"]
    if (type(caps) is not dict or set(caps) != set(b.DEFAULTS)
            or any(not b._valid_number(k, v) for k, v in caps.items())):
        b.fail("compute_policy_invalid")
    if any(policy[k] < v if k in b.MINIMUM else policy[k] > v for k, v in caps.items()):
        b.fail("compute_policy_exceeds_approval")
    if any(type(recipe[key]) is not str for key in ("workspace", "revision", "script")):
        b.fail("compute_workspace_invalid")
    workspace = Path(recipe["workspace"])
    if (not workspace.is_absolute() or workspace.resolve() != workspace
            or not re.fullmatch(r"[0-9a-f]{40}", recipe["revision"])):
        b.fail("compute_workspace_invalid")
    if str(workspace) != scope["workspace"]:
        b.fail("compute_workspace_not_authorized")
    if Path(target).parent != Path(scope["output_root"]):
        b.fail("compute_output_not_authorized")
    b._owned_directory(workspace)
    if workspace.stat().st_mode & 0o077:
        b.fail("compute_workspace_not_private")
    inputs = recipe["inputs"]
    if (type(inputs) is not dict or not 1 <= len(inputs) <= 256
            or recipe["script"] not in inputs):
        b.fail("compute_inputs_invalid")
    for name, expected in inputs.items():
        p = Path(name)
        if (p.is_absolute() or ".." in p.parts or str(p) != name
                or type(expected) is not str or not b.SHA.fullmatch(expected)):
            b.fail("compute_inputs_invalid")
        path = b._path(str(workspace / p), [scope["workspace"]])
        if path.stat().st_size > MAX_INPUT or file_hash(path) != expected:
            b.fail("compute_input_changed")
    b._path(target, [scope["output_root"]], target=True)
    result = subprocess.run(["/usr/bin/git", "-C", str(workspace), "rev-parse", "--show-toplevel", "HEAD"],
                            env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent",
                                 "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
                            capture_output=True, text=True, timeout=5)
    if result.returncode or result.stdout.splitlines() != [str(workspace), recipe["revision"]]:
        b.fail("compute_revision_changed")
    return recipe


def request_digest(record):
    return digest({k: record[k] for k in (
        "operation", "source", "target", "policy", "sha256", "extract",
        "task_id", "compute_repository", "compute_workspace", "created_at")})


def verify_identity(record, task_id=None):
    from .workspace_access import _repo
    if (not b.ID.fullmatch(record.get("task_id", ""))
            or (task_id is not None and record["task_id"] != task_id)
            or not b.SHA.fullmatch(record.get("compute_workspace", ""))
            or _repo(record["compute_repository"]) != record["compute_repository"]
            or type(record["created_at"]) not in (int, float)
            or not math.isfinite(record["created_at"]) or record["created_at"] < 0
            or request_digest(record) != record.get("digest")):
        b.fail("compute_request_invalid")


def receipt(directory, record, state, error=None, **evidence):
    proof = {"task_id": record["task_id"], "repository": record["compute_repository"],
             "workspace_digest": record["compute_workspace"],
             "request_digest": record["digest"], "state": state,
             "cleanup_verified": True, "error": error, **evidence}
    b._save(directory, record, state=state, stage=state, error=error,
            compute_receipt=proof, compute_receipt_sha256=digest(proof))


def verify_receipt(record, task_id=None):
    if record["operation"] != "compute":
        return
    verify_identity(record, task_id)
    if record["state"] not in b.TERMINAL:
        return
    proof = record.get("compute_receipt")
    if (type(proof) is not dict or proof.get("request_digest") != record.get("digest")
            or proof.get("task_id") != record["task_id"]
            or proof.get("repository") != record["compute_repository"]
            or proof.get("workspace_digest") != record["compute_workspace"]
            or proof.get("state") != record["state"] or proof.get("error") != record.get("error")
            or proof.get("cleanup_verified") is not True
            or digest(proof) != record.get("compute_receipt_sha256")):
        b.fail("compute_receipt_invalid")
    if record["state"] == "succeeded" and (
            type(proof.get("exit_code")) is not int or proof["exit_code"] != 0
            or record.get("error") is not None
            or not b.SHA.fullmatch(proof.get("output_sha256", ""))
            or type(proof.get("files")) is not int
            or not 1 <= proof["files"] <= record["policy"]["max_files"]
            or type(proof.get("bytes")) is not int
            or not 0 <= proof["bytes"] <= record["policy"]["max_output_bytes"]):
        b.fail("compute_receipt_invalid")


def cgroup(policy, task_id):
    try:
        verify_cpu_limit(policy["worker_cpu_percent"])
    except (OSError, ValueError, RuntimeError) as exc:
        raise b.TaskError("compute_cpu_limit_unverified") from exc
    line = next(x for x in Path("/proc/self/cgroup").read_text().splitlines() if x.startswith("0::/"))
    path = Path("/sys/fs/cgroup") / Path(line[3:]).relative_to("/")
    for filename, limit in (("memory.max", policy["worker_memory_bytes"]), ("pids.max", 16)):
        try:
            value = (path / filename).read_text().strip()
        except OSError as exc:
            raise b.TaskError("compute_memory_controller_unavailable" if filename == "memory.max"
                              else "compute_pids_controller_unavailable") from exc
        if value == "max" or not 0 < int(value) <= limit:
            b.fail("compute_resource_limit_unverified")
    if path.name != "gway-background-" + task_id + ".service":
        b.fail("compute_unit_unverified")
    if "NoNewPrivs:\t1" not in Path("/proc/self/status").read_text().splitlines():
        b.fail("compute_privilege_limit_unverified")
    return path


def alone(group):
    # A process that creates another session is still visible in the unit.
    return unit_pids(group) == {os.getpid()}


def unit_pids(group):
    return {int(pid) for p in group.rglob("cgroup.procs") for pid in p.read_text().split()}


def cleanup(group):
    # Reap remaining descendants in the same verified unit only. pidfds
    # prevent a stale numerical PID from signaling a reused process.
    end = time.monotonic() + 3
    while not alone(group) and time.monotonic() < end:
        for pid in unit_pids(group) - {os.getpid()}:
            try:
                fd = os.pidfd_open(pid)
            except ProcessLookupError:
                continue
            try:
                if pid in unit_pids(group):
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
            except ProcessLookupError:
                pass
            finally:
                os.close(fd)
        time.sleep(.05)
    if not alone(group):
        b.fail("compute_cleanup_unconfirmed")


def output_manifest(staging, policy):
    rows, size = {}, 0
    b._owned_directory(staging)
    if staging.stat().st_mode & 0o077:
        b.fail("compute_output_unsafe")
    for base, dirs, files in os.walk(staging, followlinks=False):
        for name in dirs:
            p = Path(base) / name
            b._owned_directory(p)
            if p.stat().st_mode & 0o077:
                b.fail("compute_output_unsafe")
        for name in files:
            p = Path(base) / name
            info = p.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                b.fail("compute_output_unsafe")
            size += info.st_size
            if len(rows) >= policy["max_files"] or size > policy["max_output_bytes"]:
                b.fail("compute_output_limit")
            rows[str(p.relative_to(staging))] = file_hash(p)
            with p.open("rb") as f:
                os.fsync(f.fileno())
        b._sync_dir(Path(base))
    if not rows:
        b.fail("compute_output_empty")
    return rows, size


def unknown(directory, record):
    b._save(directory, record, state="uncertain", stage="reconciliation_required",
            error="compute_execution_unconfirmed")


def run_payload(directory, record, recipe, group):
    target = Path(record["target"])
    staging = target.parent / (".agent-task-" + record["task_id"])
    staging.mkdir(mode=0o700)
    home = directory / "home"
    home.mkdir(mode=0o700)
    script = directory / "recipe.py"
    data = (Path(recipe["workspace"]) / recipe["script"]).read_bytes()
    if hashlib.sha256(data).hexdigest() != recipe["inputs"][recipe["script"]]:
        b.fail("compute_input_changed")
    with script.open("xb") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "LANG": "C.UTF-8",
           "TMPDIR": str(home)}
    if not alone(group):
        unknown(directory, record)
        return
    with b._lock(directory / "record.lock"):
        if (directory / "cancel.json").exists():
            b.fail("cancelled")
        if time.time() >= record["created_at"] + record["policy"]["deadline_seconds"]:
            b.fail("deadline_exceeded")
        authorize_record(record)
        b._save(directory, record, state="running", stage="compute", compute_started=True)
    deadline = time.monotonic() + max(0, record["created_at"] + record["policy"]["deadline_seconds"] - time.time())
    proc = subprocess.Popen(["/usr/bin/python3", "-I", str(script), str(staging)],
                            cwd=recipe["workspace"], env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            start_new_session=True, umask=0o077)
    reason = None
    count = 0
    next_disk_check = 0
    try:
        with selectors.DefaultSelector() as sel, (directory / "compute.log").open("xb") as log:
            os.fchmod(log.fileno(), 0o600)
            sel.register(proc.stdout, selectors.EVENT_READ)
            while sel.get_map() or proc.poll() is None:
                if (directory / "cancel.json").exists():
                    reason = "cancelled"
                    break
                if time.monotonic() >= deadline:
                    reason = "deadline_exceeded"
                    break
                if time.monotonic() >= next_disk_check:
                    next_disk_check = time.monotonic() + 2
                    try:
                        authorize_record(record)
                    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
                        reason = "compute_authorization_revoked"
                        break
                    if shutil.disk_usage(staging).free < record["policy"]["min_disk_bytes"]:
                        reason = "compute_disk_pressure"
                        break
                for key, _ in sel.select(0.2):
                    data = os.read(key.fd, 65536)
                    if not data:
                        sel.unregister(key.fileobj)
                    elif count < LOG_LIMIT:
                        written = data[:LOG_LIMIT-count]
                        log.write(written)
                        count += len(written)
            log.flush()
            os.fsync(log.fileno())
    finally:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
            if not alone(group):
                if reason is None:
                    reason = "compute_descendants_remaining"
                cleanup(group)
        finally:
            proc.stdout.close()
    if reason or proc.returncode:
        receipt(directory, record, "cancelled" if reason == "cancelled" else "failed",
                reason or "compute_exit_nonzero", exit_code=proc.returncode)
        return
    try:
        scope = authorize_record(record)
        validate(record["source"], record["target"], record["sha256"], scope, record["policy"])
        rows, size = output_manifest(staging, record["policy"])
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        receipt(directory, record, "failed",
                str(exc) if type(exc) is b.TaskError else "compute_output_validation_failed",
                exit_code=0)
        return
    b._atomic(directory / "output-manifest.json", rows)
    with b._lock(directory / "record.lock"):
        if (directory / "cancel.json").exists():
            receipt(directory, record, "cancelled", "cancelled", exit_code=0)
            return
        if time.monotonic() >= deadline:
            receipt(directory, record, "failed", "deadline_exceeded", exit_code=0)
            return
        try:
            authorize_record(record)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            receipt(directory, record, "failed", "compute_authorization_revoked", exit_code=0)
            return
        b._save(directory, record, state="publishing", stage="publishing")
        b._publish(staging, target)
        receipt(directory, record, "succeeded", exit_code=0,
                output_sha256=digest(rows), files=len(rows), bytes=size)


def worker(directory, record):
    verify_receipt(record, directory.name)
    try:
        if record.get("compute_started") or record["state"] in ("publishing", "uncertain"):
            unknown(directory, record)
            return
        scope = authorize_record(record)
        recipe = validate(record["source"], record["target"], record["sha256"], scope, record["policy"])
        if (record["compute_repository"] != recipe["repository"]
                or record["compute_workspace"] != digest(recipe["workspace"])):
            b.fail("compute_approval_changed")
        group = cgroup(record["policy"], record["task_id"])
        if not alone(group):
            unknown(directory, record)
            return
        b.Guard(directory, record).check("waiting_resources", force=True)
        scope = authorize_record(record)
        recipe = validate(record["source"], record["target"], record["sha256"], scope, record["policy"])
        run_payload(directory, record, recipe, group)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        if record.get("compute_started"):
            unknown(directory, record)
        else:
            code = str(exc) if type(exc) is b.TaskError else "compute_preflight_failed"
            receipt(directory, record, "cancelled" if code == "cancelled" else "failed", code)
