"""No server, inference, node, or credential access."""
import json
import os
import socket
import sys
import time
from types import SimpleNamespace

import pytest

from gway_agent_ops import app_server_journal as journal, background, cli
from gway_agent_ops import managed_app_server as runner, interrupt_wake
from gway_agent_ops.app_server_transport import Wire, Unconfirmed
from test_managed_app_server import FakeWire, notice, THREAD, TURN, OTHER, REF, AT


def create(root, prior=None):
    return journal.Journal(REF, AT, root=root).create(workspace=root, codex_home=root,
        policy="a"*64, account="b"*64, prior=prior)


@pytest.mark.parametrize("mode", ["legacy", "watch", "lost", "unavailable"])
def test_idle_cost_and_cli_interrupt(mode, tmp_path, monkeypatch, capsys):
    if sys.platform != "linux" and mode in ("watch", "lost"):
        pytest.skip("Linux inotify")
    monkeypatch.setattr(journal, "DEFAULT_STATE", tmp_path)
    monkeypatch.setattr(cli, "load_runtime_environment", lambda: None)
    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    if mode == "unavailable":
        monkeypatch.setattr(interrupt_wake, "arm", lambda path: None)
    if mode == "lost":
        monkeypatch.setattr(interrupt_wake, "changed", lambda fd: False)
    reads, writes, clock = [], [], [100.0]
    original_read, original_write = background._read, background._atomic

    def read(path):
        reads.append(path)
        return original_read(path)

    def write(path, row):
        writes.append(path)
        return original_write(path, row)

    monkeypatch.setattr(background, "_read", read)
    monkeypatch.setattr(background, "_atomic", write)
    j = create(tmp_path, THREAD)

    class Local(FakeWire):
        def receive(self, interval=0.25, *, wake_fd=None):
            if self.inbox:
                return self.inbox.popleft()
            if clock[0] == 100:
                reads.clear()
                writes.clear()
            elif clock[0] == (109 if mode == "lost" else 110):
                assert len(reads) == (5 if mode in ("watch", "lost") else 40)
                assert writes == []
                for _ in range(2):
                    assert cli.main(["app-server-interrupt", REF, "--at", AT, "--json"]) == 0
                    assert json.loads(capsys.readouterr().out)["data"]["state"] == "interrupt_requested"
                assert writes == [j.path]
                if mode == "watch":
                    assert interrupt_wake.changed(wake_fd)
                    return None
            assert clock[0] < 113
            # Simulate incoming unrelated RPC traffic every 250 ms.
            clock[0] += 0.25
            return notice("turn/completed", threadId=THREAD,
                          turn={"id": OTHER, "status": "completed"})

        def send(self, msg):
            super().send(msg)
            if msg.get("method") == "turn/interrupt":
                assert clock[0] == (110 if mode == "watch" else 110.25)
                terminal = notice("turn/completed", threadId=THREAD,
                                  turn={"id": TURN, "status": "interrupted"})
                self.inbox.extend([{"id": 4, "result": {}}, terminal, terminal])

    wire = Local(tmp_path, question=False, auto_finish=False)
    result = runner.run_turn(wire, cwd=tmp_path, prompt="fixture", prior=THREAD,
        allow_questions=False, on_identity=j.transition, claim_interrupt=j.claim_interrupt,
        acknowledge_interrupt=j.acknowledge_interrupt,
        interrupt_path=None if mode == "legacy" else j.path)
    assert sum(msg.get("method") == "turn/interrupt" for msg in wire.sent) == 1
    assert any(msg.get("method") == "thread/resume" for msg in wire.sent)
    j.transition("process_reaped")
    assert journal.Journal(REF, AT, root=tmp_path).confirm(result.returncode)["interrupt"] == "acknowledged"
    assert writes == [j.path] * 5  # request, sent, ack, terminal, reaped


def test_wake_and_json_priority(tmp_path):
    j = create(tmp_path)
    j.transition("launch_pending", thread_id=THREAD)
    j.transition("acknowledged", thread_id=THREAD, turn_id=TURN)
    fd = interrupt_wake.arm(j.path)
    if fd is None:
        pytest.skip("watch unavailable")
    try:
        left, right = socket.socketpair()
        with left, right:
            wire = Wire(SimpleNamespace(stdout=left, stdin=left), time.monotonic() + 3)
            j.request_interrupt()
            right.sendall(b'{"id":4,"result":{}}\n')
            assert wire.receive(1, wake_fd=fd)["id"] == 4
            assert wire.receive(1, wake_fd=fd) is None
            assert interrupt_wake.changed(fd)
    finally:
        os.close(fd)


def test_foreign_account_cannot_signal_original_pipe(tmp_path):
    j = create(tmp_path)
    j.transition("launch_pending", thread_id=THREAD)
    j.transition("acknowledged", thread_id=THREAD, turn_id=TURN)
    background._atomic(j.path, dict(j.read(), account="d"*64, interrupt="requested"))
    with pytest.raises(Unconfirmed):
        j.claim_interrupt(THREAD, TURN)


def test_request_before_watch_and_first_turn_start(tmp_path):
    j = create(tmp_path)

    def transition(phase, **fields):
        j.transition(phase, **fields)
        if phase == "acknowledged":
            j.request_interrupt()  # Replacement predates watch registration.

    class Startup(FakeWire):
        def send(self, msg):
            super().send(msg)
            if msg.get("method") == "turn/interrupt":
                self.inbox.extend([{"id": 4, "result": {}},
                    notice("turn/completed", threadId=THREAD,
                           turn={"id": TURN, "status": "interrupted"})])

    wire = Startup(tmp_path, question=False, auto_finish=False)
    result = runner.run_turn(wire, cwd=tmp_path, prompt="fixture", allow_questions=False,
        on_identity=transition, claim_interrupt=j.claim_interrupt,
        acknowledge_interrupt=j.acknowledge_interrupt, interrupt_path=j.path)
    assert [msg.get("method") for msg in wire.sent].count("thread/start") == 1
    assert [msg.get("method") for msg in wire.sent].count("turn/interrupt") == 1
    j.transition("process_reaped")
    assert j.confirm(result.returncode)["terminal_status"] == "interrupted"
