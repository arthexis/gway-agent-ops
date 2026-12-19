"""Only disposable lock/receipt fixtures; never dispatch work."""
import fcntl
import json
from pathlib import Path
import tempfile
import unittest
from subprocess import CompletedProcess
from gway_agent_ops import background_compute as compute
from unittest.mock import patch

from gway_agent_ops import maintenance_boundary as boundary
from gway_agent_ops.direct_recovery import direct_unit
from gway_agent_ops.reporting import _key


class MaintenanceBoundaryTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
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
        with patch.object(boundary,"observe",return_value={"capacity_state":"released","execution_terminal":False}):
            self.deferred("unresolved dispatch")
        self.accepted()
        self.report("finished",0)
        with boundary.held_dispatch_boundary(self.root) as proof:
            self.assertTrue(proof["dispatch_exit_evidence_verified"])
            self.assertTrue(record.exists())

    def test_terminal_timeout_does_not_prove_exit(self):
        self.accepted()
        path = self.report("codex_failed",None)
        observed = boundary.observe(self.ref,self.at,state_dir=self.root)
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
        root = self.root/"background"
        root.mkdir(mode=0o700)
        for name in ("registry.lock","worker.lock"):
            (root/name).touch(mode=0o600)
        return root

    def test_background_locks_held_and_workspace_scope_explicit(self):
        root = self.background_fixture()
        with boundary.held_owner_boundary(self.root,root) as proof:
            self.assertTrue(proof["background_covered"])
            self.assertTrue(proof["cooperating_workspace_writers_covered"])
            self.assertFalse(proof["external_writers_covered"])
            for path in (root/"registry.lock",root/"worker.lock",self.gate):
                with path.open("r+") as f:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)

    def test_background_pending_or_historical_launch_blocks(self):
        root = self.background_fixture()
        task = root/("a"*32)
        task.mkdir(mode=0o700)
        (task/"record.lock").touch(mode=0o600)
        record = task/"record.json"
        for state,attempts in (("queued",0),("uncertain",0),("succeeded",1)):
            record.write_text(json.dumps({"task_id":task.name,"state":state,
                                          "launch_attempts":attempts}))
            record.chmod(0o600)
            with self.assertRaises(ValueError):
                with boundary.held_owner_boundary(self.root,root):
                    self.fail("unproved background state admitted")
        record.write_text(json.dumps({"task_id":task.name,"state":"cancelled","launch_attempts":0}))
        with boundary.held_owner_boundary(self.root,root):
            with (task/"record.lock").open("r+") as f:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)

    def test_orphan_external_writer_record_blocks(self):
        root = self.background_fixture()
        writers = self.root/"workspace-writers"
        writers.mkdir(mode=0o700)
        (writers/"orphan.json").write_text("{}")
        with self.assertRaises(ValueError):
            with boundary.held_owner_boundary(self.root,root):
                self.fail("orphan writer admitted")

    def test_terminal_compute_receipt_and_unit_cleanup_reconciled(self):
        root = self.background_fixture()
        task = root/("a"*32)
        task.mkdir(mode=0o700)
        (task/"record.lock").touch(mode=0o600)
        row = {"task_id":task.name,"operation":"compute","source":"fixture","target":"/fixture",
               "policy":{},"sha256":"0"*64,"extract":False,"created_at":1,
               "compute_repository":"arthexis/fixture","compute_workspace":"b"*64,
               "state":"failed","error":"fixture_failure","launch_attempts":1,"compute_started":True}
        row["digest"] = compute.request_digest(row)
        receipt = {"task_id":task.name,"repository":row["compute_repository"],
                   "workspace_digest":row["compute_workspace"],"request_digest":row["digest"],
                   "state":row["state"],"error":row["error"],"cleanup_verified":True}
        row["compute_receipt"]=receipt
        row["compute_receipt_sha256"]=compute.digest(receipt)
        record=task/"record.json"
        record.write_text(json.dumps(row))
        record.chmod(0o600)
        unit="gway-background-"+task.name+".service"
        props=f"Id={unit}\nLoadState=loaded\nActiveState=failed\nMainPID=0\nControlGroup=/fixture/{unit}\nKillMode=control-group\nNoNewPrivileges=yes\n"
        with patch.object(boundary.subprocess,"run",return_value=CompletedProcess([],0,props,"")), patch(
                "gway_agent_ops.background.systemd_user_environment",return_value={}), patch.object(
                boundary,"_empty_unit_cgroup") as empty:
            before=record.read_bytes()
            with boundary.held_owner_boundary(self.root,root) as proof:
                self.assertTrue(proof["known_background_unit_cleanup_verified"])
                self.assertFalse(proof["backup_admitted"])
            self.assertEqual(empty.call_count,2)
            self.assertEqual(record.read_bytes(),before)
            empty.side_effect=ValueError("populated")
            with self.assertRaises(ValueError):
                with boundary.held_owner_boundary(self.root,root):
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
