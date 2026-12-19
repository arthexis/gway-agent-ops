"""Owner-local dispatch/lease maintenance boundary, source-only.

No task execution, network, recovery, release or new lock namespace.
Hold the existing submission lock and known writer locks. This only covers
cooperating dispatch/workspace/lease entrypoints at the same owner/root.
The held owner context also checks background tasks and known process cleanup.
It protects the selected AgentOps state/workspace capture group. Compatible
writers to unrelated resources need not be excluded; this is not proof of a
system-wide write fence or production backup admission.
"""
from contextlib import contextmanager, ExitStack
import fcntl
import json
import os
from pathlib import Path
import stat
import sqlite3
import subprocess

from .dispatch import ISSUE, _private_directory, timestamp
from .observation import observe


@contextmanager
def _existing_lock(path, *, initialize=False):
    flags = os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC
    # Only fixed, already-defined producer lock paths may be initialized.
    if initialize:
        flags |= os.O_CREAT
    fd = os.open(path,flags,0o600)
    try:
        st = os.fstat(fd)
        named = path.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or st.st_mode & 0o077 or st.st_nlink != 1
                or (st.st_dev,st.st_ino) != (named.st_dev,named.st_ino)):
            raise ValueError("unsafe maintenance lock")
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        named = path.lstat()
        if (st.st_dev,st.st_ino) != (named.st_dev,named.st_ino):
            raise ValueError("maintenance lock replaced")
        yield
    finally:
        os.close(fd)


# Autonomous dispatch-state producers do not all enter admission. Their
# existing outer locks protect report/cursor/receipt transitions themselves.
# Sweep/wake locks precede their nested record locks; acquisitions here are
# always nonblocking, including when a producer is waiting on submission.
_PRODUCER_LOCKS = (
    "report.lock",                         # reporting.flush
    "continuations/wake.lock",             # continuation.tick
    "continuations/continuation.lock",     # continuation.persist
    "initial-await-intents/sweep.lock",    # initial_await.sweep
    "quota-resume-recovery.lock",          # quota_resume.sweep
    "quota-resume-scheduler.lock",         # quota_resume.tick
    "quota-probe.lock",                    # quota_probe.tick
    "quota-suspensions/suspension.lock",   # quota_suspension.persist/publish
    "external-watches/sweep.lock",         # external_receipts.sweep
    "external-watches/registry.lock",      # external_receipts.observe/register
    "scoped-continuations/scope.lock",     # scoped_continuation.bind
    "external-lease-sweep.lock",           # external_lease_recovery.sweep
    "distributed-lease-sweep.lock",        # distributed_leases.sweep
    "workspace-session-sweep.lock",        # workspace_sessions.sweep
    "workspace-sessions/registry.lock",   # workspace_sessions transitions
)


def _hold_producer_locks(root, locks):
    for relative in _PRODUCER_LOCKS:
        path = root/relative
        # If an optional producer has never run, its canonical lock can be
        # created by that producer at any time. Materialize the same private
        # directory/lock before yielding; never unlink or replace a lock.
        _private_directory(path.parent)
        locks.enter_context(_existing_lock(path, initialize=True))


