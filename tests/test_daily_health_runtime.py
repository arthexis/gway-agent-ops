from datetime import datetime, timedelta, timezone
import pytest
from gway_agent_ops import daily_health_runtime as rt, daily_health_store as store

class Fake:
    def __init__(self):
        self.rows=[]
        self.comments={}
        self.ambiguous=False
    def __call__(self, endpoint,*args):
        if not args:
            if '/comments?' in endpoint:
                return self.comments.get(int(endpoint.split('/')[4]),[])
            state=endpoint.split('state=')[1].split('&')[0]
            return [r for r in self.rows if r['state']==state]
        body=next(a[5:] for a in args if a.startswith('body='))
        if endpoint.endswith('/comments'):
            number=int(endpoint.split('/')[4])
            self.comments.setdefault(number,[]).append({'body':body})
            result={'id':1}
        else:
            result={'number':len(self.rows)+1,'body':body,'state':'open'}
            self.rows.append(result)
        if self.ambiguous:
            self.ambiguous=False
            raise RuntimeError('uncertain')
        return result

F={'component':'disk_used_percent','severity':'warning','value':82}

def test_cross_day(tmp_path):
    path=tmp_path/'private'/'db'
    api=Fake()
    def run(day):
        return rt.reconcile(F,day,api=api,path=path)['action']
    assert run('2026-11-25')=='created'
    assert run('2026-11-25')=='already_reported'
    assert run('2026-11-26')=='updated'
    assert run('2026-11-26')=='already_reported'
    assert len(api.rows)==1 and len(api.comments[1])==1
    api.rows[0]['state']='closed'
    assert run('2026-11-27')=='created'
    assert '#1' in api.rows[1]['body']

def test_uncertain_visible(tmp_path):
    path=tmp_path/'private'/'db'
    api=Fake()
    api.ambiguous=True
    with pytest.raises(RuntimeError):
        rt.reconcile(F,'2026-11-25',api=api,path=path)
    assert rt.reconcile(F,'2026-11-26',api=api,path=path)['action']=='updated'
    assert len(api.rows)==1

def test_uncertain_invisible(tmp_path):
    path=tmp_path/'private'/'db'
    api=Fake()
    api.ambiguous=True
    with pytest.raises(RuntimeError):
        rt.reconcile(F,'2026-11-25',api=api,path=path)
    api.rows.clear()
    with pytest.raises(RuntimeError,match='unconfirmed'):
        rt.reconcile(F,'2026-11-26',api=api,path=path)
    assert not api.rows

def test_recovery(tmp_path):
    path=tmp_path/'private'/'db'
    start=datetime(2026,11,25,10,tzinfo=timezone.utc)
    store.create(path=path,now=start)
    store.transition('resume',path=path,now=start)
    due=start+timedelta(hours=1)
    c=store.claim(path=path,now=due)
    assert c
    assert not rt.recover_claims(path=path,now=due+timedelta(hours=1),probe=lambda _:False)
    assert rt.recover_claims(path=path,now=due+timedelta(hours=1),probe=lambda _:True)==[c['local_date']]
    assert store.claim(path=path,now=due+timedelta(days=1))

@pytest.mark.parametrize('samples,severity', [([90]*6,'critical'),([45]*6,'warning'),([90,90,90,10,90,90],None)])
def test_sustained_cpu(samples,severity,monkeypatch):
    from gway_agent_ops import daily_health_audit as audit
    from types import SimpleNamespace
    values=iter(samples)
    monkeypatch.setattr(audit.subprocess,'run',lambda *a,**k:SimpleNamespace(stdout=''))
    report=audit.collect_extended(operational=lambda:({},[]),collector=lambda **kw:{'metrics':{'cpu_busy_percent':next(values)},'errors':[],'findings':[]})
    findings=[f for f in report['findings'] if f['component']=='cpu_sustained_min_percent']
    assert ([f['severity'] for f in findings] or [None])==[severity]


