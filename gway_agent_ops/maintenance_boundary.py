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
import io
import json
import os
from pathlib import Path
import pwd
import stat
import sqlite3
import subprocess
import time

from .dispatch import ISSUE, _private_directory, timestamp


# One bounded observation across dispatch, mailbox and background evidence.
# These are inspection limits, not authorization or a capture lifetime limit.
_OBSERVATION_SECONDS = 30
_EVIDENCE_BYTES = 64 * 1024 * 1024
_EVIDENCE_ENTRIES = 20000
_FILE_BYTES = 16 * 1024 * 1024


class _ObservationBudget:
    def __init__(self):
        self.deadline = time.monotonic() + _OBSERVATION_SECONDS
        self.bytes_left = _EVIDENCE_BYTES
        self.entries_left = _EVIDENCE_ENTRIES

    def expired(self):
        return time.monotonic() >= self.deadline

    def check(self):
        if self.expired():
            raise ValueError("maintenance observation deadline exceeded")

    def entry(self):
        self.check()
        self.entries_left -= 1
        if self.entries_left < 0:
            raise ValueError("maintenance aggregate evidence entry bound exceeded")

    def charge(self, size):
        self.check()
        self.bytes_left -= size
        if self.bytes_left < 0:
            raise ValueError("maintenance aggregate evidence byte bound exceeded")

    def paths(self, folder, limit, *, predicate=lambda path: True):
        """Bound traversal before sorting; count even nonmatching entries."""
        self.check()
        if not os.path.lexists(folder):
            return []
        _private_directory(folder, create=False)
        found = []
        with os.scandir(folder) as entries:
            for entry in entries:
                self.entry()
                path = folder / entry.name
                if predicate(path):
                    if len(found) >= limit:
                        raise ValueError("maintenance evidence directory bound exceeded")
                    found.append(path)
        return sorted(found)

    def read(self, path):
        self.entry()
        _private_directory(path.parent, create=False)
        data = _read(path, self)
        self.check()
        return data

    def json(self, path):
        row = json.loads(self.read(path))
        self.check()
        return row

    def run(self, *args, **kwargs):
        self.entry()
        timeout = min(kwargs.pop("timeout", 5), self.deadline-time.monotonic())
        if timeout <= 0:
            self.check()
            raise ValueError("maintenance observation deadline exceeded")
        try:
            result = subprocess.run(*args, timeout=timeout, **kwargs)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("maintenance supervisor observation timed out") from exc
        # All calls request a fixed property projection, never logs.
        for stream in (result.stdout, result.stderr):
            if stream is not None:
                size = len(stream.encode("utf-8") if isinstance(stream,str) else stream)
                if size > 16384:
                    raise ValueError("maintenance supervisor evidence bound exceeded")
                self.charge(size)
        self.check()
        return result


def _require_owner_uid(expected_uid):
    if (type(expected_uid) is not int or expected_uid < 0
            or os.getuid() != expected_uid or os.geteuid() != expected_uid):
        raise ValueError("exact maintenance owner UID required")


def _canonical_roots(expected_uid, dispatch_root, background_root):
    """Derive the installed roots from the actual account, not caller HOME."""
    from . import dispatch, background
    _require_owner_uid(expected_uid)
    if expected_uid == 0:
        raise ValueError("root is not an installed AgentOps owner")
    try:
        account = pwd.getpwuid(expected_uid)
    except KeyError as exc:
        raise ValueError("maintenance owner account unavailable") from exc
    home = Path(account.pw_dir)
    if (account.pw_uid != expected_uid or not home.is_absolute()
            or home.resolve(strict=True) != home or Path.home() != home
            or not home.is_dir() or home.stat().st_uid != expected_uid):
        raise ValueError("canonical maintenance owner home unavailable")
    state = home / ".local/share/gway-agent-ops"
    expected = state/"dispatch", state/"background"
    if ((dispatch_root, background_root) != expected
            or (dispatch.DEFAULT_STATE, background.STATE) != expected):
        raise ValueError("canonical AgentOps state roots required")


def _directory_identity(path, uid):
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("canonical maintenance directory required")
    _private_directory(path, create=False)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        raise ValueError("unsafe maintenance directory")
    return info.st_dev, info.st_ino


def _file_identity(info, uid):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid
            or info.st_mode & 0o077 or info.st_nlink != 1):
        raise ValueError("unsafe maintenance evidence inode")
    return info.st_dev, info.st_ino


