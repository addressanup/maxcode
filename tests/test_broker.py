import os
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from harness_state import Conflict, StorageError
from harness_runtime.broker import CounterBroker
from harness_runtime.control import Runtime, owner_lock
from harness_runtime.processes import ProcessLaunchFailed, ProcessOwner, ProcessStopped
from harness_runtime.store import TaskStore, fixture_config


@unittest.skipUnless(sys.platform in ("linux", "darwin"), "POSIX counter broker")
class CounterBrokerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-broker-")
        self.runtime = Runtime(self.temp.name)
        self.store = self.runtime.store
        self.store.configure_queue(1)
        record = self.store.submit(fixture_config(steps=20, interval_ms=10),
                                   idempotency_key="counter")["snapshot"]
        self.task = record["task_id"]
        self.lock = owner_lock(self.runtime.directory, record["run_id"])
        self.lease = self.lock.__enter__()
        self.store.claim(self.task, "counter-owner", os.getpid())
        self.owner = ProcessOwner(self.store, self.task, "counter-owner", lambda: False)
        self.broker = CounterBroker(self.owner, self.lease)
        self.children = []

    def tearDown(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=10)
        if self.lock is not None:
            self.lock.__exit__(None, None, None)
        self.temp.cleanup()

    def release_lock(self):
        self.lock.__exit__(None, None, None)
        self.lock = None

    def capture_spawn(self):
        popen = subprocess.Popen

        def spawn(*args, **kwargs):
            child = popen(*args, **kwargs)
            self.children.append(child)
            return child
        return patch("harness_runtime.broker.subprocess.Popen", side_effect=spawn)

    def test_live_binding_survives_store_reopen_and_closes_after_one_attempt(self):
        observations = []
        started = self.store.started

        def inspect(pid):
            descriptor = self.broker.describe()
            current = TaskStore(self.runtime.directory / "state.sqlite3").get(self.task)
            resource = current["process_resources"][0]
            self.assertEqual(descriptor["resource_id"], resource["resource_id"])
            self.assertEqual(descriptor["owner_generation"], current["owner_generation"])
            self.assertEqual(descriptor["run_id"], current["run_id"])
            self.assertEqual(resource["pid"], pid)
            self.assertTrue(descriptor["handle_retained"])
            self.assertEqual(descriptor["recovery_class"], "retained_by_owner")
            self.assertEqual(descriptor["owner_loss"], "not_recoverable")
            observations.append(descriptor)
            started(self.task, self.owner.owner, pid)

        with self.capture_spawn() as spawn, patch.object(self.broker, "_started", side_effect=inspect):
            result = self.broker.run_counter(self.runtime.directory)
            self.assertEqual(result.returncode, 0)
            with self.assertRaises(Conflict):
                self.broker.run_counter(self.runtime.directory)
            with self.assertRaises(Conflict):
                self.broker.describe()
            with self.assertRaises(Conflict), patch("harness_runtime.broker.signal_child") as send:
                self.broker.signal(observations[0]["resource_id"], signal.SIGTERM)
            send.assert_not_called()
            self.assertEqual(spawn.call_count, 1)
        snapshot = self.store.finish(self.task, self.owner.owner, result.returncode)
        self.assertEqual(snapshot["run_state"], "finished")
        self.assertEqual(snapshot["process_resources"][0]["state"], "exited")
        self.assertEqual(snapshot["process_resources"][0]["resource_id"], observations[0]["resource_id"])
        self.assertEqual(self.store.queue_status()["occupied"], 0)

    def test_expired_lease_rejects_admission_and_cannot_reconstruct_a_broker(self):
        self.release_lock()
        self.assertFalse(self.lease.active)
        with patch("harness_runtime.broker.subprocess.Popen") as spawn:
            with self.assertRaises(Conflict):
                self.broker.run_counter(self.runtime.directory)
            with self.assertRaises(Conflict):
                CounterBroker(self.owner, self.lease)
            spawn.assert_not_called()
        self.assertEqual(self.store.get(self.task)["process_resources"], [])

    def test_foreign_run_lease_and_foreign_owner_are_rejected(self):
        other = self.store.submit(fixture_config(), idempotency_key="other")["snapshot"]
        with owner_lock(self.runtime.directory, other["run_id"]) as foreign:
            with self.assertRaises(Conflict):
                CounterBroker(self.owner, foreign)
        wrong_owner = ProcessOwner(self.store, self.task, "stale-owner", lambda: False)
        with self.assertRaises(Conflict):
            CounterBroker(wrong_owner, self.lease)
        with self.assertRaises(Conflict):
            CounterBroker(self.owner, None)

    def test_forked_lease_memory_does_not_authorize_control(self):
        child = os.fork()
        if child == 0:
            try:
                if self.lease.active:
                    os._exit(1)
                self.broker.run_counter(self.runtime.directory)
            except Conflict:
                os._exit(0)
            except BaseException:
                os._exit(2)
            os._exit(3)
        waited, status = os.waitpid(child, 0)
        self.assertEqual(waited, child)
        self.assertEqual(os.waitstatus_to_exitcode(status), 0)
        self.assertTrue(self.lease.active)

    def test_stale_generation_rejects_launch_before_any_resource_is_admitted(self):
        with self.store.database._transaction(write=True) as db:
            db.execute("UPDATE runtime_tasks SET owner_generation = 2 WHERE task_id = ?", (self.task,))
        with patch("harness_runtime.broker.subprocess.Popen") as spawn:
            with self.assertRaises(Conflict):
                self.broker.run_counter(self.runtime.directory)
            spawn.assert_not_called()
        self.assertEqual(self.store.get(self.task)["process_resources"], [])

    def test_generation_change_between_broker_check_and_admission_is_atomic(self):
        admit = self.store.process_admit

        def change_then_admit(*args, **kwargs):
            with self.store.database._transaction(write=True) as db:
                db.execute("UPDATE runtime_tasks SET owner_generation = 2 WHERE task_id = ?", (self.task,))
            return admit(*args, **kwargs)

        with patch.object(self.store, "process_admit", side_effect=change_then_admit):
            with patch("harness_runtime.broker.subprocess.Popen") as spawn:
                with self.assertRaises(Conflict):
                    self.broker.run_counter(self.runtime.directory)
                spawn.assert_not_called()
        self.assertEqual(self.store.get(self.task)["process_resources"], [])

    def test_cancellation_after_admission_creates_no_live_handle(self):
        admit = self.store.process_admit

        def cancel_after_admit(*args, **kwargs):
            resource = admit(*args, **kwargs)
            self.store.cancel(self.task, idempotency_key="cancel")
            return resource

        with patch.object(self.store, "process_admit", side_effect=cancel_after_admit):
            with patch("harness_runtime.broker.subprocess.Popen") as spawn:
                with self.assertRaises(ProcessStopped) as stopped:
                    self.broker.run_counter(self.runtime.directory)
                spawn.assert_not_called()
        self.assertTrue(stopped.exception.confirmed)
        snapshot = self.store.finish(self.task, self.owner.owner, None)
        self.assertEqual(snapshot["run_state"], "cancelled")
        self.assertEqual(snapshot["process_resources"][0]["state"], "not_started")
        self.assertEqual(self.store.queue_status()["occupied"], 0)

    def test_start_generation_race_cannot_publish_a_started_run(self):
        started = self.store.started

        def change_then_start(*args, **kwargs):
            with self.store.database._transaction(write=True) as db:
                db.execute("UPDATE runtime_tasks SET owner_generation = 2 WHERE task_id = ?", (self.task,))
            return started(*args, **kwargs)

        with self.capture_spawn(), patch.object(self.store, "started", side_effect=change_then_start):
            with self.assertRaises(Conflict):
                self.broker.run_counter(self.runtime.directory)
        self.assertIsNotNone(self.children[0].poll())
        self.assertIsNone(self.store.get(self.task)["process_pid"])
        self.release_lock()
        self.assertEqual(self.runtime.status(self.task)["run_state"], "interrupted")

    def test_output_generation_race_cannot_append_stale_progress(self):
        append = self.store.append_output

        def change_then_append(*args, **kwargs):
            with self.store.database._transaction(write=True) as db:
                db.execute("UPDATE runtime_tasks SET owner_generation = 2 WHERE task_id = ?", (self.task,))
            return append(*args, **kwargs)

        with self.capture_spawn(), patch.object(self.store, "append_output", side_effect=change_then_append):
            with self.assertRaises(Conflict):
                self.broker.run_counter(self.runtime.directory)
        self.assertIsNotNone(self.children[0].poll())
        self.assertEqual(self.store.get(self.task)["output"]["retained_bytes"], 0)
        self.release_lock()
        self.assertEqual(self.runtime.status(self.task)["run_state"], "interrupted")
        self.assertEqual(self.store.queue_status()["occupied"], 1)

    def test_stale_finish_cannot_release_capacity_after_counter_exit(self):
        self.broker.run_counter(self.runtime.directory)
        with self.store.database._transaction(write=True) as db:
            db.execute("UPDATE runtime_tasks SET owner_generation = 2 WHERE task_id = ?", (self.task,))
        with self.assertRaises(Conflict):
            self.store.finish(self.task, self.owner.owner, 0, expected_generation=1)
        self.assertEqual(self.store.queue_status()["occupied"], 1)

    def test_failed_spawn_is_not_started_and_cannot_be_retried(self):
        with patch("harness_runtime.broker.subprocess.Popen", side_effect=OSError("fixture fault")) as spawn:
            with self.assertRaises(ProcessLaunchFailed):
                self.broker.run_counter(self.runtime.directory)
            with self.assertRaises(Conflict):
                self.broker.run_counter(self.runtime.directory)
            self.assertEqual(spawn.call_count, 1)
        resource = self.store.get(self.task)["process_resources"][0]
        self.assertEqual(resource["state"], "not_started")
        self.assertIsNone(resource["pid"])

    def test_retained_handle_cleans_up_even_when_launch_record_write_fails(self):
        update = self.store.process_update

        def fail_running(*args, **kwargs):
            if args[3] == "running":
                self.assertTrue(self.broker.describe()["handle_retained"])
                raise StorageError("injected launch-record failure")
            return update(*args, **kwargs)

        with self.capture_spawn(), patch.object(self.store, "process_update", side_effect=fail_running):
            with self.assertRaises(StorageError):
                self.broker.run_counter(self.runtime.directory)
        self.assertIsNotNone(self.children[0].poll())
        self.release_lock()
        self.assertEqual(self.runtime.status(self.task)["run_state"], "interrupted")
        self.assertEqual(self.store.queue_status()["occupied"], 1)

    def test_owner_loss_cleans_only_retained_child_and_keeps_uncertainty(self):
        def lose_owner(pid):
            descriptor = self.broker.describe()
            self.store.interrupt(self.task)
            with patch("harness_runtime.broker.signal_child") as send:
                with self.assertRaises(Conflict):
                    self.broker.signal(descriptor["resource_id"], signal.SIGTERM)
                send.assert_not_called()

        with self.capture_spawn(), patch.object(self.broker, "_started", side_effect=lose_owner):
            with self.assertRaises(Conflict):
                self.broker.run_counter(self.runtime.directory)
        self.assertIsNotNone(self.children[0].poll())
        snapshot = self.store.get(self.task)
        self.assertEqual(snapshot["run_state"], "interrupted")
        self.assertEqual(snapshot["process_resources"][0]["state"], "unknown")
        self.assertEqual(self.store.queue_status()["occupied"], 1)
        with self.assertRaises(Conflict):
            CounterBroker(self.owner, self.lease)
        self.release_lock()
        with patch("harness_runtime.control.subprocess.Popen") as spawn:
            self.assertIsNone(self.runtime.launch(self.task))
            spawn.assert_not_called()

    def test_expired_live_handle_cannot_signal(self):
        def expire_while_live(pid):
            descriptor = self.broker.describe()
            self.release_lock()
            with patch("harness_runtime.broker.signal_child") as send:
                with self.assertRaises(Conflict):
                    self.broker.signal(descriptor["resource_id"], signal.SIGTERM)
                self.broker.signal(descriptor["resource_id"], signal.SIGKILL, emergency=True)
                send.assert_not_called()
            # Test-only retained Popen cleanup, never a PID from the descriptor.
            self.children[0].kill()

        with self.capture_spawn(), patch.object(self.broker, "_started", side_effect=expire_while_live):
            with self.assertRaises(Conflict):
                self.broker.run_counter(self.runtime.directory)
        self.assertEqual(self.runtime.status(self.task)["run_state"], "interrupted")


if __name__ == "__main__":
    unittest.main()
