from datetime import datetime,timedelta,timezone
import pytest
from gway_agent_ops import native_wait as n, managed_app_server as m, codex_native_questions as native
from gway_agent_ops.app_server_journal import Journal
from test_managed_app_server import FakeWire, answer, notice, THREAD, TURN, OTHER
from test_codex_native_bridge import request
from test_background_continuation import REF,AT


def journal(tmp_path):
    j=Journal(REF,AT,root=tmp_path).create(workspace=tmp_path,codex_home=tmp_path,policy="a"*64,account="b"*64)
    return j


def batch():
    q=request()
    q["params"].update(threadId=THREAD,turnId=TURN)
    return native.parse(q,session="test")


def test_exact_live_projection_and_resolution(tmp_path):
    j=journal(tmp_path)
    class Wire(FakeWire):
        def send(self,msg):
            if msg.get("id")==7:
                assert n.read(j)["state"]=="reply_pending"
                self.inbox.append(notice("serverRequest/resolved",threadId=THREAD,requestId=7))
            super().send(msg)
    def worker(b,stop):
        assert n.read(j)["state"]=="waiting"
        return answer(b,stop)
    result=m.run_turn(Wire(tmp_path),cwd=tmp_path,prompt="work",worker=worker,
        on_identity=j.transition,on_question=lambda phase,b:n.event(j,phase,b))
    assert result.returncode==0
    assert n.read(j)["state"]=="resolved"
    assert n.project(j)["state"]=="turn_ended"
    assert n.project(j)["delivery_confirmed"]
    data=n._path(j).read_text()
    assert "Hold" not in data and "None" not in data and "target" not in data
    assert "request_ids" not in n.project(j)


def test_lost_reply_write_remains_uncertain(tmp_path):
    j=journal(tmp_path)
    class Wire(FakeWire):
        def send(self,msg):
            if msg.get("id")==7:
                raise m.Unconfirmed("lost write")
            super().send(msg)
    with pytest.raises(m.Unconfirmed,match="lost write"):
        m.run_turn(Wire(tmp_path),cwd=tmp_path,prompt="work",worker=answer,
            on_identity=j.transition,on_question=lambda phase,b:n.event(j,phase,b))
    assert n.project(j)["state"]=="reply_pending"
    assert not n.project(j)["delivery_confirmed"]
    assert j.read()["phase"]=="acknowledged"


def test_invalid_answer_never_sent(tmp_path):
    j=journal(tmp_path); wire=FakeWire(tmp_path)
    def bad(b,stop):
        return {"id":b.rpc_id,"result":{"answers":{"target":{"answers":["Hold"]}}}}
    with pytest.raises(m.Unconfirmed,match="response_unconfirmed"):
        m.run_turn(wire,cwd=tmp_path,prompt="work",worker=bad,
            on_identity=j.transition,on_question=lambda phase,b:n.event(j,phase,b))
    assert n.read(j)["state"]=="abandoned"
    assert not any(x.get("id")==7 for x in wire.sent)


def test_expired_and_mismatched_binding(tmp_path):
    from dataclasses import replace
    j=journal(tmp_path)
    j.transition("launch_pending",thread_id=THREAD)
    j.transition("acknowledged",thread_id=THREAD,turn_id=TURN)
    b=batch()
    n.event(j,"waiting",b)
    assert n.project(j,now=datetime.now(timezone.utc)+timedelta(minutes=11))["state"]=="expired_unconfirmed"
    with pytest.raises(m.Unconfirmed,match="identity_changed"):
        n.event(j,"reply_pending",replace(b,turn=OTHER))
    assert n.read(j)["state"]=="waiting"


