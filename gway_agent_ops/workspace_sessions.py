"""Persistent owner-local MCP session references, not new credentials.

Existing execute authorization is the trust boundary. Session IDs are public
correlation IDs, not user isolation. Never expose the lease secret to MCP,
argv, status, or the child environment. No arbitrary execution MCP method.
"""
from contextlib import contextmanager
import hmac
from pathlib import Path
import re
import secrets

from . import background, distributed_leases as d
from .dispatch import DEFAULT_STATE, _private_directory
from .workspace_access import _repo
from gway_reserve.core import TOKEN

ID=re.compile(r"[0-9a-f]{32}\Z")
MAX_SESSIONS=4096


def _id(value):
    if type(value) is not str or not ID.fullmatch(value):
        raise ValueError("workspace_session_invalid")
    return value


def _root(root):
    return Path(root or DEFAULT_STATE)


def _enabled(root, repository):
    # Separate owner-controlled explicit activation and exact repo allowlist.
    config=background._read(root/"workspace-sessions-enabled.json")
    if (type(config) is not dict or set(config)!={"schema","repositories"}
            or config["schema"]!=1 or type(config["repositories"]) is not list
            or not 1<=len(config["repositories"])<=128
            or any(_repo(x)!=x for x in config["repositories"])
            or repository not in config["repositories"]):
        raise ValueError("workspace_session_not_enabled")
    return d._box(root,create=True)


@contextmanager
def registry(root):
    _private_directory(root)
    folder=root/"workspace-sessions"
    _private_directory(folder)
    # One gate covers session transitions, no long-lived lock across calls.
    # Never acquire this gate from a distributed lease or repository lock.
    with background._lock(folder/"registry.lock",nonblocking=True):
        yield folder


@contextmanager
def _gate(root,session_id):
    session_id=_id(session_id)
    with registry(root) as folder:
        yield folder/(session_id+".json")


def _read(path,*,reader=None):
    row=(reader or background._read)(path)
    if (type(row) is not dict or row.get("schema")!=1
            or row.get("id")!=path.stem or _repo(row.get("repository"))!=row["repository"]
            or type(row.get("epoch")) is not str or not ID.fullmatch(row["epoch"])
            or type(row.get("token")) is not str or not TOKEN.fullmatch(row["token"])
            or type(row.get("ttl")) is not int or not 1<=row["ttl"]<=86400
            or row.get("phase") not in ("opening","attached","closing","closed")):
        raise ValueError("workspace_session_record_invalid")
    return row


def _view(row,state):
    return {"session_id":row["id"],"repository":row["repository"],"state":state,
            "scope":"checkout" if "local_node" in row else "watchtower"}


def _journal(root,row,*,readonly=False):
    d._box(root,row)
    journal=d._load(root,row["repository"],readonly=readonly)
    if journal is not None and (journal["epoch"]!=row["epoch"] or not hmac.compare_digest(journal["digest"],d._digest(row["token"]))):
        if _retired(root,row,readonly=readonly):
            return None  # never touch a successor journal
        raise ValueError("workspace_session_identity_conflict")
    if journal is not None and journal.get("local_node") != row.get("local_node"):
        raise ValueError("workspace_session_route_conflict")
    return journal


def _retired(root,row,*,readonly=False):
    box=d._box(root,row)
    if "local_node" in row:
        return row["phase"] in ("attached","closing","closed")
    nonce=d._digest(row["token"])
    if readonly:
        state=box.read_external_state(row["repository"],nonce)
    else:
        state,_=box.external_submission(row["repository"],nonce,create=False)
    return state in ("released","replayed")


def open_session(session_id,repository,*,ttl=1800,root=None):
    root=_root(root)
    repo=_repo(repository)
    if type(ttl) is not int or not 1<=ttl<=86400:
        raise ValueError("workspace_session_ttl_invalid")
    with _gate(root,session_id) as path:
        box=_enabled(root,repo)
        if path.exists() or path.is_symlink():
            row=_read(path)
            if (row["repository"],row["ttl"])!=(repo,ttl):
                raise ValueError("workspace_session_request_changed")
            if row["phase"] in ("closing","closed"):
                raise ValueError("workspace_session_retired")
        else:
            if sum(1 for _ in path.parent.glob("*.json"))>=MAX_SESSIONS:
                raise ValueError("workspace_session_history_full")
            row={**d._new_binding(box),"schema":1,"id":session_id,"repository":repo,"ttl":ttl,
                 "token":secrets.token_hex(32),"phase":"opening","epoch":box.config["epoch"]}
            background._atomic(path,row)
        journal=_journal(root,row)
        if journal is None and (row["phase"]=="attached" or _retired(root,row)):
            background._atomic(path,{**row,"phase":"closed"})
            return _view(row,"closed")
        if journal is None and "local_node" not in row:
            # Opening interrupted before a journal was written. Do not
            # change routes for any previously submitted central intent.
            if box.external_submission(repo,d._digest(row["token"]),create=False)[0] != "absent":
                raise ValueError("workspace_session_route_conflict")
            row={**row,**d._new_binding(box)}
            background._atomic(path,row)
        view=d.request(root,repo,owner="mcp-session:"+session_id,ttl=ttl,token=row["token"])
        if view["state"]=="reserved":
            background._atomic(path,{**row,"phase":"attached"})
        return _view(row,view["state"])


