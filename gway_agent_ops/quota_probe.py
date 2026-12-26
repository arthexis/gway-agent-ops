"""Destination-authorized, bounded account recovery observations; never resumes a turn."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import secrets

from . import background, coordination as c
from .dispatch import DEFAULT_STATE, _private_directory, timestamp
from .adaptive_budget import context_id
from .runtime import runtime_context
from .pickup_budget import read_live_budgets_diagnostic
from .pickup_policy import applicable_windows, budget_decision

FILE="quota-probe.json"
OUTCOMES=("eligible","denied","unknown")
LOCAL_INTERVAL=timedelta(minutes=5)


def _now():
    return datetime.now(timezone.utc)


def classify(diagnostic, *, now):
    if type(diagnostic) is not dict:
        return "unknown"
    authority=diagnostic.get("authority")
    if type(authority) is not dict or authority.get("account_match") is not True or authority.get("bucket")!="codex":
        return "unknown"
    if (authority.get("ordinary_usage_allowed") is False or authority.get("spend_control_reached") is True
            or authority.get("rate_limit_reached") is True):
        return "denied"
    if (diagnostic.get("stage")!="ok" or authority.get("ordinary_usage_allowed") is not True
            or authority.get("spend_control_reached") not in (None,False)
            or authority.get("rate_limit_reached") is not False):
        return "unknown"
    budgets=diagnostic.get("budgets")
    if type(budgets) is not dict or set(budgets)!={"five_hour","weekly"}:
        return "unknown"
    if any(type(v) is not dict for v in budgets.values()):
        return "unknown"
    windows = applicable_windows(budgets)
    if (not windows or authority.get("plan") != budgets["weekly"].get("plan")
            or authority.get("applicable_windows") != list(windows)
            or any(budgets[k].get("source") != "codex_app_server_rate_limits" for k in windows)):
        return "unknown"
    decision=budget_decision(budgets,now=now,max_age=timedelta(seconds=30))
    return {"eligible":"eligible","budget_exhausted":"denied"}.get(decision,"unknown")


def _load(root,*,reader=None):
    try:
        row=(reader or background._read)(root/FILE)
    except FileNotFoundError:
        return None
    if (type(row) is not dict or type(row.get("schema")) is not int or row["schema"] not in (1,2)
            or not c.matches(c.HEX,row.get("account")) or not c.matches(c.HEX,row.get("nonce"))
            or not c.matches(c.TOKEN,row.get("epoch"))
            or ("scope_digest" in row and not c.matches(c.HEX,row["scope_digest"]))
            or row.get("phase") not in ("requested","started","completed","released")):
        raise ValueError("quota_probe_record_invalid")
    if row["phase"] in ("completed","released"):
        if row.get("outcome") not in OUTCOMES:
            raise ValueError("quota_probe_record_invalid")
        timestamp(row["observed_at"])
    if row["schema"]==2:
        if (row["phase"] not in ("started","released") or "claim" in row
                or not c.matches(c.NODE,row.get("node"))):
            raise ValueError("quota_probe_record_invalid")
        return row
    if row["phase"] in ("started","completed","released"):
        claim=row.get("claim")
        if (type(claim) is not dict or set(claim)!={"identity","node","token","kind"}
                or claim["kind"]!="quota_probe" or not c.matches(c.TOKEN,claim["token"])
                or not c.matches(c.NODE,claim["node"])
                or claim["identity"]!=c.quota_keys(row["account"],row["nonce"])[1]):
            raise ValueError("quota_probe_record_invalid")
    return row


def _save(root,row):
    background._atomic(root/FILE,row)


def _public(row,state):
    return {"state":state,**({"outcome":row["outcome"],"observed_at":row["observed_at"]}
                            if row and row["phase"] in ("completed","released") else {})}


def _demand(root):
    from .quota_suspension import active
    from . import external_receipts, scoped_continuation as scoped
    return {row["account"] for row in active(root)
            if not scoped.pin_path(root,row["issue"],row["at"]).exists()
            and (row["reason"]!="external_receipt"
            or (external_receipts.enabled() and external_receipts.receipt(row["watch_id"],row["spec_digest"],root=root) is not None))}


def _current():
    ctx=runtime_context()
    return ctx,context_id(runtime=lambda:ctx)


def _permission(root):
    """Read only the destination's admin policy and current runtime evidence."""
    from . import scoped_continuation as scoped
    box=c.configured(root)
    if box is None:
        return None
    ordinary=box.config.get("quota_probe_coordination") is True
    scope=None if ordinary else scoped.demand(root)
    if not ordinary and scope is None:
        return None
    demand=_demand(root) if ordinary else {scope["account"]}
    if not demand:
        return ()
    ctx,account=_current()
    if account not in demand or not c.matches(c.HEX,account):
        return ()
    home=str(Path(ctx["codex_home"]).resolve())
    if scope is not None and (home!=scope["codex_home"] or scope["epoch"]!=box.config["epoch"]
                              or scope["node"]!=box.node):
        return ()
    return (box.node,box.config["epoch"],account,home,scope),ctx