class _OwnerIdentity:
    """Live, local witness of exact named directories and held descriptors.

    Identity checks are not a new lock or release authority. Never reuse
    a saved projection after the originating context has exited.
    """
    def __init__(self, uid, dispatch_root, background_root, *, canonical):
        _require_owner_uid(uid)
        if (dispatch_root == background_root or dispatch_root.is_relative_to(background_root)
                or background_root.is_relative_to(dispatch_root)):
            raise ValueError("maintenance state roots overlap")
        if canonical:
            _canonical_roots(uid, dispatch_root, background_root)
        self.uid = uid
        self.canonical = canonical
        self.dispatch_root = dispatch_root
        self.background_root = background_root
        self.directories = {
            path: _directory_identity(path, uid) for path in (dispatch_root, background_root)
        }
        if self.directories[dispatch_root] == self.directories[background_root]:
            raise ValueError("maintenance state roots share an inode")
        self.files = {}
        self.fds = {}
        self.absent = set()
        self.active = True

    def track_lock(self, path, fd):
        parent = _directory_identity(path.parent, self.uid)
        if self.directories.setdefault(path.parent, parent) != parent:
            raise ValueError("maintenance directory replaced")
        identity = _file_identity(os.fstat(fd), self.uid)
        if _file_identity(path.lstat(),self.uid) != identity or path in self.files:
            raise ValueError("maintenance lock replaced")
        self.files[path] = identity
        self.fds[path] = fd

    def track_mailbox(self, path, identity):
        if identity is None:
            self.absent.add(path)
        else:
            if _file_identity(path.lstat(),self.uid) != identity:
                raise ValueError("maintenance mailbox replaced")
            self.files[path] = identity

    def recheck(self, budget=None):
        if not self.active:
            raise ValueError("maintenance owner context is no longer held")
        _require_owner_uid(self.uid)
        if self.canonical:
            _canonical_roots(self.uid,self.dispatch_root,self.background_root)
        for path,identity in self.directories.items():
            if budget is not None:
                budget.check()
            if _directory_identity(path,self.uid) != identity:
                raise ValueError("maintenance directory replaced")
        for path,identity in self.files.items():
            if budget is not None:
                budget.check()
            if _file_identity(path.lstat(),self.uid) != identity:
                raise ValueError("maintenance evidence inode replaced")
            if path in self.fds and _file_identity(os.fstat(self.fds[path]),self.uid) != identity:
                raise ValueError("maintenance lock descriptor replaced")
        for path in self.absent:
            if os.path.lexists(path):
                raise ValueError("maintenance mailbox appeared")
        def named(path, identity):
            return {"path":str(path),"device":identity[0],"inode":identity[1]}
        fixed = (self.dispatch_root/"requests/submission.lock",
                 self.background_root/"registry.lock",self.background_root/"worker.lock")
        return {"schema":1,"uid":self.uid,"canonical_roots":self.canonical,
                "dispatch_root":named(self.dispatch_root,self.directories[self.dispatch_root]),
                "background_root":named(self.background_root,self.directories[self.background_root]),
                "fixed_locks":[named(path,self.files[path]) for path in fixed],
                "held_lock_count":len(self.fds)}


class _OwnerProof(dict):
    def __init__(self, fields, identity):
        super().__init__(fields)
        self._identity = identity

    def recheck(self):
        """Only valid inside its original held context; not a standalone admission."""
        return self._identity.recheck()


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
        yield fd
    finally:
        os.close(fd)


def _hold_lock(locks, path, *, identity=None, initialize=False):
    fd = locks.enter_context(_existing_lock(path,initialize=initialize))
    if identity is not None:
        identity.track_lock(path,fd)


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


def _hold_producer_locks(root, locks, budget, identity=None):
    for relative in _PRODUCER_LOCKS:
        budget.entry()
        path = root/relative
        # If an optional producer has never run, its canonical lock can be
        # created by that producer at any time. Materialize the same private
        # directory/lock before yielding; never unlink or replace a lock.
        _private_directory(path.parent)
        _hold_lock(locks,path,identity=identity,initialize=True)


