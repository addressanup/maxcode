import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from legacy_runtime import remove_session_bindings

from harness_state import Conflict, StorageError
from harness_runtime.control import Runtime, child_environment, owner_lock
from harness_runtime.processes import ProcessOwner, ProcessStopped, run_process, signal_child
from harness_runtime.store import TaskStore, fixture_config


@unittest.skipUnless(sys.platform in ("linux", "darwin"), "POSIX process ownership")
class ProcessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.runtime = Runtime(self.temp.name)
        self.store = self.runtime.store
        self.task = self.store.submit(fixture_config(steps=1), idempotency_key="create")["snapshot"]["task_id"]
        self.lock = owner_lock(self.runtime.directory, self.store.get(self.task)["run_id"])
        self.assertTrue(self.lock.__enter__())
        self.store.claim(self.task, "owner-" + "a" * 32, os.getpid())
        self.owner = ProcessOwner(self.store, self.task, "owner-" + "a" * 32, lambda: False)
        self.children = []

    def tearDown(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=60)
        self.lock.__exit__(None, None, None)
        self.temp.cleanup()

    def run_child(self, script, **kwargs):
        return run_process([sys.executable, "-I", "-c", script], cwd=self.temp.name,
                           env=child_environment(), owner=self.owner, purpose="fixture",
                           timeout=kwargs.pop("timeout", 5), **kwargs)

    def capture_popen(self, before=None):
        popen = subprocess.Popen

        def launch(*args, **kwargs):
            if before:
                before()
            child = popen(*args, **kwargs)
            self.children.append(child)
            return child
        return launch

    def resources(self):
        return self.store.get(self.task)["process_resources"]

    def test_launch_intent_is_visible_before_spawn_and_exit_survives_reopen(self):
        def before():
            snapshot = TaskStore(self.runtime.directory / "state.sqlite3").get(self.task)
            self.assertEqual(snapshot["process_resources"][0]["state"], "launching")
            self.assertIsNone(snapshot["process_resources"][0]["pid"])

        with patch("harness_runtime.processes.subprocess.Popen", side_effect=self.capture_popen(before)):
            result = self.run_child("print('owned output')")
        self.assertEqual(result.stdout, b"owned output\n")
        resource = self.resources()[0]
        self.assertEqual(resource["state"], "exited")
        self.assertEqual(resource["pid"], self.children[0].pid)
        self.assertEqual(resource["exit_code"], 0)
        self.assertEqual(resource["owner_generation"], 1)
        self.assertEqual(resource["scope"], "direct_child")
        self.assertEqual(TaskStore(self.runtime.directory / "state.sqlite3").get(self.task)["process_resources"], [resource])
        events = self.store.events_after(self.task, {"stream": "task_control", "task_id": self.task, "sequence": 0})["events"]
        self.assertEqual([e["type"] for e in events if "resource_id" in e["payload"]],
                         ["process.admitted", "process.running", "process.exited"])
        self.assertTrue(all(e["payload"]["resource_id"] == resource["resource_id"]
                            for e in events if "resource_id" in e["payload"]))

    def test_failed_admission_event_starts_no_process(self):
        with self.store.database._transaction(write=True) as db:
            db.execute("""CREATE TRIGGER reject_process BEFORE INSERT ON runtime_events
                WHEN json_extract(NEW.body, '$.type') = 'process.admitted'
                BEGIN SELECT RAISE(ABORT, 'test admission fault'); END""")
        with patch("harness_runtime.processes.subprocess.Popen") as popen:
            with self.assertRaises(StorageError):
                self.run_child("print('must not run')")
            popen.assert_not_called()
        self.assertEqual(self.resources(), [])

    def test_cancellation_after_admission_prevents_spawn(self):
        admit = self.store.process_admit

        def cancel_after_intent(*args, **kwargs):
            resource_id = admit(*args, **kwargs)
            self.store.cancel(self.task, idempotency_key="cancel")
            return resource_id

        with patch.object(self.store, "process_admit", side_effect=cancel_after_intent):
            with patch("harness_runtime.processes.subprocess.Popen") as popen:
                with self.assertRaises(ProcessStopped) as stopped:
                    self.run_child("print('must not run')")
                popen.assert_not_called()
        self.assertTrue(stopped.exception.confirmed)
        self.assertEqual(self.resources()[0]["state"], "not_started")
        self.assertIsNone(self.resources()[0]["pid"])
        self.assertEqual(self.store.finish(self.task, self.owner.owner, None)["run_state"], "cancelled")

    def test_spawn_after_cancellation_race_is_stopped_and_reaped(self):
        def cancel_before_spawn():
            self.store.cancel(self.task, idempotency_key="racing-cancel")

        with patch("harness_runtime.processes.subprocess.Popen", side_effect=self.capture_popen(cancel_before_spawn)):
            with self.assertRaises(ProcessStopped) as stopped:
                self.run_child("import time; time.sleep(5)")
        self.assertEqual(stopped.exception.reason, "cancellation_requested")
        self.assertTrue(stopped.exception.confirmed)
        self.assertIsNotNone(self.children[0].poll())
        self.assertEqual(self.resources()[0]["state"], "exited")

    def test_live_handle_is_cleaned_up_if_pid_recording_fails(self):
        update = self.store.process_update

        def fail_running(task, owner, resource, state, **fields):
            if state == "running":
                raise StorageError("injected PID recording failure")
            return update(task, owner, resource, state, **fields)

        with patch.object(self.store, "process_update", side_effect=fail_running):
            with patch("harness_runtime.processes.subprocess.Popen", side_effect=self.capture_popen()):
                with self.assertRaises(StorageError):
                    self.run_child("import time; time.sleep(5)")
        self.assertIsNotNone(self.children[0].poll())
        self.assertEqual(self.resources()[0]["state"], "exited")
        self.assertEqual(self.resources()[0]["pid"], self.children[0].pid)

    def test_owner_generation_and_terminal_state_cannot_be_rewritten(self):
        resource = self.store.process_admit(self.task, self.owner.owner, "fixture", "a" * 64)
        with self.assertRaises(Conflict):
            self.store.process_update(self.task, "other-owner", resource, "running", pid=123)
        with self.store.database._transaction(write=True) as db:
            db.execute("UPDATE runtime_tasks SET owner_generation = 2 WHERE task_id = ?", (self.task,))
        with self.assertRaises(Conflict):
            self.owner.update(resource, "running", pid=123)
        with self.store.database._transaction(write=True) as db:
            db.execute("UPDATE runtime_tasks SET owner_generation = 1 WHERE task_id = ?", (self.task,))
        self.owner.update(resource, "running", pid=123)
        with self.assertRaises(Conflict):
            self.owner.update(resource, "exited", pid=456, exit_code=0)
        self.owner.update(resource, "exited", pid=123, exit_code=0)
        with self.assertRaises(Conflict):
            self.owner.update(resource, "running", pid=123)
        with self.assertRaises(Conflict):
            self.owner.update(resource, "exited", pid=123, exit_code=1)

    def test_owner_loss_marks_intent_unknown_and_never_signals_saved_pid(self):
        resource = self.store.process_admit(self.task, self.owner.owner, "fixture", "a" * 64)
        self.owner.update(resource, "running", pid=os.getpid())
        with patch("harness_runtime.processes.os.killpg") as killpg:
            snapshot = self.store.interrupt(self.task)
            self.assertIsNone(self.runtime.launch(self.task))
            killpg.assert_not_called()
        self.assertEqual(snapshot["process_resources"][0]["state"], "unknown")
        self.assertIsNone(snapshot["process_resources"][0]["exit_code"])
        self.assertEqual(snapshot["run_state"], "interrupted")

    def test_crash_after_spawn_before_resource_pid_record_never_replays(self):
        task = self.store.submit(fixture_config(steps=1, interval_ms=1), idempotency_key="crash")["snapshot"]["task_id"]
        script = """
import os, sys
from harness_runtime.control import Runtime
from harness_runtime.supervisor import supervise
runtime = Runtime(sys.argv[1])
update = runtime.store.process_update
def crash_on_running(task, owner, resource, state, **fields):
    if state == 'running':
        os._exit(74)
    return update(task, owner, resource, state, **fields)
runtime.store.process_update = crash_on_running
supervise(runtime, sys.argv[2])
"""
        child = subprocess.Popen([sys.executable, "-c", script, self.temp.name, task],
                                 env=child_environment(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.children.append(child)
        self.assertEqual(child.wait(timeout=60), 74)
        snapshot = self.runtime.status(task)
        self.assertEqual(snapshot["run_state"], "interrupted")
        self.assertEqual(snapshot["process_resources"][0]["state"], "unknown")
        self.assertIsNone(snapshot["process_resources"][0]["pid"])
        self.assertIsNone(self.runtime.launch(task))

    def test_unknown_child_blocks_another_launch_and_confirmed_finish(self):
        resource = self.store.process_admit(self.task, self.owner.owner, "fixture", "a" * 64)
        self.owner.update(resource, "unknown", reason="lost_launch_response")
        with self.assertRaises(Conflict):
            self.store.process_admit(self.task, self.owner.owner, "fixture", "b" * 64)
        with self.assertRaises(Conflict):
            self.store.finish(self.task, self.owner.owner, 0)
        with self.assertRaises(Conflict):
            self.owner.update(resource, "running", pid=123)

    def test_failed_signal_delivery_reports_unconfirmed_termination(self):
        with patch("harness_runtime.processes.subprocess.Popen", side_effect=self.capture_popen()):
            with patch("harness_runtime.processes.signal_child"), \
                    patch("harness_runtime.processes.TERM_GRACE_SECONDS", 0.01), \
                    patch("harness_runtime.processes.KILL_GRACE_SECONDS", 0.02):
                with self.assertRaises(ProcessStopped) as stopped:
                    self.run_child("import time; time.sleep(5)", timeout=0.01)
        self.assertFalse(stopped.exception.confirmed)
        self.assertIsNone(self.children[0].poll())
        self.assertEqual(self.resources()[0]["state"], "unknown")
        self.assertIsNone(self.resources()[0]["exit_code"])

    def test_completed_child_no_longer_authorizes_group_signal(self):
        child = subprocess.Popen([sys.executable, "-I", "-c", "pass"], start_new_session=True)
        self.children.append(child)
        child.wait(timeout=60)
        with patch("harness_runtime.processes.os.killpg") as killpg:
            signal_child(child, signal.SIGTERM)
            killpg.assert_not_called()

    def test_slow_stop_record_does_not_consume_roots_term_grace(self):
        update = self.store.process_update

        def slow_stop(task, owner, resource, state, **fields):
            if state == "stopping":
                time.sleep(0.4)
            return update(task, owner, resource, state, **fields)

        def cancel_when_ready(pid):
            deadline = time.monotonic() + 5
            while not os.path.exists(os.path.join(self.temp.name, "ready")):
                if time.monotonic() >= deadline:
                    self.fail("Child did not install its TERM handler")
                time.sleep(0.01)
            self.store.cancel(self.task, idempotency_key="slow-stop")

        script = """
import os, signal, time
def graceful(signum, frame):
    time.sleep(0.3)
    os._exit(0)
signal.signal(signal.SIGTERM, graceful)
open('ready', 'w').close()
time.sleep(5)
"""
        with patch.object(self.store, "process_update", side_effect=slow_stop):
            with self.assertRaises(ProcessStopped) as stopped:
                self.run_child(script, on_start=cancel_when_ready)
        self.assertEqual(stopped.exception.reason, "cancellation_requested")
        self.assertTrue(stopped.exception.confirmed)
        self.assertEqual(stopped.exception.returncode, 0)
        self.assertEqual(self.resources()[0]["exit_code"], 0)

    def test_format_two_migration_preserves_receipts_and_marks_legacy_tracking(self):
        original = self.store.submit(fixture_config(), idempotency_key="legacy")
        original["snapshot"] = {k: v for k, v in original["snapshot"].items()
                                if k not in ("session", "owner_generation", "process_tracking", "process_resources", "execution_scope")}
        with self.store.database._transaction(write=True) as db:
            remove_session_bindings(db)
            for column in ("owner_generation", "process_tracking", "process_resources", "execution_scope"):
                db.execute("ALTER TABLE runtime_tasks DROP COLUMN " + column)
            db.execute("DROP TABLE runtime_queue")
            db.execute("DROP INDEX runtime_queue_order")
            db.execute("UPDATE runtime_format SET version = 2")
            db.execute("UPDATE runtime_requests SET receipt = ? WHERE key = 'legacy'", (json.dumps(original),))
        migrated = TaskStore(self.runtime.directory / "state.sqlite3")
        self.assertEqual(migrated.submit(fixture_config(), idempotency_key="legacy"), original)
        active = migrated.get(self.task)
        self.assertEqual(active["process_tracking"], "legacy_untracked")
        self.assertEqual(active["process_resources"], [])
        self.assertEqual(active["owner_generation"], 1)
        with self.assertRaises(Conflict):
            migrated.finish(self.task, self.owner.owner, 0)
        with self.assertRaises(Conflict):
            migrated.process_admit(self.task, self.owner.owner, "fixture", "a" * 64)
        self.assertEqual(migrated.interrupt(self.task)["run_state"], "interrupted")
        queued = original["snapshot"]["task_id"]
        self.assertEqual(migrated.claim(queued, "new-owner", os.getpid())["process_tracking"], "direct_children")


if __name__ == "__main__":
    unittest.main()