@contextmanager
def _held_coordination_mailbox(root):
    """Reuse SQLite's native write transaction, not a new lease/fence.

    The existing mailbox contract uses BEGIN IMMEDIATE even for snapshots,
    and Watchtower exchange can enter it without the submission flock.
    Refuse an uninitialized configured mailbox or unsafe journal state rather
    than creating/migrating a database or performing any reconciliation.
    A database backup still needs its own SQLite capture contract.
    """
    from .coordination import DB, load_config
    import socket
    config = load_config()
    path = root/DB
    sidecars = tuple(path.with_name(path.name + suffix)
                     for suffix in ("-journal", "-wal", "-shm"))
    if any(os.path.lexists(p) for p in sidecars):
        raise ValueError("coordination mailbox journal requires reconciliation")
    if not os.path.lexists(path):
        if config is not None:
            raise ValueError("configured coordination mailbox unavailable")
        yield False
        return

    if config is None:
        raise ValueError("coordination mailbox configuration unavailable")
    before = path.lstat()
    if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
            or before.st_mode & 0o077 or before.st_nlink != 1):
        raise ValueError("unsafe coordination mailbox")
    try:
        db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0)
    except sqlite3.Error as exc:
        raise ValueError("coordination mailbox unavailable") from exc
    try:
        try:
            db.execute("BEGIN IMMEDIATE")
            mode = db.execute("PRAGMA journal_mode").fetchone()
            after = path.lstat()
            if (mode != ("delete",) or any(os.path.lexists(p) for p in sidecars)
                    or (before.st_dev,before.st_ino)!=(after.st_dev,after.st_ino)):
                raise ValueError("coordination mailbox capture unconfirmed")
            expected = (config["epoch"],socket.gethostname(),json.dumps(sorted(config["members"])))
            rows = db.execute("SELECT epoch,node,members FROM meta LIMIT 2").fetchall()
            if rows != [expected]:
                raise ValueError("coordination mailbox identity changed")
            # Pending/reserved/terminal-but-unreleased intents remain owner
            # evidence, even when a local request or lease file is missing.
            # Unknown legacy schemas fail closed; do not migrate them here.
            for table in ("intents", "external_intents", "quota_intents"):
                if db.execute("SELECT 1 FROM " + table +
                              " WHERE state IS NULL OR state NOT IN ('released','replayed') LIMIT 1").fetchone():
                    raise ValueError("unresolved coordination mailbox evidence")
        except sqlite3.Error as exc:
            raise ValueError("coordination mailbox writer busy or unavailable") from exc
        yield True
    finally:
        db.close()  # No writes, schema changes or commit in this context.


def _check_workspace_sessions(root):
    paths = sorted((root/"workspace-sessions").glob("*.json"))
    if len(paths)>4096:
        raise ValueError("workspace session evidence bound exceeded")
    if paths:
        from .workspace_sessions import _read as read_session
        for path in paths:
            if read_session(path)["phase"]!="closed":
                raise ValueError("unresolved workspace session evidence")


def _check_quota_probe(root):
    if os.path.lexists(root/"quota-probe.json"):
        from .quota_probe import _load
        row = _load(root)
        if row is None or row["phase"]!="released":
            raise ValueError("unresolved quota probe evidence")


def _read(path):
    fd = os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,"rb") as stream:
        st = os.fstat(stream.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or st.st_mode & 0o077 or st.st_nlink != 1 or st.st_size > 16*1024*1024):
            raise ValueError("unsafe dispatch evidence")
        return stream.read(16*1024*1024+1)


def _dispatch_identity(record):
    if type(record) is not dict:
        raise ValueError("invalid dispatch evidence")
    ref, at = record["issue"], record["at"]
    if type(ref) is not str or type(at) is not str or timestamp(at) != at:
        raise ValueError("invalid dispatch evidence")
    if not ISSUE.fullmatch(ref):
        raise ValueError("invalid dispatch evidence")
    return ref, at


def _check_dispatch_exit(root, ref, at, accepted, result):
    """Require positive exit evidence, not merely a terminal reporting state.

    A normal observed return code proves the cooperating invocation's Codex
    process returned. It does not attest detached descendants or external
    effects. Where an exact supervisor is recorded, require its independent
    cleanup evidence as well, even for a report with an integer exit code.
    """
    from .direct_recovery import direct_supervision, _systemd_inactive
    from .reporting import _key

    if accepted is None:
        raise ValueError("dispatch acceptance evidence unavailable")
    supervised = False
    if "direct_supervisor" in accepted:
        supervisor = accepted["direct_supervisor"]
        if (type(supervisor) is not dict
                or type(supervisor.get("invocation_id")) is not str
                or type(supervisor.get("cgroup")) is not str
                or direct_supervision(ref, at, invocation=supervisor["invocation_id"],
                    cgroup_text="0::" + supervisor["cgroup"]) != supervisor):
            raise ValueError("invalid dispatch supervisor evidence")
        _systemd_inactive(supervisor, runner=subprocess.run)
        supervised = True

    # A resume is another process generation under the same acceptance.
    # Never substitute the original supervisor or an old report for it.
    resume_path = root/"quota-resumes"/(_key(ref, at)+".json")
    if os.path.lexists(resume_path):
        from .quota_resume import record_for, _inactive
        row = record_for(ref, at, root)
        if (row is None or row["phase"] not in ("terminal", "settled", "retired", "released")
                or type(row.get("generation")) is not int or row["generation"] <= 0):
            raise ValueError("dispatch resume cleanup unverified")
        _inactive(row, subprocess.run)
        supervised = True

    code = result.get("exit_code")
    state = result.get("state")
    observed_exit = type(code) is int and (
        (state == "finished" and code == 0)
        or (state == "codex_failed" and code != 0))
    if not observed_exit and not supervised:
        raise ValueError("dispatch process termination unverified")