@contextmanager
def _held_coordination_mailbox(root, budget):
    """Reuse SQLite's native write transaction, not a new lease/fence.

    The existing mailbox contract uses BEGIN IMMEDIATE even for snapshots,
    and Watchtower exchange can enter it without the submission flock.
    Refuse an uninitialized configured mailbox or unsafe journal state rather
    than creating/migrating a database or performing any reconciliation.
    A database backup still needs its own SQLite capture contract.
    """
    from .coordination import DB, load_config
    import socket
    budget.check()
    config = load_config()
    path = root/DB
    sidecars = tuple(path.with_name(path.name + suffix)
                     for suffix in ("-journal", "-wal", "-shm"))
    if any(os.path.lexists(p) for p in sidecars):
        raise ValueError("coordination mailbox journal requires reconciliation")
    if not os.path.lexists(path):
        if config is not None:
            raise ValueError("configured coordination mailbox unavailable")
        yield None
        return

    if config is None:
        raise ValueError("coordination mailbox configuration unavailable")
    before = path.lstat()
    if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
            or before.st_mode & 0o077 or before.st_nlink != 1):
        raise ValueError("unsafe coordination mailbox")
    budget.charge(before.st_size)
    try:
        db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0)
    except sqlite3.Error as exc:
        raise ValueError("coordination mailbox unavailable") from exc
    try:
        try:
            db.set_progress_handler(lambda: int(budget.expired()), 1000)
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
            budget.check()
            raise ValueError("coordination mailbox writer busy or unavailable") from exc
        budget.check()
        yield (before.st_dev,before.st_ino)
    finally:
        db.close()  # No writes, schema changes or commit in this context.


def _check_workspace_sessions(root, budget):
    paths = budget.paths(root/"workspace-sessions",4096,predicate=lambda p:p.suffix==".json")
    if paths:
        from .workspace_sessions import _read as read_session
        for path in paths:
            if read_session(path,reader=budget.json)["phase"]!="closed":
                raise ValueError("unresolved workspace session evidence")


def _check_quota_probe(root,budget):
    if os.path.lexists(root/"quota-probe.json"):
        from .quota_probe import _load
        row = _load(root,reader=budget.json)
        if row is None or row["phase"]!="released":
            raise ValueError("unresolved quota probe evidence")


def _read(path,budget):
    fd = os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,"rb") as stream:
        st = os.fstat(stream.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or st.st_mode & 0o077 or st.st_nlink != 1 or st.st_size > _FILE_BYTES):
            raise ValueError("unsafe dispatch evidence")
        budget.charge(st.st_size)
        data = stream.read(st.st_size+1)
        after = os.fstat(stream.fileno())
        named = path.lstat()
        if (len(data)!=st.st_size or (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns)
                != (after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns)
                or (st.st_dev,st.st_ino)!=(named.st_dev,named.st_ino)):
            raise ValueError("maintenance evidence changed")
        return data


def _dispatch_identity(record):
    if type(record) is not dict:
        raise ValueError("invalid dispatch evidence")
    ref, at = record["issue"], record["at"]
    if type(ref) is not str or type(at) is not str or timestamp(at) != at:
        raise ValueError("invalid dispatch evidence")
    if not ISSUE.fullmatch(ref):
        raise ValueError("invalid dispatch evidence")
    return ref, at


def _check_dispatch_exit(root, ref, at, accepted, result, budget):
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
        _systemd_inactive(supervisor, runner=budget.run)
        supervised = True

    # A resume is another process generation under the same acceptance.
    # Never substitute the original supervisor or an old report for it.
    resume_path = root/"quota-resumes"/(_key(ref, at)+".json")
    if os.path.lexists(resume_path):
        from .quota_resume import record_for, _inactive
        row = record_for(ref, at, root, reader=budget.json)
        if (row is None or row["phase"] not in ("terminal", "settled", "retired", "released")
                or type(row.get("generation")) is not int or row["generation"] <= 0):
            raise ValueError("dispatch resume cleanup unverified")
        _inactive(row, budget.run)
        supervised = True

    code = result.get("exit_code")
    state = result.get("state")
    observed_exit = type(code) is int and (
        (state == "finished" and code == 0)
        or (state == "codex_failed" and code != 0))
    if not observed_exit and not supervised:
        raise ValueError("dispatch process termination unverified")