def status(session_id,*,root=None):
    root=_root(root)
    session_id=_id(session_id)
    folder=root/"workspace-sessions"
    _private_directory(root,create=False)
    _private_directory(folder,create=False)
    with background._read_lock(folder/"registry.lock"):
        row=_read(folder/(session_id+".json"))
        if row["phase"]=="closed":
            return _view(row,"closed")
        journal=_journal(root,row,readonly=True)
        if journal is None:
            state="closed" if row["phase"] in ("attached","closing") or _retired(root,row,readonly=True) else "opening"
            return _view(row,state)
        if row["phase"]=="closing":
            return _view(row,"release_pending")
        state=d.project_session(root,row["repository"],epoch=row["epoch"],digest=d._digest(row["token"]))["state"]
        return _view(row,state)


def renew(session_id,*,ttl=1800,root=None):
    root=_root(root)
    with _gate(root,session_id) as path:
        row=_read(path)
        _enabled(root,row["repository"])
        if row["phase"]!="attached" or _journal(root,row) is None:
            raise ValueError("workspace_session_not_active")
        return _view(row,d.renew(root,row["repository"],token=row["token"],ttl=ttl)["state"])


def close(session_id,*,root=None):
    root=_root(root)
    with _gate(root,session_id) as path:
        row=_read(path)
        if row["phase"]=="closed":
            return _view(row,"closed")
        journal=_journal(root,row)
        # Closing intent is durable before retirement; run/open reject it.
        row={**row,"phase":"closing"}
        background._atomic(path,row)
        if journal is not None:
            state=d.retire(root,row["repository"],token=row["token"])["state"]
            if state not in ("released","absent"):
                return _view(row,state)
        elif not _retired(root,row) and d._box(root,row).external_submission(
                row["repository"],d._digest(row["token"]),create=False)[0]!="absent":
            raise ValueError("workspace_session_release_unconfirmed")
        background._atomic(path,{**row,"phase":"closed"})
        return _view(row,"closed")


def run(session_id,command,*,root=None,runner=None):
    """Use existing authorized node execution; no new remote execution tool."""
    from .workspace_access import run as workspace_run
    root=_root(root)
    with _gate(root,session_id) as path:
        row=_read(path)
        _enabled(root,row["repository"])
        journal=_journal(root,row)
        if row["phase"]!="attached" or journal is None or journal["phase"]!="active":
            raise ValueError("workspace_session_not_active")
        cwd=journal["snapshot"]["path"]
    # Never hold session registry through the command. Repository flock and
    # exact lease token revalidate after releasing registry gate.
    return workspace_run(row["repository"],command,actor="remote",cwd=cwd,
                         root=root,token=row["token"],
                         **({"runner":runner} if runner is not None else {}))


def sweep(root=None,*,limit=4):
    """Bounded session reconciliation; never renew or publish an opening grant."""
    root=_root(root)
    folder=root/"workspace-sessions"
    result={"closed":[],"unresolved":[]}
    if not folder.exists() and not folder.is_symlink():
        return result
    _private_directory(folder)
    cursor_path=root/"workspace-session-sweep.json"
    with background._lock(root/"workspace-session-sweep.lock",nonblocking=True):
        paths=[]
        for path in folder.iterdir():
            if path.suffix==".json":
                paths.append(path)
                if len(paths)>MAX_SESSIONS:
                    raise ValueError("workspace_session_history_full")
        paths.sort(key=lambda p:p.name)
        try:
            cursor=background._read(cursor_path)
        except FileNotFoundError:
            cursor={"schema":1,"last":""}
        if (type(cursor) is not dict or cursor.get("schema")!=1
                or type(cursor.get("last")) is not str):
            raise ValueError("workspace_session_cursor_invalid")
        start=next((i for i,p in enumerate(paths) if p.name>cursor["last"]),0)
        for path in (paths[start:]+paths[:start])[:max(0,min(limit,4))]:
            try:
                sid=_id(path.stem)
                with _gate(root,sid) as record_path:
                    row=_read(record_path)
                    if row["phase"]=="closed":
                        continue
                    journal=_journal(root,row)
                    if journal is None and (row["phase"] in ("attached","closing") or _retired(root,row)):
                        # Verify mailbox state even after the local journal vanished.
                        if not _retired(root,row) and d._box(root).external_submission(
                                row["repository"],d._digest(row["token"]),create=False)[0]!="absent":
                            raise ValueError("workspace_session_release_unconfirmed")
                        background._atomic(record_path,{**row,"phase":"closed"})
                        result["closed"].append(sid)
                        continue
                    closing=row["phase"]=="closing"
                if closing:
                    view=close(sid,root=root)
                    result["closed" if view["state"]=="closed" else "unresolved"].append(sid)
            except (OSError,ValueError,RuntimeError,TypeError,KeyError):
                result["unresolved"].append(path.stem if ID.fullmatch(path.stem) else "record_unavailable")
            finally:
                background._atomic(cursor_path,{"schema":1,"last":path.name})
    return result