def _remember(archive,previous):
    # An old scoped read consumed its single authorization even when the
    # original relay did not acknowledge the result. Never export its token.
    if previous.get("scope_digest"):
        used=archive/("scope-"+previous["nonce"])
        if not used.exists() and not used.is_symlink():
            background._atomic(used,{"scope_digest":previous["scope_digest"]})
    background._atomic(archive/previous["account"],
                       {"account":previous["account"],"observed_at":previous["observed_at"]})


def cut_legacy_probe(root, box):
    """Installer only. Retire the previous transport, never a started reader."""
    with background._lock(root/"quota-probe.lock",nonblocking=True):
        row=_load(root)
        if box is not None:
            # Never-started requests and terminal observations need no
            # authority from an older relay. Ambiguous reservations stay.
            with box.tx() as db:
                for item in db.execute("SELECT * FROM quota_intents WHERE state IN ('pending','terminal')").fetchall():
                    if row and row["schema"]==1 and item["identity"]==c.quota_keys(row["account"],row["nonce"])[1]:
                        continue
                    c.require(item["node"]==box.node and c.matches(c.HEX,item["repo"])
                              and c.matches(c.HEX,item["identity"]) and c.matches(c.TOKEN,item["token"])
                              and (item["state"]=="pending" and item["outcome"] is None
                                   or item["state"]=="terminal" and item["outcome"] in (*OUTCOMES,"withdraw")))
                    db.execute("DELETE FROM intent_contention WHERE identity=?",(item["identity"],))
                    db.execute("DELETE FROM quota_intents WHERE identity=?",(item["identity"],))
        if not row or row["schema"]!=1 or row["phase"]=="started":
            return
        c.require(box is not None and row["epoch"]==box.config["epoch"])
        account,identity=c.quota_keys(row["account"],row["nonce"])
        if row["phase"] in ("completed","released"):
            archive=root/"quota-observations"
            _private_directory(archive)
            _remember(archive,row)
        with box.tx() as db:
            old=db.execute("SELECT * FROM quota_intents WHERE identity=?",(identity,)).fetchone()
            if old:
                c.require(old["node"]==box.node and old["repo"]==account)
                if row["phase"]=="requested":
                    c.require(old["state"] in ("pending","reserved","replayed") or
                              (old["state"] in ("terminal","released")
                               and old["outcome"] in ("withdraw","unknown")))
                else:
                    c.require(row["claim"]["node"]==box.node and row["claim"]["token"]==old["token"])
                db.execute("DELETE FROM intent_contention WHERE identity=?",(identity,))
                db.execute("DELETE FROM quota_intents WHERE identity=?",(identity,))
        (root/FILE).unlink()
        background._sync_dir(root)


def tick(root=None,*,reader=read_live_budgets_diagnostic):
    """One local read. A started effect is never retried on uncertain cleanup."""
    from . import scoped_continuation as scoped
    root=Path(root or DEFAULT_STATE)
    _private_directory(root)
    with background._lock(root/"quota-probe.lock",nonblocking=True):
        previous=_load(root)
        if previous and previous["phase"]=="started":
            return {"state":"probe_unconfirmed"}
        permission=_permission(root)
        if not permission:
            return {"state":"disabled" if permission is None else "idle"}
        binding,ctx=permission
        node,epoch,account,home,scope=binding
        # Keep cooldowns across account switches. Only FILE can authorize
        # a resume. Archived observations are never used for eligibility.
        archive=root/"quota-observations"
        _private_directory(archive)
        if previous and previous["phase"] in ("completed","released") and previous["account"]==account:
            last=previous
            if previous.get("scope_digest") and scope and previous["nonce"]==scope["probe_nonce"]:
                return {"state":"scoped_probe_consumed"}
        else:
            try:
                last=background._read(archive/account)
            except FileNotFoundError:
                last=None
        if last:
            if last.get("account")!=account:
                raise ValueError("quota_probe_account_changed")
            observed=datetime.fromisoformat(last["observed_at"].replace("Z","+00:00"))
            if _now()-observed<LOCAL_INTERVAL:
                return {"state":"cooldown"}
        row={"schema":2,"node":node,"epoch":epoch,"account":account,
             "nonce":scope["probe_nonce"] if scope else secrets.token_hex(32),"phase":"started"}
        if scope:
            row["scope_digest"]=scoped.digest(scope)
            used=archive/("scope-"+row["nonce"])
            if used.exists() or used.is_symlink():
                return {"state":"scoped_probe_consumed"}
        current=_permission(root)
        if not current or current[0]!=binding:
            return {"state":"disabled"}
        if previous and previous["phase"] in ("completed","released"):
            _remember(archive,previous)
        if scope:
            background._atomic(used,{"scope_digest":row["scope_digest"]})
        _save(root,row)
        result=reader(context=current[1])
        if type(result) is not dict or result.get("stage")=="cleanup" or result.get("reason")=="unreaped_child":
            return {"state":"probe_unconfirmed"}
        outcome="unknown"
        try:
            after=_permission(root)
            if after and after[0]==binding and context_id(runtime=lambda:current[1])==account:
                outcome=classify(result,now=_now())
        except (OSError,ValueError,RuntimeError,KeyError,TypeError):
            pass
        row={**row,"phase":"released","outcome":outcome,"observed_at":_now().isoformat()}
        _save(root,row)
        return _public(row,"released")