def _terminal_observation(root, ref, at, accepted, budget):
    """Project only maintenance-relevant terminal evidence under held locks.

    The acceptance index is read once and strict; do not call the public
    display observer (which may reread a journal, provenance or live progress).
    Reuse the same reporting/retirement validators and precedence.
    """
    from .reporting import _key, _validate_report, validate_retirement
    key = _key(ref, at)+".json"
    release = root/"released"/key
    released = os.path.lexists(release)
    if released:
        record = budget.json(release)
        if (type(record) is not dict or record.get("issue")!=ref
                or record.get("at")!=at or record.get("state")!="released"):
            raise ValueError("invalid release journal")
    elif accepted is None:
        return {"execution_terminal":False}
    folders = ("delivered","retired-report-archives","outbox")
    if not released:
        folders += ("local-reports",)
    for folder in folders:
        budget.check()
        parent = root/folder
        if not os.path.lexists(parent):
            continue
        _private_directory(parent,create=False)
        path = parent/key
        if not os.path.lexists(path):
            continue
        row = budget.json(path)
        report = (validate_retirement(row,ref,at)[0] if folder=="retired-report-archives"
                  else _validate_report(row,ref,at,delivered=folder=="delivered"))
        # Preserve public observation's administrative-release semantics:
        # a report is terminal but a release supplies no observed exit.
        return ({"execution_terminal":True,"state":"released"} if released else
                {"execution_terminal":True,"state":report["status"],"exit_code":report.get("exit_code")})
    return {"execution_terminal":False}


def _check_records(root,budget):
    identities = set()
    accepted = {}
    requests = budget.paths(root/"requests",10000,predicate=lambda p:p.suffix==".json")
    for path in requests:
        identities.add(_dispatch_identity(budget.json(path)))
    ledger = root/"accepted.jsonl"
    if os.path.lexists(ledger):
        for line in io.BytesIO(budget.read(ledger)):
            budget.entry()
            row = json.loads(line)
            identity = _dispatch_identity(row)
            if identity in accepted:
                raise ValueError("duplicate dispatch acceptance evidence")
            accepted[identity] = row
            if len(requests)+len(accepted)>10000:
                raise ValueError("dispatch evidence bound exceeded")
    identities.update(accepted)
    for ref, at in sorted(identities):
        budget.check()
        evidence = accepted.get((ref,at))
        result = _terminal_observation(root,ref,at,evidence,budget)
        if result.get("execution_terminal") is not True:
            raise ValueError("unresolved dispatch evidence")
        _check_dispatch_exit(root,ref,at,evidence,result,budget)
    _check_leases(root, budget)


def _check_leases(root, budget):
    for name in ("repository-leases","distributed-leases","reservation-adapter"):
        budget.check()
        folder = root/name
        if os.path.lexists(folder):
            _private_directory(folder,create=False)
            with os.scandir(folder) as entries:
                if next(entries,None) is not None:
                    raise ValueError("lease evidence requires owner reconciliation")


def _check_orphan_writers(root,budget):
    from .writer_reconciliation import classify
    from .workspace_access import _repo, ACTORS
    from .capacity import repo_lock
    folder=root/"workspace-writers"
    if not os.path.lexists(folder):
        return
    _private_directory(folder,create=False)
    entries=budget.paths(folder,1024)
    for path in entries:
        row=budget.json(path)
        if (type(row) is not dict or row.get("schema")!=1 or row.get("actor") not in ACTORS
                or path.name!=repo_lock(root,_repo(row["repository"])).stem+".json"):
            raise ValueError("invalid orphan writer evidence")
        # Classification never authorizes removing a record. Even a missing
        # process can leave detached descendants with write access.
        raise ValueError("orphan writer reconciliation required: "+classify(row))


@contextmanager
def held_dispatch_boundary(root,*,_budget=None,_identity=None):
    """Existing owner-held gate; no real caller or backup operation exposed."""
    budget = _budget if _budget is not None else _ObservationBudget()
    budget.check()
    root = Path(root)
    if not root.is_absolute() or os.geteuid() != os.getuid():
        raise ValueError("exact local owner required")
    _directory_identity(root,os.getuid())
    _directory_identity(root/"requests",os.getuid())
    with ExitStack() as locks:
        _hold_lock(locks,root/"requests/submission.lock",identity=_identity)
        candidates = budget.paths(root,1024,predicate=lambda p:p.match("execution*.lock"))
        for path in candidates:
            budget.check()
            _hold_lock(locks,path,identity=_identity)
        _hold_producer_locks(root, locks, budget, _identity)
        mailbox = locks.enter_context(_held_coordination_mailbox(root,budget))
        if _identity is not None:
            from .coordination import DB
            _identity.track_mailbox(root/DB,mailbox)
        _check_records(root,budget)
        _check_orphan_writers(root,budget)
        _check_quota_probe(root,budget)
        _check_workspace_sessions(root,budget)
        budget.check()
        yield {"dispatch_gate_held":True,"known_writer_locks_held":True,
               "dispatch_producer_locks_held":True,
               "coordination_mailbox_writer_fenced":True,
               "coordination_mailbox_present":mailbox is not None,
               "dispatch_records_terminal":True,"dispatch_exit_evidence_verified":True,
               "background_covered":False,
               "external_writers_covered":False,"backup_admitted":False}


