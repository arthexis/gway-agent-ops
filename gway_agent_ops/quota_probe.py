"""Coordinated, bounded account recovery observations; never resumes a turn."""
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
    if (type(row) is not dict or row.get("schema")!=1
            or not c.matches(c.HEX,row.get("account")) or not c.matches(c.HEX,row.get("nonce"))
            or not c.matches(c.TOKEN,row.get("epoch"))
            or ("scope_digest" in row and not c.matches(c.HEX,row["scope_digest"]))
            or row.get("phase") not in ("requested","started","completed","released")):
        raise ValueError("quota_probe_record_invalid")
    if row["phase"] in ("completed","released"):
        if row.get("outcome") not in OUTCOMES:
            raise ValueError("quota_probe_record_invalid")
        timestamp(row["observed_at"])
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


def tick(root=None,*,reader=read_live_budgets_diagnostic):
    """At most one probe; no replay after uncertain process start.

    On loss of a started receipt, the central claim is intentionally retained.
    Completed receipts can settle without any additional account read.
    """
    root=Path(root or DEFAULT_STATE)
    box=c.configured(root)
    from . import scoped_continuation as scoped
    scope=scoped.demand(root) if box is not None and box.config.get("quota_probe_coordination") is not True else None
    if box is None or (box.config.get("quota_probe_coordination") is not True
                       and scope is None and not (root/FILE).exists()):
        return {"state":"disabled"}
    _private_directory(root)
    with background._lock(root/"quota-probe.lock",nonblocking=True):
        row=_load(root)
        if row and row["epoch"]!=box.config["epoch"]:
            raise ValueError("quota_probe_epoch_changed")
        if row and row["phase"]=="started":
            return _public(row,"probe_unconfirmed")
        if row and row["phase"]=="completed":
            state,_=box.quota_submission(row["account"],row["nonce"],create=False)
            if state=="released":
                row={**row,"phase":"released"}
                _save(root,row)
                return _public(row,"released")
            box.quota_terminal(row["account"],row["nonce"],row["claim"],row["outcome"])
            return _public(row,"release_pending")
        ordinary=box.config.get("quota_probe_coordination") is True
        enabled=ordinary or scope is not None
        demand=_demand(root) if ordinary else ({scope["account"]} if scope else set())
        try:
            ctx,account=_current() if demand else (None,None)
            if scope is not None and (ctx is None or str(Path(ctx["codex_home"]).resolve())!=scope["codex_home"]):
                ctx,account=None,None
        except (OSError,ValueError,RuntimeError,KeyError,TypeError):
            ctx,account=None,None
        if row is None or row["phase"]=="released":
            if account not in demand or not enabled:
                return _public(row,"idle")
            if row and row["account"]==account:
                observed=datetime.fromisoformat(row["observed_at"].replace("Z","+00:00"))
                if _now()-observed<LOCAL_INTERVAL:
                    return _public(row,"cooldown")
            if scope is not None and row and row["nonce"]==scope["probe_nonce"]:
                return _public(row,"scoped_probe_consumed")
            row={"schema":1,"account":account,"nonce":scope["probe_nonce"] if scope is not None else secrets.token_hex(32),
                 "epoch":box.config["epoch"],"phase":"requested"}
            if scope is not None:
                row["scope_digest"]=scoped.digest(scope)
            _save(root,row)
        needed=enabled and account==row["account"] and account in demand
        if scope is not None and (row["nonce"]!=scope["probe_nonce"]
                                  or row.get("scope_digest")!=scoped.digest(scope)):
            needed=False
        elif scope is None and row.get("scope_digest") is not None:
            needed=False
        state,claim=box.quota_submission(row["account"],row["nonce"],create=needed)
        if state=="absent" and not needed:
            # No mailbox request ever committed, no possible grant.
            (root/FILE).unlink()
            background._sync_dir(root)
            return {"state":"idle"}
        if ((not needed and state in ("pending","contended","reserved"))
                or state in ("terminal","released")):
            # Still in requested, so no reader has started. Withdraw even
            # when the reply to the original authorization was lost.
            if not box.withdraw_probe(row["account"],row["nonce"]):
                return {"state":"release_pending"}
            (root/FILE).unlink()
            background._sync_dir(root)
            return {"state":"idle"}
        if state!="reserved":
            return _public(row,state if state in ("pending","contended") else "probe_unconfirmed")
        # Persist before any possible RPC. Even a process crash cannot
        # cause another read under this grant.
        row={**row,"claim":claim,"phase":"started"}
        _save(root,row)
        outcome="unknown"
        if scope is not None and needed:
            # A grant may have arrived after revocation; settle it without
            # reading the account unless the exact authority is still live.
            try:
                current,account_now=_current()
                needed=(scoped.demand(root)==scope and account_now==row["account"]
                        and str(Path(current["codex_home"]).resolve())==scope["codex_home"])
            except (OSError,ValueError,RuntimeError,KeyError,TypeError):
                needed=False
        if needed:
            result=reader(context=ctx)
            if type(result) is not dict or result.get("stage")=="cleanup" or result.get("reason")=="unreaped_child":
                return _public(row,"probe_unconfirmed")
            try:
                current,after=_current()
                if (after==row["account"] and context_id(runtime=lambda:ctx)==row["account"]
                        and (scope is None or (scoped.demand(root)==scope
                             and str(Path(current["codex_home"]).resolve())==scope["codex_home"]))):
                    outcome=classify(result,now=_now())
            except (OSError,ValueError,RuntimeError,KeyError,TypeError):
                pass
        row={**row,"phase":"completed","outcome":outcome,"observed_at":_now().isoformat()}
        _save(root,row)
        box.quota_terminal(row["account"],row["nonce"],claim,outcome)
        return _public(row,"release_pending")
