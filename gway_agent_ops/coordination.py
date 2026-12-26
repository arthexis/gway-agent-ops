"""Node-local durable mailbox for Watchtower's pinned internal pull protocol.

No GitHub API, network listener or credential. A granted reservation remains
exclusive for its invocation identity until exact local terminal evidence is committed.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import stat

from .dispatch import DEFAULT_STATE, ISSUE, Busy, timestamp, _private_directory
from .submission_states import DEFERRED

CONFIG = Path("/etc/gway-agent-ops/coordination.json")
CANARY_CONFIG = Path("/etc/gway-agent-ops/coordination-canary.json")
CANARY_ROOT = DEFAULT_STATE.parent/"coordination-canary"
HEX = re.compile(r"[a-f0-9]{64}\Z")
TOKEN = re.compile(r"[a-f0-9]{32}\Z")
NODE = re.compile(r"gway-[0-9]{3}\Z")
MAX_HISTORY = 100000
MAX_BATCH = 32
DB = "watchtower-coordination.sqlite3"


class CoordinationError(ValueError):
    code = "coordination_unavailable"


def require(ok):
    if not ok:
        raise CoordinationError("coordination_unavailable")


def matches(pattern,value):
    return type(value) is str and pattern.fullmatch(value) is not None


def keys(ref,at):
    require(matches(ISSUE,ref))
    hash_ = lambda s: hashlib.sha256(s.encode()).hexdigest()
    return hash_(ref.split("#",1)[0].casefold()),hash_(ref.casefold()+"\n"+timestamp(at))


def issue_key(ref):
    require(matches(ISSUE,ref))
    return hashlib.sha256(("gway-issue-reservation-v1\n"+ref.casefold()).encode()).hexdigest()


def isolated_issue_workspaces():
    config = load_config()
    return bool(config and config.get("issue_reservations") is True)


def load_config(path=CONFIG,*,node=None):
    try:
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd,"rb") as stream:
        info=os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid==0 and not info.st_mode&0o022
                and info.st_nlink==1 and info.st_size<=4096)
        data=json.loads(stream.read(4097))
    require(type(data) is dict and {"schema","epoch","members","general_pickup_accepted"} <= set(data) <= {"schema","epoch","members","general_pickup_accepted","external_repository_leases","quota_probe_coordination","explicit_mcp_local_admission","issue_reservations"}
            and type(data.get("external_repository_leases", False)) is bool
            and type(data.get("quota_probe_coordination", False)) is bool
            and type(data.get("explicit_mcp_local_admission", False)) is bool
            and type(data.get("issue_reservations", False)) is bool
            and data["schema"]==1 and matches(TOKEN,data["epoch"])
            and type(data["members"]) is list and 1<=len(data["members"])<=32
            and all(matches(NODE,n) for n in data["members"])
            and len(set(data["members"]))==len(data["members"])
            and (node or socket.gethostname()) in data["members"]
            and type(data["general_pickup_accepted"]) is bool)
    return data


def external_keys(repository, nonce):
    from .workspace_access import _repo
    repository = _repo(repository)
    require(matches(HEX, nonce))
    hash_ = lambda s: hashlib.sha256(s.encode()).hexdigest()
    return hash_(repository), hash_("gway-external-repository-v1\n"+repository+"\n"+nonce)


def quota_keys(account,nonce):
    require(matches(HEX,account) and matches(HEX,nonce))
    hash_ = lambda value: hashlib.sha256(value.encode()).hexdigest()
    return hash_("gway-quota-probe-account-v1\n"+account),hash_("gway-quota-probe-v1\n"+account+"\n"+nonce)


def _claim(row):
    return {k:row[k] for k in ("identity","node","token")}


class Mailbox:
    def __init__(self,root,config,*,node=None):
        self.root=Path(root)
        self.path=self.root/DB
        self.config=config
        self.node=node or socket.gethostname()
        require(self.node in config["members"])

    @contextmanager
    def tx(self):
        _private_directory(self.root)
        try:
            fd=os.open(self.path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        info=self.path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid==os.geteuid()
                and not info.st_mode&0o077 and info.st_nlink==1)
        db=sqlite3.connect(self.path,timeout=5)
        db.row_factory=sqlite3.Row
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS meta(epoch TEXT,node TEXT,members TEXT)")
            db.execute("""CREATE TABLE IF NOT EXISTS intents(
                        identity TEXT PRIMARY KEY, repo TEXT NOT NULL, token TEXT NOT NULL,
                        node TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN
                          ('pending','reserved','terminal','released','replayed')),
                        ref TEXT NOT NULL, at TEXT NOT NULL)""")
            if "issue_key" not in {r[1] for r in db.execute("PRAGMA table_info(intents)")}:
                db.execute("ALTER TABLE intents ADD COLUMN issue_key TEXT")
            meta=(self.config["epoch"],self.node,json.dumps(sorted(self.config["members"])))
            rows=[tuple(r) for r in db.execute("SELECT epoch,node,members FROM meta")]
            if not rows:
                require(db.execute("SELECT count(*) FROM intents").fetchone()[0]==0)
                db.execute("INSERT INTO meta VALUES (?,?,?)",meta)
            else:
                require(rows==[meta])
            # Legacy per-repo index is no longer an admission authority.
            # Keep all rows and exact invocation identity constraints.
            db.execute("DROP INDEX IF EXISTS active_repo")
            db.execute("""CREATE TABLE IF NOT EXISTS intent_contention(
                        identity TEXT PRIMARY KEY)""")
            db.execute("""CREATE TABLE IF NOT EXISTS external_intents(
                        identity TEXT PRIMARY KEY, repo TEXT NOT NULL, token TEXT NOT NULL,
                        node TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN
                          ('pending','reserved','terminal','released','replayed')),
                        repository TEXT NOT NULL, nonce TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS quota_intents(
                identity TEXT PRIMARY KEY, repo TEXT NOT NULL, token TEXT NOT NULL,
                node TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN
                ('pending','reserved','terminal','released','replayed')),
                outcome TEXT)""")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def reserve(self,ref,at):
        _, claim = self.submission(ref,at)
        return claim

    def submission(self,ref,at,*,create=True,exact_ref=False):
        """Status and private claim, atomically bound to this mailbox identity."""
        at=timestamp(at)
        repo,identity=keys(ref,at)
        with self.tx() as db:
            row=db.execute("SELECT * FROM intents WHERE identity=?",(identity,)).fetchone()
            if row is not None:
                require((row["repo"],row["node"])==(repo,self.node))
                if exact_ref and row["ref"]!=ref:
                    return "identity_owned", None
                if row["state"]=="reserved":
                    return "reserved", _claim(row)
                if row["state"]!="pending":
                    return row["state"], None
                busy=db.execute("SELECT 1 FROM intent_contention WHERE identity=?",
                                (identity,)).fetchone()
                return ("contended" if busy else "pending"), None
            if not create:
                return "absent", None
            require(db.execute("SELECT count(*) FROM intents").fetchone()[0] +
                    db.execute("SELECT count(*) FROM external_intents").fetchone()[0]<MAX_HISTORY)
            require(db.execute("SELECT 1 FROM external_intents WHERE identity=?", (identity,)).fetchone() is None)
            # Preserve old labels for settlement, never request new issue exclusivity.
            db.execute("INSERT INTO intents(identity,repo,token,node,state,ref,at) "
                       "VALUES (?,?,?,?,'pending',?,?)",
                       (identity,repo,secrets.token_hex(16),self.node,ref,at))
        return "pending", None

    def verify(self,ref,at,claim):
        repo,identity=keys(ref,at)
        with self.tx() as db:
            row=db.execute("SELECT * FROM intents WHERE identity=?",(identity,)).fetchone()
            require(row is not None and row["repo"]==repo and row["state"]=="reserved"
                    and _claim(row)==claim)
        return True

    def terminal(self,ref,at,claim):
        repo,identity=keys(ref,at)
        with self.tx() as db:
            row=db.execute("SELECT * FROM intents WHERE identity=?",(identity,)).fetchone()
            require(row is not None and row["repo"]==repo and _claim(row)==claim
                    and row["state"] in ("reserved","terminal","released"))
            if row["state"]=="reserved":
                db.execute("UPDATE intents SET state='terminal' WHERE identity=?",(identity,))

    def external_submission(self, repository, nonce, *, create=True):
        """Trusted adapter primitive, not an operator command or execution grant."""
        from .workspace_access import _repo
        repository = _repo(repository)
        repo, identity = external_keys(repository, nonce)
        with self.tx() as db:
            row = db.execute("SELECT * FROM external_intents WHERE identity=?", (identity,)).fetchone()
            if row is not None:
                require((row["repo"],row["node"],row["repository"],row["nonce"]) ==
                        (repo,self.node,repository,nonce))
                if row["state"] == "reserved":
                    return "reserved", {**_claim(row), "kind":"external_repository"}
                if row["state"] != "pending":
                    return row["state"], None
                busy = db.execute("SELECT 1 FROM intent_contention WHERE identity=?", (identity,)).fetchone()
                return ("contended" if busy else "pending"), None
            if not create:
                return "absent", None
            require(self.config.get("external_repository_leases", False) is True)
            require(db.execute("SELECT count(*) FROM external_intents").fetchone()[0] +
                    db.execute("SELECT count(*) FROM intents").fetchone()[0] < MAX_HISTORY)
            require(db.execute("SELECT 1 FROM intents WHERE identity=?", (identity,)).fetchone() is None)
            db.execute("INSERT INTO external_intents VALUES (?,?,?,?,'pending',?,?)",
                       (identity,repo,secrets.token_hex(16),self.node,repository,nonce))
        return "pending", None

    def read_external_state(self, repository, nonce):
        """Observe an existing mailbox without creating it or taking a write transaction."""
        repo, identity = external_keys(repository, nonce)
        _private_directory(self.root, create=False)
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            raise CoordinationError("coordination_unavailable") from None
        try:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                    and not info.st_mode & 0o077 and info.st_nlink == 1)
            # This mailbox uses rollback journals. Refuse WAL here: a SQLite
            # reader could otherwise initialize shared-memory sidecars.
            header = os.pread(fd, 20, 0)
            require(header[:16] == b"SQLite format 3\x00" and header[18:20] == b"\x01\x01")
            db = sqlite3.connect(self.path.absolute().as_uri() + "?mode=ro",
                                 uri=True, timeout=0.5)
            try:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
                meta = (self.config["epoch"], self.node, json.dumps(sorted(self.config["members"])))
                rows = [tuple(row) for row in db.execute("SELECT epoch,node,members FROM meta LIMIT 2")]
                require(rows == [meta])
                row = db.execute(
                    "SELECT repo,node,repository,nonce,state FROM external_intents WHERE identity=?",
                    (identity,),
                ).fetchone()
                if row is None:
                    return "absent"
                require((row["repo"], row["node"], row["repository"], row["nonce"]) ==
                        (repo, self.node, repository, nonce))
                state = row["state"]
                require(state in ("pending", "reserved", "terminal", "released", "replayed"))
                if state != "pending":
                    return state
                busy = db.execute("SELECT 1 FROM intent_contention WHERE identity=?",
                                  (identity,)).fetchone()
                return "contended" if busy else "pending"
            finally:
                db.close()
        except sqlite3.Error:
            raise CoordinationError("coordination_unavailable") from None
        finally:
            os.close(fd)

    def external_verify(self, repository, nonce, claim):
        repo, identity = external_keys(repository, nonce)
        with self.tx() as db:
            row = db.execute("SELECT * FROM external_intents WHERE identity=?", (identity,)).fetchone()
            require(row is not None and row["repo"] == repo and row["node"] == self.node
                    and row["state"] == "reserved"
                    and {**_claim(row), "kind":"external_repository"} == claim)
        return True

    def external_terminal(self, repository, nonce, claim):
        """Only call after exact local release/preservation evidence is durable."""
        repo, identity = external_keys(repository, nonce)
        with self.tx() as db:
            row = db.execute("SELECT * FROM external_intents WHERE identity=?", (identity,)).fetchone()
            require(row is not None and row["repo"] == repo and row["node"] == self.node
                    and row["state"] in ("reserved","terminal","released")
                    and {**_claim(row), "kind":"external_repository"} == claim)
            if row["state"] == "reserved":
                db.execute("UPDATE external_intents SET state='terminal' WHERE identity=?", (identity,))

    def withdraw_probe(self,account,nonce):
        """Called under the probe lock only before starting an RPC."""
        repo,ident=quota_keys(account,nonce)
        with self.tx() as db:
            row=db.execute("SELECT * FROM quota_intents WHERE identity=?",(ident,)).fetchone()
            require(row is not None and row["repo"]==repo and row["node"]==self.node)
            if row["state"] in ("pending","reserved"):
                # A confirmed authorization has an exact remote token.
                # Every relay accepts its ordinary unknown terminal receipt.
                # If the grant reply was lost, only an explicit withdrawal
                # can safely close a possibly nonexistent remote record.
                outcome = "unknown" if row["state"] == "reserved" else "withdraw"
                db.execute("UPDATE quota_intents SET state='terminal', outcome=? WHERE identity=?",(outcome,ident))
                db.execute("DELETE FROM intent_contention WHERE identity=?",(ident,))
                return False
            require(row["outcome"] in ("withdraw","unknown") and row["state"] in ("terminal","released"))
            return row["state"]=="released"

    def quota_submission(self,account,nonce,*,create=True):
        repo,ident=quota_keys(account,nonce)
        with self.tx() as db:
            row=db.execute("SELECT * FROM quota_intents WHERE identity=?",(ident,)).fetchone()
            if row:
                require(row["repo"]==repo and row["node"]==self.node)
                if row["state"]=="reserved":
                    return "reserved",{**_claim(row),"kind":"quota_probe"}
                if row["state"]=="pending":
                    busy=db.execute("SELECT 1 FROM intent_contention WHERE identity=?",(ident,)).fetchone()
                    return ("contended" if busy else "pending"),None
                return row["state"],None
            if not create:
                return "absent",None
            if self.config.get("quota_probe_coordination") is not True:
                from . import scoped_continuation as scoped
                scope=scoped.config()
                require(scope is not None and scope["epoch"]==self.config["epoch"]
                        and (scope["account"],scope["probe_nonce"])==(account,nonce)
                        and scoped.bound(self.root,scope["issue"],scope["at"])==scope)
            require(db.execute("SELECT count(*) FROM quota_intents").fetchone()[0]<MAX_HISTORY)
            require(not any(db.execute("SELECT 1 FROM "+table+" WHERE identity=?",(ident,)).fetchone()
                            for table in ("intents","external_intents")))
            db.execute("INSERT INTO quota_intents VALUES (?,?,?,?,'pending',NULL)",
                       (ident,repo,secrets.token_hex(16),self.node))
            return "pending",None

    def quota_terminal(self,account,nonce,claim,outcome):
        repo,ident=quota_keys(account,nonce)
        require(outcome in ("eligible","denied","unknown"))
        with self.tx() as db:
            row=db.execute("SELECT * FROM quota_intents WHERE identity=?",(ident,)).fetchone()
            require(row is not None and row["repo"]==repo and row["node"]==self.node
                    and {**_claim(row),"kind":"quota_probe"}==claim)
            if row["state"]=="reserved":
                db.execute("UPDATE quota_intents SET state='terminal',outcome=? WHERE identity=?",(outcome,ident))
            else:
                require(row["state"] in ("terminal","released") and row["outcome"]==outcome)

    def snapshot(self):
        with self.tx() as db:
            # Terminal releases first, then pending requests. Reserved rows
            # need no refresh; there is no lease and no expiry.
            rows=db.execute("""SELECT repo,identity,token,state,kind,outcome,issue_key FROM (
                SELECT repo,identity,token,state,'issue' AS kind,rowid AS seq,NULL AS outcome,issue_key FROM intents
                UNION ALL SELECT repo,identity,token,state,'external_repository' AS kind,rowid AS seq,NULL AS outcome,NULL AS issue_key FROM external_intents
                UNION ALL SELECT repo,identity,token,state,'quota_probe' AS kind,rowid AS seq,outcome,NULL AS issue_key FROM quota_intents
                ) WHERE state IN ('pending','terminal')
                ORDER BY CASE state WHEN 'terminal' THEN 0 ELSE 1 END,seq,kind LIMIT ?""",(MAX_BATCH,)).fetchall()
            result=[]
            for row in rows:
                item=dict(row)
                if item["issue_key"] is None:
                    del item["issue_key"]
                if item["kind"]=="issue":
                    del item["kind"]
                if item.get("kind")!="quota_probe" or item["state"]!="terminal":
                    del item["outcome"]
                if item.get("outcome")=="withdraw":
                    item.update(withdraw=True,outcome="unknown")
                result.append(item)
        # Demand reads durable acceptance and may open its own transaction.
        # Never assert an issue from configuration alone.
        if not self.config.get("quota_probe_coordination", False):
            for item in result:
                if item.get("kind") == "quota_probe" and item["state"] == "pending":
                    from . import scoped_continuation as scoped
                    scope = scoped.demand(self.root)
                    if (scope is not None and scope["epoch"] == self.config["epoch"]
                            and quota_keys(scope["account"],scope["probe_nonce"]) ==
                                (item["repo"],item["identity"])):
                        item["issue_identity"] = keys(scope["issue"],scope["at"])[1]
        return result

    def apply(self,rows):
        require(type(rows) is list and len(rows)<=MAX_BATCH)
        require(all(type(r) is dict and (set(r)=={"repo","identity","token","state"}
                    or (set(r)=={"repo","identity","token","state","issue_key"} and matches(HEX,r["issue_key"]))
                    or (set(r)=={"repo","identity","token","state","kind"} and r["kind"]=="external_repository")
                    or (r.get("kind")=="quota_probe" and set(r)=={"repo","identity","token","state","kind"} | ({"outcome"} if r.get("state")=="released" else set())
                        and (r.get("state")!="released" or r["outcome"] in ("eligible","denied","unknown"))))
                    and matches(HEX,r["repo"]) and matches(HEX,r["identity"])
                    and matches(TOKEN,r["token"]) and r["state"] in
                    ("reserved","busy","replayed","released") for r in rows))
        require(len({r["identity"] for r in rows})==len(rows))
        with self.tx() as db:
            for decision in rows:
                table = {"external_repository":"external_intents","quota_probe":"quota_intents"}.get(decision.get("kind"),"intents")
                row=db.execute(f"SELECT * FROM {table} WHERE identity=?",(decision["identity"],)).fetchone()
                require(row is not None and row["repo"]==decision["repo"] and row["token"]==decision["token"])
                if table=="intents":
                    require(row["issue_key"]==decision.get("issue_key"))
                state=decision["state"]
                # Delayed grant or busy response cannot resurrect terminal work.
                if state=="released":
                    require(row["state"] in ("terminal","released"))
                    if table=="quota_intents":
                        require(("unknown" if row["outcome"]=="withdraw" else row["outcome"])==decision["outcome"])
                    db.execute(f"UPDATE {table} SET state='released' WHERE identity=?",(row["identity"],))
                elif row["state"]=="pending" and state in ("reserved","replayed"):
                    db.execute(f"UPDATE {table} SET state=? WHERE identity=?",(state,row["identity"]))
                    db.execute("DELETE FROM intent_contention WHERE identity=?",(row["identity"],))
                elif row["state"]=="pending" and state=="busy":
                    db.execute("INSERT OR IGNORE INTO intent_contention VALUES (?)",(row["identity"],))
                elif row["state"]=="reserved" and state=="replayed":
                    # Contradictory central result blocks, rather than guessing.
                    raise CoordinationError("coordination_unavailable")
        return len(rows)


def configured(root=DEFAULT_STATE):
    config=load_config()
    if config is None:
        # Removing configuration cannot bypass a previously enrolled mailbox.
        path=Path(root)/DB
        require(not path.exists() and not path.is_symlink())
        return None
    return Mailbox(root,config)


def independent_dispatch(box):
    """Ordinary invocations need only local workspace and launch authority."""
    return box is not None


def verify_acceptance(box, ref, at, accepted):
    """Use the durable acceptance route; never convert a legacy claim."""
    require(accepted.get("issue") == ref and accepted.get("at") == at)
    if "coordination_claim" in accepted:
        require("local_destination" not in accepted)
        return box.verify(ref, at, accepted["coordination_claim"])
    require(box is not None and accepted.get("local_destination") ==
            {"node": box.node, "epoch": box.config["epoch"]}
            and local_invocation(box, ref, at))
    return True


def local_invocation(box, ref, at):
    if not independent_dispatch(box):
        return False
    # An old exact invocation must finish on its original route.
    state, _ = box.submission(ref, at, create=False, exact_ref=True)
    return state == "absent"


def reserve_submission(ref,at,*,root):
    box=configured(root)
    if box is None:
        return None
    claim=box.reserve(ref,at)
    if claim is None:
        raise Busy("awaiting Watchtower reservation or identity already retired")
    return claim


def reserve_admission(ref,at,*,marker,allow_local=True):
    require(not marker.is_symlink())
    if marker.exists():
        record=json.loads(marker.read_text())
        require(record.get("issue")==ref and record.get("at")==at)
        require(record.get("state") not in DEFERRED
                and record.get("state") not in ("released", "preacceptance_failed"))
        claim=record.get("coordination_claim")
        if record.get("coordination_mode") == "node-local":
            # Only the authenticated provider may create a node-local queue
            # marker. A pre-fence, revoked or legacy marker is not authority.
            from .nonblocking import _local_mailbox
            require(allow_local is True and claim is None
                    and record["state"] in ("requested", "launch_unconfirmed", "provisioning")
                    and record.get("workspace") == os.environ.get("GWAY_AGENT_WORKSPACE_ROOT")
                    and type(record.get("launch_attempted_at")) is str
                    and timestamp(record["launch_attempted_at"]) == record["launch_attempted_at"])
            require(_local_mailbox(marker.parent.parent, record) is not None)
            return None
        box=configured(marker.parent.parent)
        if record.get("coordination_mode") == "local-worker":
            from .submission_states import EXPLICIT
            require(allow_local and claim is None and box is not None
                    and (record.get("source"), record.get("trigger")) not in EXPLICIT
                    and record.get("actor_uid") == os.getuid()
                    and record.get("coordination_node") == box.node
                    and record.get("coordination_epoch") == box.config["epoch"]
                    and record.get("workspace") == os.environ.get("GWAY_AGENT_WORKSPACE_ROOT", "")
                    and record["state"] in ("requested", "launch_unconfirmed", "provisioning")
                    and timestamp(record["launch_attempted_at"]) == record["launch_attempted_at"]
                    and local_invocation(box, ref, at))
            return None
        if box is None:
            require(claim is None)
            return None
        box.verify(ref,at,claim)
        return claim
    if allow_local and local_invocation(configured(marker.parent.parent), ref, at):
        return None
    return reserve_submission(ref,at,root=marker.parent.parent)


def release_if_configured(ref,at,claim,*,root=DEFAULT_STATE):
    """Persist terminal evidence; Watchtower acknowledges release later."""
    if claim is None:
        return True
    try:
        box=configured(root)
        require(box is not None)
        box.terminal(ref,at,claim)
        return True
    except (OSError,ValueError,RuntimeError,KeyError,TypeError,sqlite3.Error):
        return False


def coordination_status():
    try:
        config=load_config()
        return {"mode":"watchtower" if config else "legacy",
                "general_pickup_accepted":bool(config and config["general_pickup_accepted"]),
                "members":config["members"] if config else []}
    except (OSError,ValueError,TypeError):
        return {"mode":"unavailable","general_pickup_accepted":False,"members":[]}


def general_pickup_ready():
    config=load_config()
    return bool(config and config["general_pickup_accepted"])


def exchange(request,*,root=DEFAULT_STATE):
    """Internal fixed CLI. No launch, shell or credential operations."""
    if type(request) is dict and request.get("operation") in ("receipt-query","receipt-apply"):
        from .federated_receipts import exchange as receipt_exchange
        return receipt_exchange(request,root=root)
    require(type(request) is dict and request.get("operation") in ("snapshot","apply"))
    snapshot=request["operation"]=="snapshot"
    require(set(request)==({"operation","epoch"} if snapshot else {"operation","epoch","decisions"}))
    box=configured(root)
    if box is None or request["epoch"]!=box.config["epoch"]:
        # Explicit owner-provisioned isolated fixture. Never used by any
        # actual submission/admission path. The epoch selects only this
        # fixed separate root, never a path from the request.
        canary=load_config(CANARY_CONFIG)
        require(canary is not None and not canary["general_pickup_accepted"]
                and canary["epoch"]==request["epoch"]
                and (box is None or box.config["epoch"]!=canary["epoch"]))
        box=Mailbox(CANARY_ROOT,canary)
    result={"epoch":box.config["epoch"],"node":box.node}
    if snapshot:
        result["intents"]=box.snapshot()
    else:
        result["applied"]=box.apply(request["decisions"])
        if request["decisions"] == [] and box.root != CANARY_ROOT:
            # Old relays never send an empty decision batch. Keep snapshots
            # and ordinary replies unchanged for independently upgraded nodes.
            from .restore_issue import read_cutoff
            with box.tx() as db:
                if (read_cutoff(box.root) is not None
                        and not db.execute("SELECT 1 FROM intents LIMIT 1").fetchone()
                        and not db.execute("SELECT 1 FROM external_intents LIMIT 1").fetchone()):
                    result["dispatch_cut"]=True
    return result


def reconcile_terminal(ref,at,*,root=None,orphan_only=False,orphan_first_seen=None):
    """Owner-only reconciliation of a settled or never-launched exact claim."""
    import fcntl
    from .capacity import task_lock
    from .observation import observe
    from .reporting import _key
    root=Path(root or DEFAULT_STATE)
    at=timestamp(at)
    box=configured(root)
    require(box is not None)
    requests=root/"requests"
    _private_directory(requests)
    gate=os.open(requests/"submission.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        fcntl.flock(gate,fcntl.LOCK_EX|fcntl.LOCK_NB)
        from .restore_issue import recovered
        require(not recovered(root,ref,at))
        fd=os.open(task_lock(root,ref),os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            state=observe(ref,at,state_dir=root)
            if orphan_only:
                from .capacity import locked
                require(state.get("state") == "unknown" and not locked(root / "execution.lock"))
                # Never cancel a frozen continuation identity waiting for its grant.
                from .continuation import incoming
                require(incoming(ref,at,root) is None)
            # Unknown plus no request/acceptance under both locks proves
            # no launch occurred; pending (ungranted) intents cannot retire.
            require(state.get("state") in ("unknown","released","preacceptance_failed") or
                    (state.get("state") in ("finished","codex_failed","yielded")
                     and type(state.get("exit_code")) is int))
            if not orphan_only and state.get("state") in ("finished","codex_failed","yielded"):
                from .quota_resume import _accepted
                accepted = _accepted(root, ref, at)
                if "local_destination" in accepted:
                    verify_acceptance(box, ref, at, accepted)
                    return {"state": "local_terminal"}
            repo,identity=keys(ref,at)
            with box.tx() as db:
                row=db.execute("SELECT * FROM intents WHERE identity=?",(identity,)).fetchone()
                require(row is not None and row["repo"]==repo and row["state"] in ("reserved","terminal","released"))
                if orphan_only:
                    require(row["ref"] == ref and row["at"] == at and row["state"] == "reserved")
                    seen=db.execute("SELECT first_seen FROM orphan_observations WHERE identity=?", (identity,)).fetchone()
                    require(orphan_first_seen is not None and seen is not None and seen["first_seen"] == orphan_first_seen)
                claim=_claim(row)
            box.terminal(ref,at,claim)
            return {"issue":ref,"at":at,"state":"coordination_release_recorded"}
        finally:
            os.close(fd)
    finally:
        os.close(gate)


def canary(action):
    """Fixed synthetic acceptance fixture; cannot execute or reserve real work."""
    require(action in ("prepare","retire","replay","status"))
    cfg=load_config(CANARY_CONFIG)
    require(cfg is not None and not cfg["general_pickup_accepted"])
    active=load_config()
    require(active is None or active["epoch"]!=cfg["epoch"])
    box=Mailbox(CANARY_ROOT,cfg)
    require(box.node in ("gway-001","gway-004"))
    own=1 if box.node=="gway-001" else 2
    number=3-own if action=="replay" else own
    ref="agentops-canary/synthetic#"+str(number)
    at="2020-01-01T00:00:00Z"
    if action in ("prepare","replay"):
        box.reserve(ref,at)
    elif action=="retire":
        claim=box.reserve(ref,at)
        require(claim is not None)
        box.terminal(ref,at,claim)
    with box.tx() as db:
        rows=[dict(row) for row in db.execute("SELECT ref,state FROM intents ORDER BY ref")]
    return {"node":box.node,"epoch":cfg["epoch"],"intents":rows}