def _terminal_background_cleanup(row, task_id, budget):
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
        result = budget.run(args,env=env,capture_output=True,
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
        manager = budget.run(["systemctl","--user","show","--property=Version","--value"],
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
    with (group/"cgroup.events").open() as stream:
        raw = stream.read(4097)
    if len(raw)>4096:
        raise ValueError("unit cgroup event evidence exceeds bound")
    events=raw.splitlines()
    fields=[line.split() for line in events]
    values=dict(fields)
    if len(fields)!=len(values) or values.get("populated")!="0":
        raise ValueError("unit descendants remain or cannot be observed")
    after=group.stat()
    if (before.st_dev,before.st_ino)!=(after.st_dev,after.st_ino):
        raise ValueError("unit cgroup replaced")


def _background_json(path,budget):
    def unique(pairs):
        row = {}
        for key,value in pairs:
            if key in row:
                raise ValueError("duplicate background record field")
            row[key]=value
        return row
    def invalid_constant(value):
        raise ValueError("invalid background record number")
    return json.loads(budget.read(path),object_pairs_hook=unique,parse_constant=invalid_constant)


def _check_background_record(directory,budget):
    from .background import maintenance_evidence
    row = _background_json(directory/"record.json",budget)
    launch = maintenance_evidence(row, directory.name)
    if launch=="never_launched":
        # A scheduler-only terminal record cannot have worker output, staging
        # or transfer evidence. Preserve and defer on any unknown artifact.
        has_cancel = False
        for path in budget.paths(directory,3):
            if path.name not in {"record.json","record.lock","cancel.json"}:
                raise ValueError("unexpected background prelaunch evidence")
            has_cancel |= path.name == "cancel.json"
        if has_cancel:
            cancel = _background_json(directory/"cancel.json",budget)
            if type(cancel) is not dict or set(cancel)!={"cancelled"} or cancel["cancelled"] is not True:
                raise ValueError("invalid background cancellation evidence")
    elif launch=="archive_completed":
        # Exact durable owner-worker completion, not an empty unit inventory.
        # No recipe payload can be spawned by this operation.
        pass
    elif launch=="cleanup_required":
        _terminal_background_cleanup(row,directory.name,budget)
    else:
        raise ValueError("unknown background launch evidence")


@contextmanager
def _held_owner_boundary(root, background_root, *, expected_uid, canonical):
    """Shared implementation; noncanonical mode is disposable-test only."""
    from .background import ID
    budget = _ObservationBudget()
    root, background_root = Path(root), Path(background_root)
    identity = _OwnerIdentity(expected_uid,root,background_root,canonical=canonical)
    try:
        with held_dispatch_boundary(root,_budget=budget,_identity=identity) as dispatch, ExitStack() as locks:
            # Never acquire the submission gate from a background lock.
            # Existing scheduler ordering: registry -> worker -> task record.
            _hold_lock(locks,background_root/"registry.lock",identity=identity)
            _hold_lock(locks,background_root/"worker.lock",identity=identity)
            paths = budget.paths(background_root,1024)
            for path in paths:
                budget.check()
                if path.name in ("registry.lock","worker.lock"):
                    continue
                if not ID.fullmatch(path.name):
                    raise ValueError("unknown background state")
                _private_directory(path,create=False)
                _hold_lock(locks,path/"record.lock",identity=identity)
                _check_background_record(path,budget)
            binding = identity.recheck(budget)
            budget.check()
            try:
                yield _OwnerProof({**dispatch,"background_covered":True,
                           "cooperating_workspace_writers_covered":True,
                           "known_background_unit_cleanup_verified":True,
                           "owner_identity":binding,
                           "external_writers_covered":False,"backup_admitted":False},identity)
            finally:
                # Invalidate the witness before any of its locks are released.
                identity.active = False
    finally:
        identity.active = False


@contextmanager
def held_owner_boundary(root, background_root, *, expected_uid):
    """Compose existing owner locks for the exact installed account and roots.

    The outer supervisor must independently bind expected_uid to the trusted
    installation identity and retain its own gates. No alternate roots,
    privilege transfer, new lock, backup admission or real caller is exposed.
    A scheduled but not yet launched task is not idle. Uninstrumented writers
    remain outside proof; defer if they affect required protected resources.
    Recheck the live proof immediately before publishing any candidate; the
    proof is invalid once this context is left.
    """
    with _held_owner_boundary(root,background_root,expected_uid=expected_uid,canonical=True) as proof:
        yield proof
