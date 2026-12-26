"""Fence the original managed turn across external-wait persistence gaps."""
from pathlib import Path
from . import background, coordination, external_receipts as receipts, continuation
from .dispatch import DEFAULT_STATE,_private_directory
from .reporting import _key
from .app_server_transport import Unconfirmed
from .app_server_journal import Journal


def path_for(root,ref,at):
    return Path(root)/"initial-await-intents"/(_key(ref,at)+".json")


def read(root,ref,at):
    path=path_for(root,ref,at)
    if not path.exists() and not path.is_symlink():
        return None
    _private_directory(path.parent)
    row=background._read(path)
    if (type(row) is not dict or row.get("schema")!=1 or row.get("issue")!=ref
            or row.get("at")!=at or row.get("phase") not in ("armed","ordinary","await")
            or not coordination.matches(coordination.TOKEN,row.get("epoch"))
            or not coordination.matches(coordination.HEX,row.get("context_digest"))):
        raise ValueError("initial_await_invalid")
    if row["phase"]=="await" and (not coordination.matches(coordination.TOKEN,row.get("watch_id"))
            or not coordination.matches(coordination.HEX,row.get("spec_digest"))):
        raise ValueError("initial_await_invalid")
    return row


def arm(journal,token):
    from .quota_resume import _accepted
    root=journal.folder.parent
    box=coordination.configured(root)
    from . import scoped_continuation as scoped
    if box is None or (box.config.get("quota_probe_coordination") is not True
                       and scoped.journal_scope(journal,box) is None):
        raise Unconfirmed("external_await_coordination_unavailable")
    coordination.verify_acceptance(box,journal.ref,journal.at,_accepted(root,journal.ref,journal.at))
    path=path_for(root,journal.ref,journal.at)
    _private_directory(path.parent)
    if read(root,journal.ref,journal.at) is not None:
        raise Unconfirmed("initial_await_exists")
    row={"schema":1,"issue":journal.ref,"at":journal.at,"epoch":box.config["epoch"],
         "context_digest":receipts.digest(token),"phase":"armed"}
    background._atomic(path,row)


def capture(journal,process,token):
    """Called only after child cleanup, before recording process_reaped."""
    root=journal.folder.parent
    row=read(root,journal.ref,journal.at)
    if row is None or row["phase"]!="armed" or row["context_digest"]!=receipts.digest(token):
        raise Unconfirmed("initial_await_invalid")
    evidence=journal.read()
    if evidence["phase"]!="terminal_observed":
        raise Unconfirmed("initial_await_terminal_unconfirmed")
    if process.returncode==0:
        thread,output=continuation.parse_events(process.stdout)
        if thread!=evidence["thread_id"]:
            raise Unconfirmed("initial_await_thread_changed")
        match=receipts.MARKER.fullmatch(output.strip())
        if match:
            if evidence.get("interrupt") is not None or evidence["terminal_status"]!="completed":
                raise Unconfirmed("initial_await_boundary_unverified")
            from . import scoped_continuation as scoped
            scope=scoped.bound(root,journal.ref,journal.at)
            if scope is not None:
                scoped.validate_watch(scope,match[1],receipts._load(root,match[1])["spec"])
            spec=receipts.verify_intent(match[1],token,journal.ref.split("#",1)[0],root=root)
            row={**row,"phase":"await","watch_id":match[1],"spec_digest":spec,
                 "turn_id":evidence["turn_id"]}
        else:
            row={**row,"phase":"ordinary"}
    elif process.returncode==1 and evidence["terminal_status"] in ("failed","interrupted"):
        row={**row,"phase":"ordinary"}
    else:
        raise Unconfirmed("initial_await_terminal_unconfirmed")
    background._atomic(path_for(root,journal.ref,journal.at),row)


def recover(ref,at,root):
    """Caller holds original repository lock, no launch or external operation."""
    from .quota_suspension import publish_external, record_for as suspension
    from .quota_resume import record_for as resume_record
    if resume_record(ref,at,root) is not None or suspension(ref,at,root) is not None:
        raise ValueError("initial_await_already_suspended")
    row=read(root,ref,at)
    if row is None or row["phase"]!="await":
        raise ValueError("initial_await_not_recoverable")
    journal=Journal(ref,at,root=root)
    result=journal.confirm(0)
    if row["turn_id"]!=result["turn_id"]:
        raise ValueError("initial_await_turn_changed")
    receipts.verify_digest(row["watch_id"],row["context_digest"],ref.split("#",1)[0],row["spec_digest"],root=root)
    return publish_external(journal,row["watch_id"],row["spec_digest"],expected_epoch=row["epoch"])


def sweep(root=None,*,limit=4):
    from .quota_resume import _locks
    from .observation import observe
    root=Path(root or DEFAULT_STATE)
    folder=root/"initial-await-intents"
    if not folder.exists() and not folder.is_symlink():
        return {"reconciled":[],"unresolved":[]}
    _private_directory(folder)
    out={"reconciled":[],"unresolved":[]}
    with background._lock(folder/"sweep.lock",nonblocking=True):
        paths=sorted(folder.glob("*.json"))
        if len(paths)>4096:
            raise ValueError("initial_await_inventory_limit")
        cursor=folder/"cursor"
        try:
            last=background._read(cursor)["last"]
        except FileNotFoundError:
            last=""
        if type(last) is not str:
            raise ValueError("initial_await_cursor_invalid")
        start=next((i for i,p in enumerate(paths) if p.name>last),0)
        for path in (paths[start:]+paths[:start])[:max(0,min(limit,4))]:
            try:
                row=background._read(path)
                ref,at=row["issue"],row["at"]
                if path!=path_for(root,ref,at):
                    raise ValueError("initial_await_invalid")
                from .quota_suspension import record_for as suspension
                if suspension(ref,at,root) is not None or observe(ref,at,state_dir=root)["state"]!="quota_resume_uncertain":
                    continue
                with _locks(root,ref):
                    recover(ref,at,root)
                out["reconciled"].append(ref)
            except (OSError,ValueError,RuntimeError,TypeError,KeyError):
                out["unresolved"].append(path.stem)
            finally:
                background._atomic(cursor,{"last":path.name})
    return out
