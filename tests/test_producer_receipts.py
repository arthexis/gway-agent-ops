import hashlib
from unittest.mock import Mock
import pytest
from gway_agent_ops import producer_receipts as p,background

def test_ansible_exact_terminal(monkeypatch):
    spec={"kind":"ansible","repository":"arthexis/example","application":"agent-ops","request_id":"a"*32,"revision":"b"*40}
    row={"application":"agent-ops","request_id":"a"*32,"revision":"b"*40,"state":"running","declaration_sha256":"c"*64}
    read=Mock(return_value=row)
    monkeypatch.setattr(p,"_read",read)
    assert p.observe(spec) is None
    assert read.call_args.args[1]==0
    row.update(state="succeeded",exit_code=0,finished_at="2026-12-03T00:00:00Z")
    assert p.observe(spec)["state"]=="succeeded"
    row["revision"]="d"*40
    with pytest.raises(ValueError,match="identity_changed"):
        p.observe(spec)

def test_render_allowlisted_terminal(monkeypatch,tmp_path):
    principal="a"*24; key="b"*32
    job=hashlib.sha256((principal+":"+key).encode()).hexdigest()[:32]
    spec={"kind":"render","repository":"arthexis/aeon-score","job_id":job,"midi_sha256":"c"*64}
    cfg=tmp_path/"config.json"
    background._atomic(cfg,{"schema":1,"principals":[principal]})
    monkeypatch.setattr(p,"RENDER_CONFIG",cfg)
    row={"principal":principal,"key":key,"job":job,"midi_sha256":"c"*64,"state":"running"}
    monkeypatch.setattr(p,"_read",lambda *a:row)
    assert p.observe(spec) is None
    row["state"]="succeeded"
    assert p.observe(spec)=={"state":"succeeded","job_id":job,"midi_sha256":"c"*64}
    background._atomic(cfg,{"schema":1,"principals":["d"*24]})
    with pytest.raises(PermissionError):
        p.observe(spec)