def test_admission_projects_redacted_wait_without_releasing_slot(tmp_path):
    import json
    from gway_agent_ops.admission_status import status
    from gway_agent_ops.dispatch import timestamp
    j=journal(tmp_path)
    (tmp_path/"accepted.jsonl").write_text(json.dumps({"issue":j.ref,"at":j.at})+"\n")
    j.transition("launch_pending",thread_id=THREAD)
    j.transition("acknowledged",thread_id=THREAD,turn_id=TURN)
    n.event(j,"waiting",batch())
    view=status(state_dir=tmp_path)
    assert view["active_count"]==1
    wait=view["reservations"][0]["native_wait"]
    assert wait["state"]=="waiting" and wait["generation"]==0
    assert wait["request_count"]==2 and not wait["delivery_confirmed"]
    assert set(wait)=={"state","generation","sequence","request_count","expires_at","updated_at","delivery_confirmed"}
    assert "Hold" not in str(wait)
    assert n.for_dispatch(tmp_path,j.ref,j.at,1)=={}


def test_restart_and_duplicate_transitions_preserve_snapshot(tmp_path):
    j=journal(tmp_path)
    j.transition('launch_pending',thread_id=THREAD)
    j.transition('acknowledged',thread_id=THREAD,turn_id=TURN)
    b=batch()
    n.event(j,'waiting',b)
    n.event(j,'reply_pending',b)
    restored=Journal(j.ref,j.at,root=tmp_path)
    before=n._path(j).read_bytes()
    assert n.project(restored)['state']=='reply_pending'
    for phase in ('waiting','reply_pending','resolved'):
        with pytest.raises(m.Unconfirmed):
            n.event(restored,phase,b)
        assert n._path(j).read_bytes()==before
    n.event(restored,'reply_sent',b)
    assert not n.project(restored)['delivery_confirmed']
    n.event(restored,'resolved',b)
    assert n.project(j)['delivery_confirmed']


def test_concurrent_duplicate_wait_has_single_winner(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    j=journal(tmp_path)
    j.transition('launch_pending',thread_id=THREAD)
    j.transition('acknowledged',thread_id=THREAD,turn_id=TURN)
    b=batch(); gate=Barrier(2)
    def attempt():
        gate.wait(timeout=5)
        try:
            n.event(Journal(j.ref,j.at,root=tmp_path),'waiting',b)
            return 'accepted'
        except m.Unconfirmed:
            return 'rejected'
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(attempt) for _ in range(2)]
        assert sorted(f.result(timeout=10) for f in futures)==['accepted','rejected']
    assert n.project(j)['sequence']==1


def test_shared_native_wait_contract(tmp_path):
    import json
    from pathlib import Path
    from dataclasses import replace
    from unittest.mock import patch
    cases=json.loads((Path(__file__).parent/'fixtures/native_wait_contract.json').read_text())
    now=datetime(2026,12,4,4,tzinfo=timezone.utc)
    # Only valid producer states, not defensive consumer-only cases.
    for i,case in enumerate(cases):
        expected=case['wait']
        state=expected['state']
        if state=='unavailable' or (state=='resolved' and not expected['delivery_confirmed']):
            continue
        root=tmp_path/str(i); root.mkdir()
        j=journal(root)
        j.transition('launch_pending',thread_id=THREAD)
        j.transition('acknowledged',thread_id=THREAD,turn_id=TURN)
        b=replace(batch(),expires=expected['expires_at'])
        with patch.object(n,'timestamp',return_value=expected['updated_at']):
            n.event(j,'waiting',b)
            if state in ('reply_pending','reply_sent','resolved','turn_ended'):
                n.event(j,'reply_pending',b)
            if state in ('reply_sent','resolved','turn_ended'):
                n.event(j,'reply_sent',b)
            if state in ('resolved','turn_ended'):
                n.event(j,'resolved',b)
            if state=='abandoned':
                n.event(j,'abandoned',b)
        if state=='turn_ended':
            # Terminal evidence is tested by test_exact_live_projection_and_resolution.
            continue
        elapsed=600 if state=='expired_unconfirmed' else case['offset']
        projected=n.project(j,now=now+timedelta(seconds=elapsed))
        projected['generation']=0
        wanted=dict(expected)
        if state=='waiting' and case['offset']==600:
            wanted['state']='expired_unconfirmed'
        assert projected==wanted