def test_health_notifications(tmp_path, monkeypatch):
    from gway_agent_ops import daily_health_notify as n
    monkeypatch.setattr(n.activity_feed,'enabled',lambda:True)
    monkeypatch.setattr(n.activity_feed,'allowed_repositories',lambda:{'arthexis/gway-agent-ops'})
    monkeypatch.setattr(n.lcd_notification,'enabled',lambda:True)
    calls=[]
    report={'findings':[{'severity':'critical'}],'errors':[]}
    for _ in range(2):
        n.notify('2026-11-25',report,path=tmp_path/'private'/'db',runner=lambda argv,**kw:calls.append(argv))
    assert len(calls)==3
    assert 'agentops.daily-health' in calls[0]
    assert 'CRITICAL_HEALTH' in calls[1][-1]
    assert 'codex_failed' not in calls[1][-1]


def test_semantic_candidate(tmp_path):
    api=Fake()
    api.rows=[{'number':1,'title':'gway-001 disk used capacity','body':'existing','state':'open'}]
    assert rt.reconcile(F,'2026-11-25',api=api,path=tmp_path/'private'/'db')['action']=='updated'
    assert len(api.rows)==1


def test_semantic_mapping_survives_rename(tmp_path):
    api=Fake()
    path=tmp_path/'private'/'db'
    api.rows=[{'number':1,'title':'gway-001 disk used capacity','body':'existing','state':'open'}]
    rt.reconcile(F,'2026-11-25',api=api,path=path)
    api.rows[0]['title']='Renamed incident'
    assert rt.reconcile(F,'2026-11-26',api=api,path=path)['action']=='updated'
    assert len(api.rows)==1


def test_recovery_requires_measurement(tmp_path):
    path=tmp_path/'private'/'db'
    rt.persist('2026-11-25',{'findings':[F],'metrics':{'disk_used_percent':82},'errors':[]},path=path)
    assert rt.recovery_findings('2026-11-26',{'findings':[],'metrics':{},'errors':['disk_unavailable']},path=path)==[]
    recovered=rt.recovery_findings('2026-11-26',{'findings':[],'metrics':{'disk_used_percent':60},'errors':[]},path=path)
    assert recovered==[{'component':'disk_used_percent','severity':'recovered','value':60}]
    api=Fake()
    rt.reconcile(F,'2026-11-25',api=api,path=path)
    assert rt.reconcile(recovered[0],'2026-11-26',api=api,path=path)['action']=='updated'
    assert api.rows[0]['state']=='open'


def test_recovery_across_missing_day(tmp_path):
    path=tmp_path/'private'/'db'
    rt.persist('2026-11-25',{'findings':[F],'metrics':{'disk_used_percent':82},'errors':[]},path=path)
    rt.persist('2026-11-26',{'findings':[],'metrics':{},'errors':['disk_unavailable']},path=path)
    assert rt.recovery_findings('2026-11-27',{'findings':[],'metrics':{'disk_used_percent':60},'errors':[]},path=path)[0]['severity']=='recovered'


def test_maintenance_lock(tmp_path):
    import fcntl
    from gway_agent_ops.daily_health_audit import maintenance_state
    p=tmp_path/'lock'
    assert maintenance_state(p)=='absent'
    assert not p.exists()
    p.touch(mode=0o600)
    assert maintenance_state(p)=='unlocked'
    with p.open('r+') as f:
        fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        assert maintenance_state(p)=='held'


def test_verified_installation(tmp_path):
    import json
    from gway_agent_ops.daily_health_audit import verified_installation
    root=tmp_path/'.local/share/gway-agent-ops'
    release=root/'releases'/('a'*40)
    release.mkdir(parents=True)
    (release/'bin').mkdir()
    (release/'bin/agent').touch()
    (root/'current').symlink_to(release)
    entry=tmp_path/'.local/bin/agent'
    entry.parent.mkdir()
    entry.symlink_to(release/'bin/agent')
    history=root/'verified-releases.json'
    history.touch(mode=0o600)
    info=release.stat()
    history.write_text(json.dumps({'schema':1,'verified':[{'sha':release.name,'identity':[info.st_dev,info.st_ino]}]}))
    assert verified_installation(tmp_path)
    history.write_text(json.dumps({'schema':1,'verified':[]}))
    assert not verified_installation(tmp_path)


