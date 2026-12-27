import subprocess
from pathlib import Path
from datetime import datetime, timedelta, timezone

from gway_agent_ops import cli, pickup_store as pickup, reporting, service_diagnostics as diag
from gway_agent_ops.task_ledger import TaskLedger

REF = "arthexis/example#19"
NODE = "gway-001"
NOW = datetime(2026, 11, 27, 8, tzinfo=timezone.utc)


def test_service_results(monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(cli, "load_runtime_environment", lambda: None)
    monkeypatch.setattr(diag, "_send", sent.append)
    monkeypatch.setattr(reporting, "flush", lambda: {"sent": 0, "pending": 0})
    monkeypatch.delenv("GWAY_AGENT_SERVICE_DIAGNOSTICS", raising=False)
    assert cli.main(["report", "--json"]) == 0
    assert "pending" in capsys.readouterr().out
    monkeypatch.setenv("GWAY_AGENT_SERVICE_DIAGNOSTICS", "1")
    assert cli.main(["report", "--json"]) == 0
    assert diag.service_result("reconcile-tick", False, {"reconciled": 8})
    assert not sent
    assert diag.service_result("schedule-tick", False, {"processed": 1, "issue": "PRIVATE"})
    assert diag.service_result("schedule-tick", False, {"pickup_error": "PRIVATE"})
    monkeypatch.setattr(reporting, "flush", lambda: {"pending": 1, "detail": "PRIVATE"})
    assert cli.main(["report", "--json"]) == 1
    assert [item.splitlines()[0] for item in sent] == [b"PRIORITY=6", b"PRIORITY=4", b"PRIORITY=3"]
    assert b"AGENTOPS_COMPONENT=pickup" in sent[1]
    assert b"PRIVATE" not in b"".join(sent)

    def offline(payload):
        raise BlockingIOError

    monkeypatch.setattr(diag, "_send", offline)
    assert cli.main(["report", "--json"]) == 1
    assert capsys.readouterr() == ("", "")


def test_repeat_updates_and_restart(tmp_path):
    path = tmp_path / "private" / "tasks.sqlite3"
    args = REF, NODE, "1"
    pickup.next_candidate(NODE, [REF], path=path)
    first = pickup.defer(*args, "busy", path=path, now=NOW)
    with TaskLedger(path) as ledger:
        db = ledger.db
        # Fixture-only UPDATE counters, also visible to reopened connections.
        db.execute("CREATE TABLE updates(n INTEGER)")
        for table in ("pickup_assignments", "pickup_scan"):
            db.execute(f"CREATE TRIGGER count_{table} AFTER UPDATE ON {table} "
                       "BEGIN INSERT INTO updates VALUES(1); END")
        for i in range(1, 11):
            db.execute("UPDATE pickup_assignments SET reason=?,updated_at=?",
                       ("busy", (NOW + timedelta(seconds=i)).isoformat()))
            db.execute("INSERT INTO pickup_scan VALUES(?,?) ON CONFLICT(node) "
                       "DO UPDATE SET last_ref=excluded.last_ref", (NODE, REF))
        assert db.execute("SELECT count(*) FROM updates").fetchone()[0] == 20
        db.execute("DELETE FROM updates")
        for i in range(11, 21):
            assert pickup.next_candidate(NODE, [REF], path=path) == REF
            pickup.defer(*args, "busy", path=path, now=NOW + timedelta(seconds=i))
        assert db.execute("SELECT count(*) FROM updates").fetchone()[0] == 0
    assert pickup.defer(*args, "maintenance", path=path, now=NOW)["reason"] == "maintenance"
    at = pickup.claim(*args, path=path, now=NOW)["dispatch_at"]
    assert at == first["dispatch_at"]
    assert pickup.snapshot(path=path)[0]["state"] == "claimed"
    receipt = {"issue": REF, "at": at, "state": "interrupted"}
    terminal = pickup.reconcile(*args, at, receipt, path=path, now=NOW)
    assert pickup.reconcile(*args, at, receipt, path=path, now=NOW + timedelta(minutes=1)) == terminal
    assert pickup.snapshot(path=path) == [terminal]
    assert pickup.claim(REF, NODE, "2", path=path, now=NOW + timedelta(minutes=2))


def test_report_retry_then_resume(tmp_path, monkeypatch):
    root = tmp_path / "dispatch"
    reporting.enqueue(REF, "2026-10-13T06:00:00.000000Z", state_dir=root,
                      status="codex_failed", exit_code=1, terminal_notify=lambda record: None)
    writes = []
    original = reporting._write

    def track(path, data):
        writes.append(path.name)
        original(path, data)

    def unavailable(*args, **kwargs):
        raise OSError

    def delivered(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, "[]" if "per_page=100" in " ".join(argv) else "{}", "")

    monkeypatch.setattr(reporting, "_write", track)
    assert reporting.flush(state_dir=root, runner=unavailable)["pending"] == 1
    assert "report-cursor.json" in writes
    writes.clear()
    reads = []
    read_bytes = Path.read_bytes
    read_text = Path.read_text

    def track_read(method):
        def read(path, *args, **kwargs):
            if path.parent == root / "outbox" or path == root / "report-cursor.json":
                reads.append(path.name)
            return method(path, *args, **kwargs)
        return read

    monkeypatch.setattr(Path, "read_text", track_read(read_text))
    monkeypatch.setattr(Path, "read_bytes", track_read(read_bytes))
    for _ in range(10):
        assert reporting.flush(state_dir=root, runner=unavailable)["pending"] == 1
    assert reads.count("report-cursor.json") == 10 and len(reads) == 20
    assert writes == []
    assert reporting.flush(state_dir=root, runner=delivered)["sent"] == 1
    assert len(list((root / "delivered").glob("*.json"))) == 1
    assert reporting.flush(state_dir=root, runner=delivered)["sent"] == 0
