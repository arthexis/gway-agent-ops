"""Redacted, durable evidence of native operator waits, never a replay queue."""
from datetime import datetime, timedelta, timezone
import re
from . import background, codex_native_questions as native
from .dispatch import timestamp
from .app_server_transport import Unconfirmed

BINDING=re.compile(r"codex-native-[0-9a-f]{64}\Z")
ALLOWED={"waiting":{"reply_pending","abandoned"},
         "reply_pending":{"reply_sent"},"reply_sent":{"resolved"},
         "resolved":set(),"abandoned":set()}


def expired(batch,now=None):
    return (now or datetime.now(timezone.utc))>=datetime.fromisoformat(batch.expires.replace("Z","+00:00"))


def validate_answer(batch,answer):
    """Only the complete, supported native response can reach the wire."""
    if (type(answer) is not dict or set(answer)!={"id","result"}
            or native.rpc_key(answer["id"])!=native.rpc_key(batch.rpc_id)
            or type(answer["result"]) is not dict or set(answer["result"])!={"answers"}):
        raise Unconfirmed("app_server_operator_response_unconfirmed")
    answers=answer["result"]["answers"]
    if type(answers) is not dict or set(answers)!={q.native_id for q in batch.questions}:
        raise Unconfirmed("app_server_operator_response_unconfirmed")
    for q in batch.questions:
        value=answers[q.native_id]
        if type(value) is not dict or set(value)!={"answers"}:
            raise Unconfirmed("app_server_operator_response_unconfirmed")
        values=value["answers"]
        if type(values) is not list or not 1<=len(values)<=2:
            raise Unconfirmed("app_server_operator_response_unconfirmed")
        labels={label for label,_ in q.options}
        if any(type(v) is not str or not v.strip() or len(v)>2048
               or any(ord(c)<32 or 127<=ord(c)<=159 or 0xD800<=ord(c)<=0xDFFF for c in v) for v in values):
            raise Unconfirmed("app_server_operator_response_unconfirmed")
        if (not q.allow_text and (len(values)!=1 or values[0] not in labels)
                or (len(values)==2 and (not q.allow_text or values[0] not in labels))):
            raise Unconfirmed("app_server_operator_response_unconfirmed")


def _checked(journal,row):
    if (type(row) is not dict or set(row)!={"schema","issue","at","thread","turn","sequence","binding","request_ids","expires_at","state","updated_at"}
            or row["schema"]!=1 or row["issue"]!=journal.ref or row["at"]!=journal.at
            or type(row["sequence"]) is not int or not 1<=row["sequence"]<=128
            or not BINDING.fullmatch(row["binding"]) or row["state"] not in ALLOWED
            or type(row["request_ids"]) is not list or not 1<=len(row["request_ids"])<=native.MAX_QUESTIONS
            or any(type(v) is not str or not background.ID.fullmatch(v) for v in row["request_ids"])
            or len(set(row["request_ids"]))!=len(row["request_ids"])):
        raise ValueError("native_wait_invalid")
    evidence=journal.read()
    if (row["thread"],row["turn"])!=(evidence.get("thread_id"),evidence.get("turn_id")):
        raise ValueError("native_wait_identity_changed")
    expiry=datetime.fromisoformat(row["expires_at"].replace("Z","+00:00"))
    updated=datetime.fromisoformat(row["updated_at"].replace("Z","+00:00"))
    if expiry.tzinfo is None or updated.tzinfo is None or expiry>updated+timedelta(seconds=native.WAIT_SECONDS+5):
        raise ValueError("native_wait_expiry_invalid")
    timestamp(row["updated_at"])
    return row


def _path(journal):
    return journal.path.with_suffix(".native-wait.json")


def read(journal):
    path=_path(journal)
    if not path.exists() and not path.is_symlink():
        return None
    return _checked(journal,background._read(path))


def event(journal,phase,batch):
    """Persist before remote creation and before the single possible reply."""
    with background._lock(journal.lock):
        evidence=journal.read()
        if (evidence["phase"]!="acknowledged" or
                (batch.thread,batch.turn)!=(evidence["thread_id"],evidence["turn_id"])):
            raise Unconfirmed("native_wait_identity_changed")
        row=read(journal)
        fields={"schema":1,"issue":journal.ref,"at":journal.at,
                "thread":batch.thread,"turn":batch.turn,"binding":batch.binding,
                "request_ids":[q.request_id for q in batch.questions],"expires_at":batch.expires}
        if phase=="waiting":
            if row is not None and (row["state"] not in ("resolved","reply_sent") or row["binding"]==batch.binding):
                raise Unconfirmed("native_wait_conflict")
            row={**fields,"sequence":1 if row is None else row["sequence"]+1}
        else:
            if row is None or any(row[k]!=v for k,v in fields.items()) or phase not in ALLOWED[row["state"]]:
                raise Unconfirmed("native_wait_transition")
        row={**row,"state":phase,"updated_at":timestamp()}
        _checked(journal,row)
        background._atomic(_path(journal),row)


def project(journal,now=None):
    """Stored metadata does not attest liveness, terminality or permission."""
    try:
        row=read(journal)
        if row is None:
            return None
        evidence=journal.read()
        state=row["state"]
        if evidence["phase"] in ("terminal_observed","process_reaped"):
            state="turn_ended"
        elif state=="waiting" and (now or datetime.now(timezone.utc))>=datetime.fromisoformat(row["expires_at"].replace("Z","+00:00")):
            state="expired_unconfirmed"
        return {"state":state,"sequence":row["sequence"],"request_count":len(row["request_ids"]),
                "expires_at":row["expires_at"],"updated_at":row["updated_at"],
                "delivery_confirmed":row["state"]=="resolved"}
    except (OSError,ValueError,TypeError,KeyError,Unconfirmed):
        return {"state":"unavailable"}


def for_dispatch(root,ref,at,generation=0):
    from .app_server_journal import Journal
    from .quota_resume import _segment
    journal=_segment(root,ref,at,generation) if generation else Journal(ref,at,root=root)
    view=project(journal)
    return {"native_wait":{**view,"generation":generation}} if view is not None else {}