@pytest.mark.parametrize('allowed', [set(), {'arthexis/gway-remote'}])
def test_health_feed_denied(tmp_path, monkeypatch, allowed):
    from gway_agent_ops import daily_health_notify as n
    monkeypatch.setattr(n.activity_feed,'enabled',lambda:True)
    monkeypatch.setattr(n.activity_feed,'allowed_repositories',lambda:allowed)
    monkeypatch.setattr(n.lcd_notification,'enabled',lambda:False)
    calls=[]
    n.notify('2026-11-25',{'findings':[],'errors':[]},path=tmp_path/'private'/'db',runner=lambda argv,**kw:calls.append(argv))
    assert not calls


def test_local_calendar_scheduler_and_cli_status(tmp_path, monkeypatch, capsys):
    import json
    from unittest.mock import Mock
    from gway_agent_ops import admission_status, cli, daily_health_notify, mcp_recovery

    path = tmp_path / "private" / "tasks.sqlite3"
    monkeypatch.setenv("GWAY_AGENT_LEDGER_PATH", str(path))
    monkeypatch.setattr(cli, "load_runtime_environment", lambda: None)
    start = datetime(2026, 12, 27, 10, tzinfo=timezone.utc)
    due = start + timedelta(hours=1)
    assert due.astimezone(store.ZONE).strftime("%H:%M") == "05:00"
    assert store.create(path=path, now=start)["state"] == "paused"
    busy = Mock(return_value={"state": "running"})
    monkeypatch.setattr(admission_status, "status", busy)
    notify = Mock()
    monkeypatch.setattr(daily_health_notify, "notify", notify)
    launch = Mock()

    def tick(now):
        return rt.tick(path=path, now=now, hostname=lambda: "gway-001", launch=launch)

    assert tick(due) is None
    store.transition("resume", path=path, now=start)
    with monkeypatch.context() as isolated:
        isolated.setattr(store, "claim", lambda **kw: pytest.fail("idle claim"))
        for minute in range(60):
            assert tick(start + timedelta(minutes=minute)) is None
    busy.assert_not_called()
    assert tick(due) is None
    busy.return_value = {"state": "idle"}
    claim = tick(due + timedelta(minutes=1))
    assert claim["local_date"] == "2026-12-27"
    assert tick(due + timedelta(minutes=2)) is None
    launch.assert_called_once_with(claim)
    evidence = dict(read="ok", execute="ok", anonymous="denied",
                    alternate_routes="unverified", cloud_client="unverified",
                    optional_checked=6, optional_failures=2)
    publisher = Mock(return_value="synthetic")
    outcome = rt.run(claim, path=path, collector=lambda: dict(metrics={}, findings=[], errors=[]),
        publisher=publisher, mcp_check=lambda day, **kw: mcp_recovery.assess(
            day, probe=lambda: evidence, **kw))
    report = outcome["report"]
    assert report["mcp_health"]["decision"] == "report_only"
    assert report["errors"] == ["mcp_alternate_routes_unverified"]
    assert report["metrics"]["mcp_optional_provider_failures"] == 2
    assert report["metrics"]["mcp_execute_path_failed"] == 0
    assert report["metrics"]["mcp_read_path_failed"] == 0
    publisher.assert_called_once()
    notify.assert_called_once()
    assert cli.main(["daily-health-status", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["claims"][0]["state"] == "failed"  # incomplete route evidence
    assert data["schedule"]["state"] == "active"
    following = datetime.fromisoformat(data["schedule"]["next_due"].replace("Z", "+00:00"))
    assert following == due + timedelta(days=1)
    assert tick(following)["local_date"] == "2026-12-28"
