"""Only disposable lock/receipt fixtures; never dispatch work."""
import fcntl
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
import tempfile
import threading
import unittest
import zipfile
from contextlib import contextmanager
from subprocess import CompletedProcess
from types import SimpleNamespace
from gway_agent_ops import background, background_compute as compute, workspace_access
from unittest.mock import patch

from gway_agent_ops import maintenance_boundary as boundary, coordination, reporting, capacity, workspace
from gway_agent_ops.dispatch import preparation_gate
from gway_agent_ops.executor import _prepare_workspace
from gway_agent_ops.progress import ProgressRecorder
from gway_agent_ops.direct_recovery import direct_unit
from gway_agent_ops.reporting import _key
from gway_agent_ops.observation import observe


class MaintenanceBoundaryTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        config = patch.object(coordination, "load_config", return_value=None)
        config.start()
        self.addCleanup(config.stop)
        self.fixture_root = Path(t.name)
        self.root = self.fixture_root/"dispatch"
        self.root.mkdir(mode=0o700)
        (self.root/"requests").mkdir(mode=0o700)
        self.gate = self.root/"requests/submission.lock"
        self.gate.touch(mode=0o600)
        self.writer = self.root/"execution-repo-fixture.lock"
        self.writer.touch(mode=0o600)

    def test_holds_original_locks_for_context(self):
        with boundary.held_dispatch_boundary(self.root) as proof:
            self.assertTrue(proof["dispatch_gate_held"])
            self.assertFalse(proof["backup_admitted"])
            self.assertFalse(proof["background_covered"])
            for path in (self.gate,self.writer):
                with path.open("r+") as f:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with self.gate.open("r+") as f:
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)

    def test_busy_writer_never_yields(self):
        with self.writer.open("r+") as f:
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                with boundary.held_dispatch_boundary(self.root):
                    self.fail("busy writer admitted")

    ref = "arthexis/fixture#1"
    at = "2026-12-16T00:00:00.000000Z"

    def write_record(self, path, row):
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.write_text(json.dumps(row)+"\n")
        path.chmod(0o600)
        return path

    def accepted(self, **fields):
        return self.write_record(self.root/"accepted.jsonl",
                                 {"issue":self.ref,"at":self.at,"accepted_at":self.at,**fields})

    def report(self, status, code, *, folder="outbox"):
        return self.write_record(self.root/folder/(_key(self.ref,self.at)+".json"),
                                 {"issue":self.ref,"at":self.at,"status":status,"exit_code":code,
                                  "marker":"agent-dispatch:"+_key(self.ref,self.at)})

    def deferred(self, message):
        with self.assertRaisesRegex(ValueError,message):
            with boundary.held_dispatch_boundary(self.root):
                self.fail("unverified execution admitted")

    def test_capacity_release_is_not_terminal(self):
        record = self.write_record(self.root/"requests/fixture.json",
                                   {"issue":self.ref,"at":self.at})
        self.deferred("unresolved dispatch")
        self.accepted()
        self.report("finished",0)
        with boundary.held_dispatch_boundary(self.root) as proof:
            self.assertTrue(proof["dispatch_exit_evidence_verified"])
            self.assertTrue(record.exists())

    def test_terminal_timeout_does_not_prove_exit(self):
        self.accepted()
        path = self.report("codex_failed",None)
        observed = observe(self.ref,self.at,state_dir=self.root)
        self.assertTrue(observed["execution_terminal"])
        before = path.read_bytes()
        self.deferred("dispatch process termination unverified")
        self.assertEqual(path.read_bytes(),before)
        # Missing exit code has the same evidential weight as null.
        row = json.loads(before)
        del row["exit_code"]
        self.write_record(path,row)
        self.deferred("dispatch process termination unverified")

    def test_terminal_report_requires_consistent_integer_exit_or_cleanup(self):
        self.accepted()
        for status,code in (("finished",None),("finished",1),("codex_failed",0),
                            ("interrupted",None),("interrupted",1)):
            with self.subTest(status=status,code=code):
                self.report(status,code)
                self.deferred("dispatch process termination unverified")
        self.report("finished",True)
        self.deferred("invalid report exit code")
        for status,code in (("finished",0),("codex_failed",1),("codex_failed",-9)):
            with self.subTest(status=status,code=code):
                self.report(status,code)
                with boundary.held_dispatch_boundary(self.root) as proof:
                    self.assertTrue(proof["dispatch_exit_evidence_verified"])
                    self.assertFalse(proof["backup_admitted"])

    def test_delivery_and_release_are_not_cleanup_evidence(self):
        self.accepted()
        self.report("codex_failed",None,folder="delivered")
        self.deferred("dispatch process termination unverified")
        self.write_record(self.root/"released"/(_key(self.ref,self.at)+".json"),
                          {"issue":self.ref,"at":self.at,"state":"released"})
        self.deferred("dispatch process termination unverified")

    def test_recorded_direct_supervisor_must_prove_exact_inactive_invocation(self):
        unit = direct_unit(self.ref,self.at)
        supervisor = {"unit":unit,"invocation_id":"a"*32,"cgroup":"/fixture/"+unit}
        self.accepted(direct_supervisor=supervisor)
        props = {"LoadState":"loaded","InvocationID":supervisor["invocation_id"],
                 "KillMode":"control-group","Restart":"no","MainPID":"0","ControlPID":"0",
                 "ActiveState":"failed","SubState":"failed","TasksCurrent":"0",
                 "ControlGroup":supervisor["cgroup"]}
        def observed(**changes):
            return CompletedProcess([],0,"".join(f"{k}={v}\n" for k,v in {**props,**changes}.items()),"")
        with patch("gway_agent_ops.direct_recovery.systemd_user_environment",return_value={}), patch.object(
                boundary.subprocess,"run",return_value=observed()) as run:
            self.report("interrupted",None)
            with boundary.held_dispatch_boundary(self.root) as proof:
                self.assertTrue(proof["dispatch_exit_evidence_verified"])
            self.assertEqual(run.call_args.args[0][:4],["systemctl","--user","show",unit])
            for status,code in (("codex_failed",None),("finished",0)):
                with self.subTest(status=status,code=code):
                    self.report(status,code)
                    for changed in ({"InvocationID":"b"*32},{"TasksCurrent":"1"},
                                    {"ActiveState":"active","SubState":"running"},
                                    {"LoadState":"not-found"}):
                        run.return_value=observed(**changed)
                        self.deferred("direct_supervisor_not_inactive")
            self.accepted(direct_supervisor={**supervisor,"unit":"other.service"})
            self.deferred("invalid dispatch supervisor evidence")

    def test_resume_cannot_borrow_original_supervisor_proof(self):
        self.accepted()
        self.report("finished",0)
        self.write_record(self.root/"quota-resumes"/(_key(self.ref,self.at)+".json"),{})
        with patch("gway_agent_ops.quota_resume.record_for",return_value={"phase":"running","generation":1}):
            self.deferred("dispatch resume cleanup unverified")
        with patch("gway_agent_ops.quota_resume.record_for",return_value={"phase":"settled","generation":1}), patch(
                "gway_agent_ops.quota_resume._inactive",side_effect=ValueError("quota_resume_supervision_missing")):
            self.deferred("quota_resume_supervision_missing")

    def test_duplicate_acceptance_is_not_a_cleanup_authority(self):
        ledger = self.accepted()
        row = ledger.read_text()
        ledger.write_text(row+row)
        self.report("finished",0)
        self.deferred("duplicate dispatch acceptance evidence")

    def test_maintenance_reads_acceptance_journal_once_for_all_identities(self):
        first=self.accepted()
        second_ref="arthexis/fixture#2"
        second_at=self.at
        with first.open("a") as stream:
            stream.write(json.dumps({"issue":second_ref,"at":second_at,"accepted_at":second_at})+"\n")
        self.report("finished",0)
        key=_key(second_ref,second_at)
        self.write_record(self.root/"outbox"/(key+".json"),
                          {"issue":second_ref,"at":second_at,"marker":"agent-dispatch:"+key,
                           "status":"finished","exit_code":0})
        with patch.object(boundary,"_read",wraps=boundary._read) as read:
            with boundary.held_dispatch_boundary(self.root):
                pass
            self.assertEqual(sum(call.args[0]==first for call in read.call_args_list),1)

    def test_aggregate_byte_limit_shared_across_dispatch_and_background(self):
        ledger=self.accepted()
        report=self.report("finished",0)
        root=self.background_fixture()
        task=self.background_task(root)
        record=self.write_record(task/"record.json",self.prelaunch_row(task.name))
        limit=ledger.stat().st_size+report.stat().st_size+record.stat().st_size-1
        with patch.object(boundary,"_EVIDENCE_BYTES",limit):
            with boundary.held_dispatch_boundary(self.root):
                pass
            self.background_deferred(root,"aggregate evidence byte bound")
        # Failed observation released all original locks, did not edit evidence.
        with self.owner_context(root):
            pass

    def test_directory_iteration_obeys_aggregate_entry_bound(self):
        for index in range(20):
            (self.root/("unrelated-"+str(index))).touch(mode=0o600)
        with patch.object(boundary,"_EVIDENCE_ENTRIES",10):
            self.deferred("aggregate evidence entry bound")
        with boundary.held_dispatch_boundary(self.root):
            pass

    def test_shared_deadline_limits_supervisor_calls_and_unwinds_all_locks(self):
        self.accepted()
        self.report("finished",0)
        root=self.background_fixture()
        task=self.background_task(root)
        row=self.compute_row(task.name,launch_attempts=1,worker_started=True,
                             terminal_before_launch=False,compute_started=True)
        self.write_record(task/"record.json",row)
        now=[0.0]
        real=boundary._terminal_observation
        def terminal(*args):
            result=real(*args)
            now[0]=26.0  # dispatch consumed most of the one observation budget
            return result
        unit="gway-background-"+task.name+".service"
        props=(f"Id={unit}\nLoadState=loaded\nActiveState=failed\nSubState=failed\n"
               f"MainPID=0\nControlPID=0\nControlGroup=/fixture/{unit}\n"
               "KillMode=control-group\nRestart=no\nNoNewPrivileges=yes\n")
        timeouts=[]
        def manager(*args,**kwargs):
            timeouts.append(kwargs["timeout"])
            now[0]+=3
            return CompletedProcess([],0,props,"")
        with patch.object(boundary,"time",SimpleNamespace(monotonic=lambda: now[0])), patch.object(
                boundary,"_terminal_observation",side_effect=terminal), patch.object(
                boundary.subprocess,"run",side_effect=manager), patch.object(
                boundary,"_empty_unit_cgroup"), patch(
                "gway_agent_ops.background.systemd_user_environment",return_value={}):
            self.background_deferred(root,"maintenance observation deadline exceeded")
        self.assertEqual(timeouts,[4.0,1.0])
        for path in (self.gate,self.writer,root/"registry.lock",root/"worker.lock",task/"record.lock"):
            with path.open("r+") as fd:
                fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)

    def test_all_autonomous_producer_locks_are_held_and_initialized(self):
        # These names are the existing public implementation locks, not a
        # test-generated list derived from the maintenance implementation.
        paths = (
            "report.lock", "continuations/wake.lock", "continuations/continuation.lock",
            "initial-await-intents/sweep.lock", "quota-resume-recovery.lock",
            "quota-resume-scheduler.lock", "quota-probe.lock",
            "quota-suspensions/suspension.lock", "external-watches/sweep.lock",
            "external-watches/registry.lock", "scoped-continuations/scope.lock",
            "external-lease-sweep.lock", "distributed-lease-sweep.lock",
            "workspace-session-sweep.lock", "workspace-sessions/registry.lock",
        )
        self.assertFalse((self.root/"report.lock").exists())
        with boundary.held_dispatch_boundary(self.root) as proof:
            self.assertTrue(proof["dispatch_producer_locks_held"])
            for relative in paths:
                with self.subTest(relative=relative), (self.root/relative).open("r+") as fd:
                    self.assertEqual(os.fstat(fd.fileno()).st_mode & 0o777,0o600)
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        # No lock is left held, or removed after the context.
        for relative in paths:
            with (self.root/relative).open("r+") as fd:
                fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)

    def test_any_independent_producer_blocks_without_leaking_submission_gate(self):
        for relative in boundary._PRODUCER_LOCKS:
            path = self.root/relative
            path.parent.mkdir(mode=0o700, exist_ok=True)
            path.touch(mode=0o600)
            with self.subTest(relative=relative), path.open("r+") as fd:
                fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    with boundary.held_dispatch_boundary(self.root):
                        self.fail("active producer admitted")
                with self.gate.open("r+") as gate:
                    fcntl.flock(gate,fcntl.LOCK_EX|fcntl.LOCK_NB)

    def test_report_delivery_cannot_move_outbox_or_cursor_during_capture(self):
        self.accepted()
        receipt = self.report("finished",0)
        original = receipt.read_bytes()
        with patch.object(reporting,"deliver") as deliver:
            with boundary.held_dispatch_boundary(self.root):
                result = reporting.flush(state_dir=self.root)
                self.assertEqual(result,{"sent":0,"pending":1})
                self.assertEqual(receipt.read_bytes(),original)
                self.assertFalse((self.root/"report-cursor.json").exists())
                self.assertFalse((self.root/"delivered").exists())
                deliver.assert_not_called()
            self.assertEqual(reporting.flush(state_dir=self.root),{"sent":1,"pending":0})
            deliver.assert_called_once()
            self.assertFalse(receipt.exists())

    def test_optional_producer_directory_cannot_be_a_symlink(self):
        (self.root/"external-watches").symlink_to(self.root/"requests",target_is_directory=True)
        self.deferred("dispatch path is not a regular directory")
        self.assertFalse((self.root/"requests/registry.lock").exists())

    def mailbox(self):
        config={"epoch":"a"*32,"members":["gway-001"]}
        active=patch.object(coordination,"load_config",return_value=config)
        host=patch.object(coordination.socket,"gethostname",return_value="gway-001")
        active.start()
        host.start()
        self.addCleanup(active.stop)
        self.addCleanup(host.stop)
        box = coordination.Mailbox(self.root,config,node="gway-001")
        with box.tx():
            pass
        return box.path

    def test_mailbox_native_writer_transaction_is_held_without_modification(self):
        path = self.mailbox()
        before = path.read_bytes()
        with boundary.held_dispatch_boundary(self.root) as proof:
            self.assertTrue(proof["coordination_mailbox_writer_fenced"])
            self.assertTrue(proof["coordination_mailbox_present"])
            with sqlite3.connect(path,timeout=0) as db:
                with self.assertRaisesRegex(sqlite3.OperationalError,"locked"):
                    db.execute("BEGIN IMMEDIATE")
            self.assertEqual(path.read_bytes(),before)
        self.assertEqual(path.read_bytes(),before)
        with sqlite3.connect(path,timeout=0) as db:
            db.execute("BEGIN IMMEDIATE")
            db.rollback()

    def test_mailbox_busy_missing_or_unreleased_defers_without_mutating(self):
        with patch.object(coordination,"load_config",return_value={"epoch":"a"*32}):
            self.deferred("configured coordination mailbox unavailable")
        self.assertFalse((self.root/coordination.DB).exists())
        path = self.mailbox()
        with sqlite3.connect(path,timeout=0) as db:
            db.execute("BEGIN IMMEDIATE")
            self.deferred("coordination mailbox writer busy")
            db.rollback()
            db.execute("INSERT INTO quota_intents VALUES (?,?,?,?,?,?)",
                       ("fixture","fixture","fixture","gway-001","pending",None))
        before=path.read_bytes()
        self.deferred("unresolved coordination mailbox evidence")
        self.assertEqual(path.read_bytes(),before)

    def test_historical_unresolved_probe_or_session_blocks_even_with_free_locks(self):
        path = self.write_record(self.root/"quota-probe.json",
                                 {"schema":1,"account":"a"*64,"nonce":"b"*64,
                                  "epoch":"c"*32,"phase":"requested"})
        self.deferred("unresolved quota probe evidence")
        path.unlink()
        sid="d"*32
        session=self.write_record(self.root/"workspace-sessions"/(sid+".json"),
                                  {"schema":1,"id":sid,"repository":"arthexis/fixture",
                                   "epoch":"e"*32,"token":"f"*64,"ttl":1800,"phase":"opening"})
        self.deferred("unresolved workspace session evidence")
        row=json.loads(session.read_text())
        self.write_record(session,{**row,"phase":"closed"})
        with boundary.held_dispatch_boundary(self.root) as proof:
            self.assertTrue(proof["dispatch_producer_locks_held"])

    def test_preacceptance_checkout_preparation_holds_original_gate_and_inherits_it(self):
        inherited = None
        def provision(root,repo,*,gate_fd):
            nonlocal inherited
            self.assertTrue(capacity.locked(self.gate))
            self.assertEqual(os.fstat(gate_fd).st_ino,self.gate.stat().st_ino)
            inherited=os.dup(gate_fd)
            return root
        try:
            with patch.object(capacity,"issue_mode",return_value=False), patch.object(
                    workspace,"provision",side_effect=provision), patch(
                    "gway_agent_ops.workspace_parking.snapshot",return_value={}):
                self.assertEqual(_prepare_workspace(self.root,"arthexis/fixture",self.ref,self.root),(self.root,{}))
            self.assertFalse((self.root/"accepted.jsonl").exists())
            self.assertTrue(capacity.locked(self.gate))
            with self.assertRaises(BlockingIOError):
                with boundary.held_dispatch_boundary(self.root):
                    self.fail("inherited preparation lock did not defer")
            os.close(inherited)
            inherited=None
            with boundary.held_dispatch_boundary(self.root):
                self.assertTrue(capacity.locked(self.gate))
        finally:
            if inherited is not None:
                os.close(inherited)

    def test_mutating_git_invocation_passes_preparation_descriptor(self):
        with preparation_gate(self.root) as fd, patch.object(
                workspace.subprocess,"run",return_value=CompletedProcess([],0,"","")) as run:
            workspace._git(["clone","fixture"],pass_fds=(fd,))
            self.assertEqual(run.call_args.kwargs["pass_fds"],(fd,))

    def test_normal_writer_retirement_waits_for_submission_then_preserves_return_code(self):
        entered, finish, retiring = threading.Event(), threading.Event(), threading.Event()
        errors, results = [], []
        original_lock=background._lock
        repo="arthexis/fixture"
        lock=capacity.repo_lock(self.root,repo)
        record=self.root/"workspace-writers"/(lock.stem+".json")

        @contextmanager
        def tracked_lock(path, *, nonblocking=False):
            if path==self.gate and not nonblocking:
                retiring.set()
            with original_lock(path,nonblocking=nonblocking) as fd:
                yield fd

        def runner(argv, **kwargs):
            self.assertTrue(capacity.locked(lock))
            self.assertEqual(os.fstat(kwargs["pass_fds"][0]).st_ino,lock.stat().st_ino)
            entered.set()
            if not finish.wait(3):
                raise AssertionError("fixture retirement not released")
            return subprocess.run(argv, **kwargs)

        def run():
            try:
                results.append(workspace_access.run(repo,[sys.executable, "-c", "raise SystemExit(7)"],actor="remote",
                                cwd=self.root,root=self.root,runner=runner))
            except BaseException as exc:
                errors.append(exc)

        with patch.object(background,"_lock",side_effect=tracked_lock), patch.object(workspace,"_validate"):
            thread=threading.Thread(target=run,daemon=True)
            thread.start()
            try:
                self.assertTrue(entered.wait(3))
                with self.gate.open("r+") as gate:
                    fcntl.flock(gate,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    original=record.read_bytes()
                    finish.set()
                    self.assertTrue(retiring.wait(3))
                    self.assertTrue(capacity.locked(lock))
                    self.assertEqual(record.read_bytes(),original)
                    self.assertEqual(results,[])
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertEqual(errors,[])
                self.assertEqual(results,[7])
                self.assertFalse(record.exists())
                self.assertFalse(capacity.locked(lock))
                with boundary.held_dispatch_boundary(self.root):
                    pass
            finally:
                finish.set()
                thread.join(3)

    def test_progress_shutdown_must_wait_for_its_writer_before_dispatch_unlock(self):
        from unittest.mock import Mock
        recorder=ProgressRecorder(self.ref,self.at,state_dir=self.root)
        recorder._thread=Mock()
        recorder.__exit__(None,None,None)
        recorder._thread.join.assert_called_once_with()

    def test_lease_record_and_missing_gate_fail_closed(self):
        folder = self.root/"distributed-leases"
        folder.mkdir(mode=0o700)
        (folder/"fixture.json").write_text("{}")
        with self.assertRaisesRegex(ValueError,"lease evidence"):
            with boundary.held_dispatch_boundary(self.root):
                self.fail("lease admitted")
        self.gate.unlink()
        with self.assertRaises(FileNotFoundError):
            with boundary.held_dispatch_boundary(self.root):
                self.fail("missing lock admitted")
        self.assertFalse(self.gate.exists())

    def test_unsafe_lock_rejected(self):
        self.writer.unlink()
        self.writer.symlink_to(self.gate)
        with self.assertRaises(OSError):
            with boundary.held_dispatch_boundary(self.root):
                self.fail("symlink accepted")

    def background_fixture(self):
        root = self.fixture_root/"background"
        root.mkdir(mode=0o700)
        for name in ("registry.lock","worker.lock"):
            (root/name).touch(mode=0o600)
        return root

    def owner_context(self,root):
        return boundary._held_owner_boundary(self.root,root,expected_uid=os.getuid(),canonical=False)

    @contextmanager
    def canonical_fixture(self):
        from gway_agent_ops import dispatch
        uid=os.getuid()
        if uid==0:
            self.skipTest("canonical installed owner must be unprivileged")
        home=self.fixture_root/"home"
        state=home/".local/share/gway-agent-ops"
        d,b=state/"dispatch",state/"background"
        for path in (d,b,d/"requests"):
            path.mkdir(mode=0o700,parents=True)
        for lock in (d/"requests/submission.lock",b/"registry.lock",b/"worker.lock"):
            lock.touch(mode=0o600)
        account=SimpleNamespace(pw_uid=uid,pw_dir=str(home))
        with patch.object(boundary.pwd,"getpwuid",return_value=account), patch.object(
                Path,"home",return_value=home), patch.object(dispatch,"DEFAULT_STATE",d), patch.object(
                background,"STATE",b):
            yield uid,d,b

    def test_canonical_owner_identity_is_exact_and_live_only(self):
        with self.canonical_fixture() as (uid,d,b):
            writer=d/"execution-fixture.lock"
            writer.touch(mode=0o600)
            with boundary.held_owner_boundary(d,b,expected_uid=uid) as proof:
                binding=proof["owner_identity"]
                self.assertEqual(binding["uid"],uid)
                self.assertIs(binding["canonical_roots"],True)
                self.assertEqual(proof.recheck(),binding)
                self.assertEqual(binding["held_lock_count"],len(boundary._PRODUCER_LOCKS)+4)
                for path,row in zip((d/"requests/submission.lock",b/"registry.lock",b/"worker.lock"),
                                    binding["fixed_locks"]):
                    info=path.stat()
                    self.assertEqual(row,{"path":str(path),"device":info.st_dev,"inode":info.st_ino})
                self.assertFalse(proof["backup_admitted"])
            with self.assertRaisesRegex(ValueError,"no longer held"):
                proof.recheck()

    def test_canonical_owner_rejects_wrong_uid_home_and_private_roots_before_locking(self):
        with self.canonical_fixture() as (uid,d,b):
            other=self.background_fixture()
            for args, message in (((d,b,uid+1),"exact maintenance owner UID"),
                                  ((d,other,uid),"canonical AgentOps state roots"),
                                  ((d,d,uid),"state roots overlap"),
                                  ((d,b,True),"exact maintenance owner UID")):
                with self.subTest(args=args), self.assertRaisesRegex(ValueError,message):
                    with boundary.held_owner_boundary(args[0],args[1],expected_uid=args[2]):
                        self.fail("wrong identity admitted")
            with patch.object(Path,"home",return_value=self.fixture_root), self.assertRaisesRegex(
                    ValueError,"canonical maintenance owner home"):
                with boundary.held_owner_boundary(d,b,expected_uid=uid):
                    self.fail("spoofed HOME admitted")
            self.assertFalse((d/"report.lock").exists())
            self.assertFalse((other/"report.lock").exists())

    def test_owner_binding_rejects_replaced_lock_and_releases_original_descriptor(self):
        root=self.background_fixture()
        renamed=self.writer.with_suffix(".old")
        with self.owner_context(root) as proof:
            self.writer.rename(renamed)
            self.writer.touch(mode=0o600)
            with self.assertRaisesRegex(ValueError,"evidence inode replaced"):
                proof.recheck()
            with renamed.open("r+") as fd, self.assertRaises(BlockingIOError):
                fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with renamed.open("r+") as fd:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)

    def test_owner_binding_rejects_replaced_or_symlinked_root(self):
        root=self.background_fixture()
        alias=self.fixture_root/"alias"
        alias.symlink_to(root,target_is_directory=True)
        with self.assertRaisesRegex(ValueError,"canonical maintenance directory"):
            with self.owner_context(alias):
                self.fail("symlink root admitted")
        with self.owner_context(root) as proof:
            original=root.with_name("background-original")
            root.rename(original)
            root.mkdir(mode=0o700)
            with self.assertRaisesRegex(ValueError,"maintenance directory replaced"):
                proof.recheck()

    def test_existing_owner_lock_order_is_preserved(self):
        root=self.background_fixture()
        task=self.background_task(root)
        self.write_record(task/"record.json",self.prelaunch_row(task.name))
        original=boundary._existing_lock
        acquired=[]
        @contextmanager
        def recorded(path,*,initialize=False):
            with original(path,initialize=initialize) as fd:
                acquired.append(path)
                if path==root/"registry.lock":
                    for prior in (self.gate,self.writer,self.root/"report.lock"):
                        with prior.open("r+") as held, self.assertRaises(BlockingIOError):
                            fcntl.flock(held,fcntl.LOCK_EX|fcntl.LOCK_NB)
                yield fd
        with patch.object(boundary,"_existing_lock",side_effect=recorded):
            with self.owner_context(root) as proof:
                self.assertFalse(proof["owner_identity"]["canonical_roots"])
                self.assertEqual(acquired,[self.gate,self.writer,
                    *(self.root/name for name in boundary._PRODUCER_LOCKS),
                    root/"registry.lock",root/"worker.lock",task/"record.lock"])
                proof.recheck()

    def test_background_locks_held_and_workspace_scope_explicit(self):
        root = self.background_fixture()
        with self.owner_context(root) as proof:
            self.assertTrue(proof["background_covered"])
            self.assertTrue(proof["cooperating_workspace_writers_covered"])
            self.assertFalse(proof["external_writers_covered"])
            for path in (root/"registry.lock",root/"worker.lock",self.gate):
                with path.open("r+") as f:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)

    def background_task(self,root,task_id="a"*32):
        task=root/task_id
        task.mkdir(mode=0o700)
        (task/"record.lock").touch(mode=0o600)
        return task

    def prelaunch_row(self,task_id,**changes):
        row = {"task_id":task_id,"operation":"extract","source":"/fixture/input",
               "target":"/fixture/output","policy":dict(background.DEFAULTS),
               "sha256":None,"extract":True,"created_at":1,"updated_at":2,
               "state":"cancelled","stage":"queued","error":"cancelled",
               "bytes_done":0,"files_done":0,"launch_attempts":0,
               "worker_started":False,"terminal_before_launch":True,**changes}
        row["digest"]=background._request_digest(row)
        return row

    def compute_row(self,task_id,**changes):
        row=self.prelaunch_row(task_id,operation="compute",source="fixture",
                             sha256="0"*64,compute_repository="arthexis/fixture",
                             compute_workspace="b"*64,state="failed",stage="failed",
                             **{"error":"fixture_failure","compute_started":False,**changes})
        row["digest"]=compute.request_digest(row)
        proof={"task_id":task_id,"repository":row["compute_repository"],
               "workspace_digest":row["compute_workspace"],"request_digest":row["digest"],
               "state":row["state"],"error":row["error"],"cleanup_verified":True}
        row["compute_receipt"]=proof
        row["compute_receipt_sha256"]=compute.digest(proof)
        return row

    def background_deferred(self,root,message):
        with self.assertRaisesRegex(ValueError,message):
            with self.owner_context(root):
                self.fail("unproved background state admitted")

    def test_background_pending_or_historical_launch_blocks(self):
        root=self.background_fixture()
        task=self.background_task(root)
        path=task/"record.json"
        for state in ("queued","uncertain"):
            self.write_record(path,self.prelaunch_row(task.name,state=state))
            self.background_deferred(root,"unresolved background task")
        row=self.prelaunch_row(task.name,state="succeeded",stage="succeeded",error=None,
                               worker_started=True,launch_attempts=1,terminal_before_launch=False)
        self.write_record(path,row)
        self.background_deferred(root,"invalid_background_task_record")
        self.write_record(path,self.prelaunch_row(task.name))
        with self.owner_context(root):
            with (task/"record.lock").open("r+") as f:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)

    def test_background_malformed_records_never_supply_cleanup_evidence(self):
        root=self.background_fixture()
        task=self.background_task(root)
        path=task/"record.json"
        row=self.prelaunch_row(task.name)
        variants=(
            {"operation":"unknown"},{"policy":{}},{"digest":"a"*64},
            {"launch_attempts":False},{"launch_attempts":-1},{"launch_attempts":"0"},
            {"worker_started":0},{"compute_started":"false"},{"terminal_before_launch":1},
            {"state":"succeeded","stage":"succeeded","error":None},
            {"created_at":True},{"stage":"unknown"},{"bytes_done":1},
        )
        with patch.object(boundary.subprocess,"run",side_effect=AssertionError("manager called")):
            for updates in variants:
                with self.subTest(updates=updates):
                    self.write_record(path,{**row,**updates})
                    self.background_deferred(root,"invalid_background_task_record")
            for missing in ("launch_attempts","worker_started","terminal_before_launch"):
                with self.subTest(missing=missing):
                    current={k:v for k,v in row.items() if k!=missing}
                    self.write_record(path,current)
                    self.background_deferred(root,"invalid_background_task_record|background launch evidence unavailable")
            # A bare historical cancellation is not a launch receipt.
            self.write_record(path,{"task_id":task.name,"state":"cancelled","launch_attempts":0})
            self.background_deferred(root,"invalid_background_task_record")
            path.write_text(json.dumps(row).replace('"launch_attempts": 0','"launch_attempts": 1, "launch_attempts": 0'))
            self.background_deferred(root,"duplicate background record field")

    def test_prelaunch_record_cannot_hide_worker_artifacts(self):
        root=self.background_fixture()
        task=self.background_task(root)
        self.write_record(task/"record.json",self.prelaunch_row(task.name))
        artifact=task/"archive.part"
        artifact.touch(mode=0o600)
        self.background_deferred(root,"unexpected background prelaunch evidence")
        artifact.unlink()
        cancel=self.write_record(task/"cancel.json",{"cancelled":1})
        self.background_deferred(root,"invalid background cancellation evidence")
        self.write_record(cancel,{"cancelled":True})
        with self.owner_context(root):
            pass

    def test_prelaunch_compute_requires_valid_receipt_even_when_never_started(self):
        root=self.background_fixture()
        task=self.background_task(root)
        row=self.compute_row(task.name)
        path=self.write_record(task/"record.json",row)
        with patch.object(boundary.subprocess,"run",side_effect=AssertionError("manager called")):
            with self.owner_context(root):
                pass
            self.write_record(path,{**row,"compute_receipt_sha256":"c"*64})
            self.background_deferred(root,"compute_receipt_invalid")

    def test_real_scheduler_prelaunch_cancel_writes_positive_evidence(self):
        root=self.background_fixture()
        data=self.root/"data"
        data.mkdir(mode=0o700)
        source=data/"archive.zip"
        source.write_bytes(b"fixture")
        with patch.object(background,"STATE",root), patch.object(background,"DOWNLOAD_ROOT",data), patch.object(
                background,"CONFIG",self.root/"config"/"absent-config"), patch.object(
                background.subprocess,"run",side_effect=AssertionError("launch or manager query")):
            row=background.start("extract",str(source),str(data/"output"))
            tid=row["task_id"]
            background.cancel(tid)
            self.assertFalse(background.tick()["dispatched"])
            row=json.loads((root/tid/"record.json").read_text())
            self.assertEqual(row["launch_attempts"],0)
            self.assertIs(row["worker_started"],False)
            self.assertIs(row["terminal_before_launch"],True)
            with self.owner_context(root):
                pass

    def test_worker_entry_is_recorded_before_any_payload_effect(self):
        root=self.background_fixture()
        data=self.root/"data"
        data.mkdir(mode=0o700)
        source=data/"archive.zip"
        source.write_bytes(b"fixture")
        with patch.object(background,"STATE",root), patch.object(background,"DOWNLOAD_ROOT",data), patch.object(
                background,"CONFIG",self.root/"config"/"absent-config"):
            row=background.start("extract",str(source),str(data/"output"))
            tid=row["task_id"]
            # Force the worker to stop before any payload, I/O outside the
            # record, network or executable call. Even this path is no
            # longer a scheduler-only termination.
            with patch.object(background,"_policy",side_effect=background.TaskError("fixture_failure")):
                background.worker(tid)
            row=json.loads((root/tid/"record.json").read_text())
            self.assertIs(row["worker_started"],True)
            self.assertEqual(row["state"],"failed")
            self.assertNotIn("terminal_before_launch",row)
            self.assertEqual(row["archive_completion"]["state"],"failed")
            path=root/tid/"record.json"
            before=path.read_bytes()
            with patch.object(boundary.subprocess,"run",side_effect=AssertionError("manager called")):
                with self.owner_context(root):
                    pass
                self.assertEqual(path.read_bytes(),before)
                # The scheduler can also write a failure; without the exact
                # worker receipt, a terminal status alone cannot prove return.
                row.pop("archive_completion")
                row.pop("archive_completion_sha256")
                self.write_record(path,row)
                self.background_deferred(root,"noncompute launch cleanup not proven")

    def test_archive_worker_completion_and_legacy_success_are_read_only(self):
        root=self.background_fixture()
        data=self.root/"data"
        data.mkdir(mode=0o700)
        source=data/"archive.zip"
        with zipfile.ZipFile(source,"w") as archive:
            archive.writestr("fixture.txt","fixture")
        with patch.object(background,"STATE",root), patch.object(background,"DOWNLOAD_ROOT",data), patch.object(
                background,"CONFIG",self.root/"config"/"absent-config"), patch.object(
                background,"_pressure",return_value=None), patch.dict(background.DEFAULTS,{"min_disk_bytes":1}):
            row=background.start("extract",str(source),str(data/"output"))
            tid=row["task_id"]
            background.worker(tid)
            path=root/tid/"record.json"
            before=path.read_bytes()
            row=json.loads(before)
            self.assertEqual(row["state"],"succeeded")
            self.assertEqual((data/"output"/"fixture.txt").read_text(),"fixture")
            with patch.object(boundary.subprocess,"run",side_effect=AssertionError("manager called")):
                with self.owner_context(root):
                    pass
                self.assertEqual(path.read_bytes(),before)
                tampered={**row,"archive_completion":{**row["archive_completion"],"request_digest":"b"*64}}
                self.write_record(path,tampered)
                self.background_deferred(root,"archive completion")
                # A successful original-style record has a verified archive
                # hash and atomic publication outcome, without new counters.
                legacy={k:v for k,v in row.items() if k not in
                        ("archive_completion","archive_completion_sha256","worker_started","launch_attempts")}
                self.write_record(path,legacy)
                before=path.read_bytes()
                with self.owner_context(root):
                    pass
                self.assertEqual(path.read_bytes(),before)
                legacy.pop("archive_sha256")
                self.write_record(path,legacy)
                self.background_deferred(root,"archive completion")

    def test_collected_compute_requires_positive_exit_and_available_manager(self):
        root=self.background_fixture()
        task=self.background_task(root)
        row=self.compute_row(task.name,launch_attempts=1,worker_started=True,
                             terminal_before_launch=False,compute_started=True)
        row["compute_receipt"]["exit_code"]=7
        row["compute_receipt_sha256"]=compute.digest(row["compute_receipt"])
        path=self.write_record(task/"record.json",row)
        before=path.read_bytes()
        unit="gway-background-"+task.name+".service"
        missing=CompletedProcess([],1,
                  f"Id={unit}\nLoadState=not-found\nActiveState=inactive\nSubState=dead\n"
                  "MainPID=0\nControlPID=0\nControlGroup=\nInvocationID=\n","")
        manager=CompletedProcess([],0,"252\n","")
        with patch("gway_agent_ops.background.systemd_user_environment",return_value={}), patch.object(
                boundary,"_empty_unit_cgroup",side_effect=AssertionError("collected cgroup inspected")), patch.object(
                boundary.subprocess,"run",side_effect=[missing,manager,missing]) as run:
            with self.owner_context(root):
                pass
            self.assertEqual(run.call_count,3)
            self.assertEqual(path.read_bytes(),before)
        with patch("gway_agent_ops.background.systemd_user_environment",return_value={}), patch.object(
                boundary.subprocess,"run",side_effect=[missing,CompletedProcess([],1,"","failed")]):
            self.background_deferred(root,"manager unavailable")
        changed=CompletedProcess([],1,missing.stdout.replace("MainPID=0","MainPID=123"),"")
        with patch("gway_agent_ops.background.systemd_user_environment",return_value={}), patch.object(
                boundary.subprocess,"run",side_effect=[missing,manager,changed]):
            self.background_deferred(root,"collected unit cleanup unconfirmed")
        row["compute_receipt"].pop("exit_code")
        row["compute_receipt_sha256"]=compute.digest(row["compute_receipt"])
        self.write_record(path,row)
        with patch("gway_agent_ops.background.systemd_user_environment",return_value={}), patch.object(
                boundary.subprocess,"run",return_value=missing):
            self.background_deferred(root,"collected unit retirement evidence unavailable")

    def test_orphan_external_writer_record_blocks(self):
        root = self.background_fixture()
        writers = self.root/"workspace-writers"
        writers.mkdir(mode=0o700)
        (writers/"orphan.json").write_text("{}")
        with self.assertRaises(ValueError):
            with self.owner_context(root):
                self.fail("orphan writer admitted")

    def test_terminal_compute_receipt_and_unit_cleanup_reconciled(self):
        root = self.background_fixture()
        task = root/("a"*32)
        task.mkdir(mode=0o700)
        (task/"record.lock").touch(mode=0o600)
        row=self.compute_row(task.name,launch_attempts=1,worker_started=True,
                             terminal_before_launch=False,compute_started=True)
        record=task/"record.json"
        record.write_text(json.dumps(row))
        record.chmod(0o600)
        unit="gway-background-"+task.name+".service"
        props=f"Id={unit}\nLoadState=loaded\nActiveState=failed\nSubState=failed\nMainPID=0\nControlPID=0\nControlGroup=/fixture/{unit}\nKillMode=control-group\nRestart=no\nNoNewPrivileges=yes\n"
        with patch.object(boundary.subprocess,"run",return_value=CompletedProcess([],0,props,"")), patch(
                "gway_agent_ops.background.systemd_user_environment",return_value={}), patch.object(
                boundary,"_empty_unit_cgroup") as empty:
            before=record.read_bytes()
            with self.owner_context(root) as proof:
                self.assertTrue(proof["known_background_unit_cleanup_verified"])
                self.assertFalse(proof["backup_admitted"])
            self.assertEqual(empty.call_count,2)
            self.assertEqual(record.read_bytes(),before)
            empty.side_effect=ValueError("populated")
            with self.assertRaises(ValueError):
                with self.owner_context(root):
                    self.fail("populated unit admitted")

    def test_empty_unit_cgroup_requires_recursive_populated_zero(self):
        group=self.root/"fixture.service"
        group.mkdir()
        events=group/"cgroup.events"
        events.write_text("populated 0\nfrozen 0\n")
        boundary._empty_unit_cgroup(group)
        for text in ("populated 1\n","frozen 0\n","populated 0\npopulated 1\n"):
            events.write_text(text)
            with self.assertRaises(ValueError):
                boundary._empty_unit_cgroup(group)


if __name__ == "__main__":
    unittest.main()
