from unittest.mock import Mock
import pytest
from gway_agent_ops import external_receipts as e, federated_receipts as f, quota_suspension as s
from test_external_receipts import waiting,activation,WATCH,TOKEN,REPO
from test_quota_resume import EPOCH
from test_workspace_parking import managed,REF,AT
from gway_agent_ops import background,observation

def test_exact_federated_receipt(waiting):
    root,_,box,_,_=waiting
    spec={"kind":"ansible","repository":REPO,"application":"agent-ops","request_id":"a"*32,"revision":"b"*40}
    row=e._load(root,WATCH)
    # Rebind fixture before observing; real registration is immutable.
    digest=e.digest(spec)
    background._atomic(e._root(root)/(WATCH+".json"),{**row,"spec":spec,"spec_digest":digest})
    folder=s._folder(root)
    from gway_agent_ops.reporting import _key
    path=folder/(_key(REF,AT)+".json")
    original=background._read(path)
    background._atomic(path,{**original,"spec_digest":digest})
    query={"operation":"receipt-query","epoch":EPOCH,"watch_id":WATCH,"spec_digest":digest}
    assert f.exchange(query,root=root)["spec"]==spec
    assert e.observe(WATCH,root=root) is None
    result={"application":"agent-ops","request_id":"a"*32,"revision":"b"*40,"state":"succeeded","exit_code":0}
    apply={**query,"operation":"receipt-apply","receipt":result}
    with pytest.raises(ValueError):
        f.exchange({**apply,"epoch":"f"*32},root=root)
    with pytest.raises(ValueError):
        f.exchange({**apply,"receipt":{**result,"revision":"c"*40}},root=root)
    assert f.exchange(apply,root=root)["state"]=="terminal"
    assert f.exchange(apply,root=root)["state"]=="terminal"
    assert e.receipt(WATCH,digest,root=root)["state"]=="succeeded"
    with pytest.raises(ValueError):
        f.exchange({**apply,"receipt":{**result,"state":"failed","exit_code":1}},root=root)
    assert observation.observe(REF,AT,state_dir=root)["state"]=="external_waiting"