def _check_records(root):
    identities = set()
    accepted = {}
    records = []
    for path in sorted((root/"requests").glob("*.json")):
        records.append(json.loads(_read(path)))
    ledger = root/"accepted.jsonl"
    if os.path.lexists(ledger):
        for line in _read(ledger).splitlines():
            row = json.loads(line)
            identity = _dispatch_identity(row)
            # A second acceptance cannot be silently selected as authority.
            if identity in accepted:
                raise ValueError("duplicate dispatch acceptance evidence")
            accepted[identity] = row
    if len(records)+len(accepted)>10000:
        raise ValueError("dispatch evidence bound exceeded")
    for record in records:
        identities.add(_dispatch_identity(record))
    identities.update(accepted)
    for ref, at in sorted(identities):
        result = observe(ref, at, state_dir=root)
        # Capacity release, suspension and elapsed leases do not prove exit.
        # A terminal report is not sufficient either (e.g. audit timeout).
        if result.get("execution_terminal") is not True:
            raise ValueError("unresolved dispatch evidence")
        _check_dispatch_exit(root, ref, at, accepted.get((ref, at)), result)
    # Presence of a lease record is conservative even if expired. A trusted
    # owner must reconcile through existing APIs before a maintenance attempt.
    for name in ("repository-leases","distributed-leases","reservation-adapter"):
        folder = root/name
        if os.path.lexists(folder):
            _private_directory(folder,create=False)
            if any(folder.iterdir()):
                raise ValueError("lease evidence requires owner reconciliation")


def _check_orphan_writers(root):
    from .writer_reconciliation import classify
    from .workspace_access import _repo, ACTORS
    from .capacity import repo_lock
    folder=root/"workspace-writers"
    if not os.path.lexists(folder):
        return
    _private_directory(folder,create=False)
    entries=sorted(folder.iterdir())
    if len(entries)>1024:
        raise ValueError("writer evidence bound exceeded")
    for path in entries:
        row=json.loads(_read(path))
        if (type(row) is not dict or row.get("schema")!=1 or row.get("actor") not in ACTORS
                or path.name!=repo_lock(root,_repo(row["repository"])).stem+".json"):
            raise ValueError("invalid orphan writer evidence")
        # Classification never authorizes removing a record. Even a missing
        # process can leave detached descendants with write access.
        raise ValueError("orphan writer reconciliation required: "+classify(row))


@contextmanager
def held_dispatch_boundary(root):
    """Existing owner-held gate; no real caller or backup operation exposed."""
    root = Path(root)
    if not root.is_absolute() or os.geteuid() != os.getuid():
        raise ValueError("exact local owner required")
    _private_directory(root,create=False)
    _private_directory(root/"requests",create=False)
    with ExitStack() as locks:
        locks.enter_context(_existing_lock(root/"requests/submission.lock"))
        candidates = sorted(set(root.glob("execution*.lock")))
        if len(candidates)>1024:
            raise ValueError("writer lock bound exceeded")
        for path in candidates:
            locks.enter_context(_existing_lock(path))
        _hold_producer_locks(root, locks)
        mailbox = locks.enter_context(_held_coordination_mailbox(root))
        _check_records(root)
        _check_orphan_writers(root)
        _check_quota_probe(root)
        _check_workspace_sessions(root)
        yield {"dispatch_gate_held":True,"known_writer_locks_held":True,
               "dispatch_producer_locks_held":True,
               "coordination_mailbox_writer_fenced":True,
               "coordination_mailbox_present":mailbox,
               "dispatch_records_terminal":True,"dispatch_exit_evidence_verified":True,
               "background_covered":False,
               "external_writers_covered":False,"backup_admitted":False}


