from pathlib import Path
import pytest
from gway_agent_ops.coordination import Mailbox, external_keys, keys, CoordinationError

EPOCH="a"*32
REPO="arthexis/example"
NONCE="b"*64
AT="2026-12-03T00:00:00Z"


def box(tmp_path, enabled=True):
    return Mailbox(tmp_path, {"epoch": EPOCH, "members":["gway-001","gway-004"],
        "general_pickup_accepted":False, "external_repository_leases":enabled}, node="gway-001")


def test_external_identity_and_legacy_wire_compatibility(tmp_path):
    b=box(tmp_path)
    repo, ident=external_keys(REPO,NONCE)
    assert repo==keys(REPO+"#1",AT)[0] and ident!=keys(REPO+"#1",AT)[1]
    assert b.external_submission(REPO,NONCE)==("pending",None)
    b.submission(REPO+"#1",AT)
    external=next(r for r in b.snapshot() if r.get("kind"))
    issue=next(r for r in b.snapshot() if not r.get("kind"))
    assert set(issue)=={"repo","identity","token","state"}
    assert external["identity"]==ident
    b.apply([{**external,"state":"busy"}])
    assert b.external_submission(REPO,NONCE)==("contended",None)
    b.apply([{**external,"state":"reserved"}])
    state,claim=b.external_submission(REPO,NONCE)
    assert state=="reserved" and b.external_verify(REPO,NONCE,claim)
    with pytest.raises(CoordinationError):
        b.external_terminal(REPO,NONCE,{**claim,"token":"0"*32})
    b.external_terminal(REPO,NONCE,claim)
    b.apply([{**external,"state":"reserved"}])
    assert b.external_submission(REPO,NONCE)==("terminal",None)
    b.apply([{**external,"state":"released"}])
    assert b.external_submission(REPO,NONCE)==("released",None)
    assert b.snapshot()==[issue]


def test_disabled_and_wrong_kind_fail_closed(tmp_path):
    b=box(tmp_path,False)
    with pytest.raises(CoordinationError):
        b.external_submission(REPO,NONCE)
    b=box(tmp_path,True)
    b.external_submission(REPO,NONCE)
    row=b.snapshot()[0]
    with pytest.raises(CoordinationError):
        b.apply([{k:v for k,v in {**row,"state":"reserved"}.items() if k!="kind"}])
    assert b.external_submission(REPO,NONCE)==("pending",None)
    b.apply([{**row,"state":"reserved"}])
    disabled=box(tmp_path,False)
    _,claim=disabled.external_submission(REPO,NONCE)
    disabled.external_terminal(REPO,NONCE,claim)
    assert disabled.snapshot()[0]["state"]=="terminal"
