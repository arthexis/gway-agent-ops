"""Read-only local producer adapters. Never elevate or start work."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from . import background
from .dispatch import timestamp

ANSIBLE_ROOT=Path("/var/lib/gway-mcp-deploy")
RENDER_ROOT=Path.home()/".local/share/aeon-score"
RENDER_CONFIG=Path.home()/".config/gway-agent-ops/render-receipt-principals.json"
HEX40=re.compile(r"[0-9a-f]{40}\Z")
APP=re.compile(r"[a-z][a-z0-9-]{0,63}\Z")
PRINCIPAL=re.compile(r"[0-9a-f]{24}\Z")


def validate_spec(spec):
    if spec["kind"]=="ansible":
        if (set(spec)!={"kind","repository","application","request_id","revision"}
                or not APP.fullmatch(spec["application"]) or not background.ID.fullmatch(spec["request_id"])
                or not HEX40.fullmatch(spec["revision"])):
            raise ValueError("ansible_receipt_identity_invalid")
    elif (set(spec)!={"kind","repository","job_id","midi_sha256"}
            or not background.ID.fullmatch(spec["job_id"]) or not background.SHA.fullmatch(spec["midi_sha256"])):
        raise ValueError("render_receipt_identity_invalid")
    from .workspace_access import _repo
    if _repo(spec["repository"])!=spec["repository"]:
        raise ValueError("producer_repository_invalid")


def _read(path,uid):
    for parent in path.parents:
        info=parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0,uid) or (info.st_mode&0o022 and not info.st_mode&stat.S_ISVTX):
            raise PermissionError("producer_receipt_parent_unsafe")
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,"rb") as stream:
        info=os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=uid or info.st_mode&0o022 or info.st_size>32768:
            raise PermissionError("producer_receipt_unsafe")
        data=stream.read(32769)
    if len(data)>32768:
        raise ValueError("producer_receipt_too_large")
    result=json.loads(data)
    if type(result) is not dict:
        raise ValueError("producer_receipt_invalid")
    return result


def observe(spec):
    validate_spec(spec)
    if spec["kind"]=="ansible":
        row=_read(ANSIBLE_ROOT/("request-"+spec["request_id"]+".json"),0)
        if (row.get("application"),row.get("request_id"),row.get("revision"))!=(spec["application"],spec["request_id"],spec["revision"]):
            raise ValueError("ansible_receipt_identity_changed")
        if not background.SHA.fullmatch(row.get("declaration_sha256","")):
            raise ValueError("ansible_receipt_declaration_invalid")
        if row.get("state") not in ("succeeded","failed"):
            return None
        timestamp(row["finished_at"])
        code=row.get("exit_code")
        if row["state"]=="succeeded" and (type(code) is not int or code!=0):
            raise ValueError("ansible_receipt_exit_invalid")
        if row["state"]=="failed" and code is not None and (type(code) is not int or code==0):
            raise ValueError("ansible_receipt_exit_invalid")
        return {"state":row["state"],"request_id":spec["request_id"],"revision":spec["revision"],
                "application":spec["application"],"exit_code":code}
    config=background._read(RENDER_CONFIG)
    if (type(config) is not dict or set(config)!={"schema","principals"} or config["schema"]!=1
            or type(config["principals"]) is not list or not 1<=len(config["principals"])<=32
            or any(not PRINCIPAL.fullmatch(p) for p in config["principals"])):
        raise PermissionError("render_receipt_principal_unavailable")
    job=spec["job_id"]
    tomb=RENDER_ROOT/"tombstones"/(job+".json")
    path=tomb if tomb.exists() or tomb.is_symlink() else RENDER_ROOT/"jobs"/job/"owner.json"
    row=_read(path,os.getuid())
    principal,key=row.get("principal"),row.get("key")
    if (principal not in config["principals"] or not background.ID.fullmatch(key or "")
            or hashlib.sha256((principal+":"+key).encode()).hexdigest()[:32]!=job
            or row.get("job")!=job or row.get("midi_sha256")!=spec["midi_sha256"]):
        raise PermissionError("render_receipt_identity_changed")
    if row.get("state") not in ("succeeded","failed","cancelled"):
        return None
    return {"state":row["state"],"job_id":job,"midi_sha256":spec["midi_sha256"]}