def _terminal_background_cleanup(row, task_id):
    """Reconcile the exact existing unit, with positive producer evidence.

    Loaded units require the same independently empty cgroup as before.
    A collected compute unit has no cgroup to inspect: the historical
    receipt must positively establish execution returned and its cleanup
    was verified by the compute worker. A manager absence observation alone
    (including an unavailable user bus) is never proof of retirement.
    """
    from .background_compute import verify_receipt
    from .background import systemd_user_environment
    compute = row["operation"] == "compute"
    if compute:
        verify_receipt(row, task_id)
    elif not row.get("launch_attempts", 0):
        raise ValueError("noncompute launch cleanup not proven")
    unit = "gway-background-" + task_id + ".service"
    props = ("Id", "LoadState", "ActiveState", "SubState", "MainPID",
             "ControlPID", "ControlGroup", "KillMode", "NoNewPrivileges",
             "Restart", "InvocationID")
    args = ["systemctl","--user","show",unit,
            "--property=" + ",".join(props)]
    env = systemd_user_environment()

    def observation():
        result = subprocess.run(args,env=env,capture_output=True,
                                text=True,timeout=5,check=False)
        if not isinstance(result.stdout,str) or len(result.stdout)>16384:
            raise ValueError("unit observation exceeds bound")
        values = {}
        for line in result.stdout.splitlines():
            key, separator, value = line.partition("=")
            if not separator or key not in props or key in values:
                raise ValueError("invalid unit properties")
            values[key] = value
        if values.get("Id") != unit:
            raise ValueError("unit identity unavailable")
        if values.get("LoadState")=="not-found":
            # systemctl may return 1 for a missing unit; require an explicit
            # exact-unit observation rather than trusting the return code.
            if (result.returncode not in (0,1)
                    or (values.get("ActiveState"),values.get("SubState")) != ("inactive","dead")
                    or values.get("MainPID","0")!="0" or values.get("ControlPID","0")!="0"
                    or values.get("ControlGroup","")!=""
                    or values.get("InvocationID","") not in ("","0"*32)):
                raise ValueError("collected unit cleanup unconfirmed")
            return values,None
        if (result.returncode != 0 or values.get("LoadState")!="loaded"
                or (values.get("ActiveState"),values.get("SubState")) not in
                    (("inactive","dead"),("failed","failed"))
                or values.get("MainPID")!="0" or values.get("ControlPID")!="0"
                or values.get("KillMode")!="control-group" or values.get("Restart")!="no"
                or (compute and values.get("NoNewPrivileges")!="yes")):
            raise ValueError("unit cleanup unconfirmed")
        group = values.get("ControlGroup","")
        if (not group.startswith("/") or group.endswith("/") or
                any(p in ("",".","..") for p in group[1:].split("/"))
                or Path(group).name!=unit):
            raise ValueError("unit cgroup identity unavailable")
        return values,Path("/sys/fs/cgroup")/group[1:]

    first,group=observation()
    if group is None:
        # Existing compute.run_payload emits an exit_code-bearing terminal
        # receipt only after waiting for the payload, closing its pipes and
        # successfully checking/reaping descendants in its verified cgroup.
        # Preflight receipts (no exit code), crashes, and legacy archive
        # scheduler terminals are not sufficient. All cooperating workers
        # and launches are fenced by the original outer locks here.
        proof = row.get("compute_receipt",{})
        if (not compute or row.get("compute_started") is not True
                or type(proof.get("exit_code")) is not int
                or proof.get("cleanup_verified") is not True):
            raise ValueError("collected unit retirement evidence unavailable")
        manager = subprocess.run(["systemctl","--user","show","--property=Version","--value"],
                                 env=env,capture_output=True,text=True,timeout=5,check=False)
        if (manager.returncode or not isinstance(manager.stdout,str)
                or not manager.stdout.strip() or len(manager.stdout)>1024):
            raise ValueError("background manager unavailable")
        if observation() != (first,None):
            raise ValueError("unit observation changed")
        return
    _empty_unit_cgroup(group)
    second,rechecked=observation()
    if first!=second or group!=rechecked:
        raise ValueError("unit observation changed")
    _empty_unit_cgroup(group)

def _empty_unit_cgroup(group):
    # No signaling, cleanup mutation or process enumeration outside this unit.
    if group.resolve(strict=True)!=group:
        raise ValueError("unsafe cgroup path")
    before=group.stat()
    events=(group/"cgroup.events").read_text().splitlines()
    fields=[line.split() for line in events]
    values=dict(fields)
    if len(fields)!=len(values) or values.get("populated")!="0":
        raise ValueError("unit descendants remain or cannot be observed")
    after=group.stat()
    if (before.st_dev,before.st_ino)!=(after.st_dev,after.st_ino):
        raise ValueError("unit cgroup replaced")


def _background_json(path):
    def unique(pairs):
        row = {}
        for key,value in pairs:
            if key in row:
                raise ValueError("duplicate background record field")
            row[key]=value
        return row
    def invalid_constant(value):
        raise ValueError("invalid background record number")
    return json.loads(_read(path),object_pairs_hook=unique,parse_constant=invalid_constant)


def _check_background_record(directory):
    from .background import maintenance_evidence
    row = _background_json(directory/"record.json")
    launch = maintenance_evidence(row, directory.name)
    if launch=="never_launched":
        # A scheduler-only terminal record cannot have worker output, staging
        # or transfer evidence. Preserve and defer on any unknown artifact.
        has_cancel = False
        for path in directory.iterdir():
            if path.name not in {"record.json","record.lock","cancel.json"}:
                raise ValueError("unexpected background prelaunch evidence")
            has_cancel |= path.name == "cancel.json"
        if has_cancel:
            cancel = _background_json(directory/"cancel.json")
            if type(cancel) is not dict or set(cancel)!={"cancelled"} or cancel["cancelled"] is not True:
                raise ValueError("invalid background cancellation evidence")
    elif launch=="archive_completed":
        # Exact durable owner-worker completion, not an empty unit inventory.
        # No recipe payload can be spawned by this operation.
        pass
    elif launch=="cleanup_required":
        _terminal_background_cleanup(row,directory.name)
    else:
        raise ValueError("unknown background launch evidence")


@contextmanager
def held_owner_boundary(root, background_root):
    """Compose existing dispatch and background locks, not a new authority.

    The caller must be the installed owner and independently prove the
    canonical roots. A scheduled but not yet launched task is not idle.
    Uninstrumented shell writers and detached descendants remain outside proof.
Defer if they affect a required protected resource without a verified capture
contract; no global writer-exclusion requirement is imposed.
    """
    from .background import ID
    background_root = Path(background_root)
    if not background_root.is_absolute():
        raise ValueError("absolute background root required")
    _private_directory(background_root,create=False)
    with held_dispatch_boundary(root) as dispatch, ExitStack() as locks:
        # Existing scheduler ordering: registry -> worker -> task record.
        locks.enter_context(_existing_lock(background_root/"registry.lock"))
        locks.enter_context(_existing_lock(background_root/"worker.lock"))
        paths = sorted(background_root.iterdir())
        if len(paths)>1024:
            raise ValueError("background evidence bound exceeded")
        for path in paths:
            if path.name in ("registry.lock","worker.lock"):
                continue
            if not ID.fullmatch(path.name):
                raise ValueError("unknown background state")
            _private_directory(path,create=False)
            locks.enter_context(_existing_lock(path/"record.lock"))
            _check_background_record(path)
        yield {**dispatch,"background_covered":True,
               "cooperating_workspace_writers_covered":True,
               "known_background_unit_cleanup_verified":True,
               "external_writers_covered":False,"backup_admitted":False}
