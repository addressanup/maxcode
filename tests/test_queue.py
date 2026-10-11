import base64
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from legacy_runtime import remove_session_bindings
from session_assertions import assert_session_history

import harness_runtime
import jsonschema
from harness_state import Artifact, InvalidSnapshot, SessionStore, StorageError
from harness_runtime.control import Runtime, child_environment, service_lock
from harness_runtime.service import DispatchFailed, QueueService, run_service, service_status
from harness_runtime.store import ACTIVE, RUNTIME_FORMAT, TERMINAL, TaskStore, fixture_config


TIMEOUT = 60


class QueueStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.runtime = Runtime(self.temp.name)
        self.store = self.runtime.store

    def tearDown(self):
        self.temp.cleanup()

    def submit(self, key):
        return self.store.submit(fixture_config(), idempotency_key=key)["snapshot"]["task_id"]

    def test_configuration_is_opt_in_persistent_and_validated(self):
        self.assertIsNone(self.store.queue_status()["max_active"])
        self.assertIsNone(self.store.queue_status()["available"])
        first = self.store.configure_queue(2)
        self.assertEqual(first["config_version"], 1)
        self.assertEqual(self.store.configure_queue(2), first)
        self.assertEqual(TaskStore(self.runtime.directory / "state.sqlite3").queue_status(), first)
        for invalid in (None, 0, 33, True, "2", 1.5):
            with self.subTest(value=invalid), self.assertRaises(InvalidSnapshot):
                self.store.configure_queue(invalid)
        self.assertEqual(self.store.queue_status(), first)
        self.assertEqual(self.store.configure_queue(1)["config_version"], 2)

    def test_concurrent_claims_share_capacity_and_confirmed_finish_releases_it(self):
        self.store.configure_queue(2)
        tasks = [self.submit(str(i)) for i in range(12)]
        with ThreadPoolExecutor(max_workers=12) as pool:
            claimed = list(pool.map(lambda task: self.store.claim(task, "owner", os.getpid()), tasks))
        admitted = [item["task_id"] for item in claimed if item is not None]
        self.assertEqual(len(admitted), 2)
        self.assertEqual(self.store.queue_status()["occupied"], 2)
        waiting = next(task for task in tasks if task not in admitted)
        snapshot = self.store.get(waiting)
        self.assertEqual(snapshot["reason_code"], "execution_capacity_wait")
        self.assertIsNone(self.store.claim(waiting, "owner", os.getpid()))
        self.assertEqual(self.store.get(waiting), snapshot)  # No repeated wait events.
        self.store.finish(admitted[0], "owner", 0)
        self.assertIsNotNone(self.store.claim(waiting, "owner", os.getpid()))
        self.assertEqual(self.store.queue_status()["occupied"], 2)

    def test_interrupted_reservation_survives_reopen_and_cancel(self):
        self.store.configure_queue(1)
        task, waiting = self.submit("owner"), self.submit("waiting")
        self.store.claim(task, "owner", os.getpid())
        self.store.interrupt(task)
        self.store.cancel(task, idempotency_key="cancel-uncertain")
        reopened = TaskStore(self.runtime.directory / "state.sqlite3")
        self.assertEqual(reopened.queue_status()["interrupted"], 1)
        self.assertEqual(reopened.queue_status()["available"], 0)
        self.assertIsNone(reopened.claim(waiting, "other", os.getpid()))
        self.assertIsNone(reopened.claim(task, "other", os.getpid()))

    def test_lower_limit_does_not_evict_existing_runs(self):
        first, second, queued = [self.submit(str(i)) for i in range(3)]
        self.store.claim(first, "owner", os.getpid())
        self.store.claim(second, "owner", os.getpid())
        self.store.configure_queue(1)
        self.assertEqual(self.store.queue_status()["occupied"], 2)
        self.assertIsNone(self.store.claim(queued, "owner", os.getpid()))
        self.store.finish(first, "owner", 0)
        self.assertIsNone(self.store.claim(queued, "owner", os.getpid()))
        self.store.cancel(second, idempotency_key="cancel-active")
        self.assertEqual(self.store.queue_status()["occupied"], 1)
        self.store.finish(second, "owner", -15)
        self.assertIsNotNone(self.store.claim(queued, "owner", os.getpid()))

    def test_failed_claim_event_rolls_back_capacity(self):
        self.store.configure_queue(1)
        task = self.submit("fault")
        with self.store.database._transaction(write=True) as db:
            db.execute("""CREATE TRIGGER reject_claim BEFORE INSERT ON runtime_events
                WHEN NEW.body LIKE '%run.starting%'
                BEGIN SELECT RAISE(ABORT, 'test fault'); END""")
        with self.assertRaises(StorageError):
            self.store.claim(task, "owner", os.getpid())
        self.assertEqual(self.store.queue_status()["available"], 1)
        self.assertEqual(self.store.get(task)["run_state"], "queued")

    def test_format_four_migration_preserves_receipts_and_counts_old_owners(self):
        root = Path(__file__).resolve().parents[1]
        document = json.loads((root / "schemas/examples/session-state.v1.json").read_text())
        bundle = json.loads((root / "schemas/examples/session-state.v1.artifacts.json").read_text())
        artifacts = tuple(Artifact(name, item["media_type"], base64.b64decode(item["data"]))
                          for name, item in bundle["artifacts"].items())
        canonical = SessionStore(self.runtime.directory / "state.sqlite3")
        canonical.create(document, artifacts=artifacts, idempotency_key="canonical")
        config = fixture_config()
        receipt = self.store.submit(config, idempotency_key="old")
        task = receipt["snapshot"]["task_id"]
        self.store.claim(task, "old-owner", 123)
        before = self.store.get(task)
        before["session"] = None
        receipt["snapshot"].pop("session")
        with self.store.database._transaction(write=True) as db:
            remove_session_bindings(db)
            db.execute("DROP TABLE runtime_queue")
            db.execute("DROP INDEX runtime_queue_order")
            db.execute("UPDATE runtime_format SET version = 4")
            receipt_bytes = db.execute("SELECT receipt FROM runtime_requests WHERE key = 'old'").fetchone()[0]
        reopened = TaskStore(self.runtime.directory / "state.sqlite3")
        self.assertEqual(canonical.get(document["session_id"]), document)
        for artifact in artifacts:
            self.assertEqual(canonical.get_artifact(document["session_id"], artifact.reference), artifact.data)
        self.assertEqual(reopened.get(task), before)
        self.assertEqual(reopened.submit(config, idempotency_key="old"), receipt)
        self.assertEqual(reopened.configure_queue(1)["available"], 0)
        with reopened.database._transaction() as db:
            self.assertEqual(db.execute("SELECT version FROM runtime_format").fetchone()[0], RUNTIME_FORMAT)
            self.assertEqual(db.execute("SELECT receipt FROM runtime_requests WHERE key = 'old'").fetchone()[0], receipt_bytes)

    def test_migration_fault_rolls_back_new_objects_and_version(self):
        with self.store.database._transaction(write=True) as db:
            remove_session_bindings(db)
            db.execute("DROP TABLE runtime_queue")
            db.execute("DROP INDEX runtime_queue_order")
            db.execute("UPDATE runtime_format SET version = 4")
            db.execute("""CREATE TRIGGER reject_format BEFORE UPDATE ON runtime_format
                BEGIN SELECT RAISE(ABORT, 'test fault'); END""")
            before = list(db.iterdump())
        with self.assertRaises(StorageError):
            TaskStore(self.runtime.directory / "state.sqlite3")
        with self.store.database._transaction() as db:
            self.assertEqual(list(db.iterdump()), before)
            self.assertEqual(db.execute("SELECT version FROM runtime_format").fetchone()[0], 4)
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE name IN ('runtime_queue', 'runtime_queue_order')").fetchall(), [])

    def test_queue_selection_is_oldest_first_and_ignores_cancelled_tasks(self):
        with patch("harness_runtime.store._now", return_value="2026-10-08T00:00:00.000000Z"):
            tasks = sorted(self.submit(str(i)) for i in range(5))
        self.store.cancel(tasks[0], idempotency_key="skip-cancelled")
        self.assertEqual(self.store.queued_task_ids(2), tasks[1:3])

    def test_dispatch_failure_does_not_retry_or_change_queued_task(self):
        self.store.configure_queue(1)
        task = self.submit("failure")
        service = QueueService(self.runtime)
        with patch.object(self.runtime, "launch", side_effect=OSError("test spawn failure")):
            with self.assertRaises(OSError):
                service.tick()
        self.assertEqual(self.store.get(task)["run_state"], "queued")
        process = unittest.mock.Mock()
        process.poll.return_value = 1
        service.children[task] = process
        with patch.object(self.runtime, "launch") as launch, self.assertRaises(DispatchFailed):
            service.tick()
        launch.assert_not_called()


@unittest.skipUnless(sys.platform in ("linux", "darwin"), "POSIX queue service")
class QueueServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.runtime = Runtime(self.temp.name)
        self.store = self.runtime.store
        self.services = []
        self.supervisors = []

    def tearDown(self):
        for process in self.services:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=TIMEOUT)
        for task in self.store.list_tasks(1000):
            if task["run_state"] in ACTIVE or task["run_state"] == "queued":
                self.store.cancel(task["task_id"], idempotency_key="cleanup-" + task["task_id"])
                self.wait(lambda: self.runtime.status(task["task_id"])["run_state"] in TERMINAL)
        for process in self.supervisors:
            process.wait(timeout=TIMEOUT)
        self.temp.cleanup()

    def wait(self, condition):
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            value = condition()
            if value:
                return value
            time.sleep(0.025)
        self.fail("Timed out waiting for queue service condition")

    def argv(self, *args):
        return [sys.executable, "-m", "harness_runtime", "--state-dir", self.temp.name] + list(args)

    def validate(self, stdout, stderr):
        self.assertEqual(stderr, "", stderr)
        response = json.loads(stdout)
        schema = json.loads(Path(harness_runtime.__file__).with_name("diagnostic-cli.v1.schema.json").read_text())
        jsonschema.Draft202012Validator(schema).validate(response)
        return response

    def cli(self, *args):
        result = subprocess.run(self.argv(*args), cwd="/", env=child_environment(),
                                capture_output=True, text=True, timeout=TIMEOUT)
        return result.returncode, self.validate(result.stdout, result.stderr)

    def start(self, maximum=1):
        process = subprocess.Popen(self.argv("service", "run", "--max-active", str(maximum)),
                                   cwd="/", env=child_environment(), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.services.append(process)
        def ready():
            if process.poll() is not None:
                stdout, stderr = process.communicate()
                self.fail("Service exited during startup: %r %s %s" % (process.returncode, stdout, stderr))
            return service_status(self.runtime)["lock_held"] and self.store.queue_status()["max_active"] == maximum
        self.wait(ready)
        return process

    def stop(self, process):
        process.terminate()
        stdout, stderr = process.communicate(timeout=TIMEOUT)
        self.assertEqual(process.returncode, 0)
        return self.validate(stdout, stderr)

    def submit(self, key, steps=1, interval=1, scope="direct_child"):
        return self.store.submit(fixture_config(steps, interval), idempotency_key=key,
                                 process_scope=scope)["snapshot"]["task_id"]

    def test_enqueue_service_drains_queue_with_one_execution_per_task(self):
        code, response = self.cli("run", "--fixture", "counter", "--steps", "1", "--interval-ms", "1",
                                  "--idempotency-key", "queued-cli", "--enqueue")
        self.assertEqual(code, 0)
        task = response["result"]["snapshot"]["task_id"]
        self.assertEqual(response["result"]["snapshot"]["run_state"], "queued")
        tasks = [task] + [self.submit(str(i)) for i in range(5)]
        cancelled = self.submit("cancelled")
        self.store.cancel(cancelled, idempotency_key="cancel-before-service")
        service = self.start(2)
        self.wait(lambda: all(self.runtime.status(task)["run_state"] == "finished" for task in tasks))
        for task in tasks:
            events = self.store.events_after(task, {"stream": "task_control", "task_id": task, "sequence": 0})["events"]
            self.assertEqual(sum(event["type"] == "run.starting" for event in events), 1)
        self.assertEqual(self.store.get(cancelled)["process_resources"], [])
        code, response = self.cli("service", "status")
        self.assertEqual(code, 0)
        self.assertTrue(response["result"]["service"]["lock_held"])
        self.assertEqual(response["result"]["service"]["queue"]["occupied"], 0)
        stopped = self.stop(service)["result"]["service"]
        self.assertFalse(stopped["lock_held"])
        self.assertEqual(stopped["reason_code"], "service_stop_requested")

    def test_second_service_cannot_change_the_running_services_limit(self):
        service = self.start(1)
        code, response = self.cli("service", "run", "--max-active", "2")
        self.assertEqual(code, 11)
        self.assertEqual(response["error"]["code"], "service_already_running")
        self.assertEqual(self.store.queue_status()["max_active"], 1)
        self.stop(service)

    def test_service_start_waits_for_a_transient_status_probe(self):
        with service_lock(self.runtime.directory) as acquired:
            self.assertTrue(acquired)
            process = subprocess.Popen(self.argv("service", "run", "--max-active", "1"),
                                       cwd="/", env=child_environment(), stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
            self.services.append(process)
            time.sleep(0.2)
        self.wait(lambda: service_status(self.runtime)["lock_held"] and
                  self.store.queue_status()["max_active"] == 1)
        self.stop(process)

    def test_status_probe_releases_lock_before_reading_queue(self):
        original = self.store.queue_status

        def read_queue():
            with service_lock(self.runtime.directory) as acquired:
                self.assertTrue(acquired)
            return original()

        with patch.object(self.store, "queue_status", side_effect=read_queue):
            self.assertFalse(service_status(self.runtime)["lock_held"])

    def test_service_shutdown_and_restart_preserve_supervisor_and_pending_work(self):
        first = self.submit("long", steps=100, interval=50)
        service = self.start(1)
        self.wait(lambda: self.runtime.status(first)["run_state"] == "running")
        owner = self.store.get(first)
        second = self.submit("second")
        self.stop(service)
        after = self.runtime.status(first)
        self.assertEqual(after["run_state"], "running")
        self.assertEqual(after["process_pid"], owner["process_pid"])
        self.assertEqual(self.store.get(second)["run_state"], "queued")
        restarted = self.start(1)
        self.store.cancel(first, idempotency_key="free-capacity")
        self.wait(lambda: self.runtime.status(second)["run_state"] == "finished")
        self.assertEqual(self.runtime.status(first)["run_state"], "cancelled")
        self.assertEqual(self.store.get(first)["owner_token"], owner["owner_token"])
        self.stop(restarted)

    def test_service_crash_restarts_without_replaying_the_active_run(self):
        task = self.submit("long", steps=100, interval=50)
        service = self.start(1)
        self.wait(lambda: self.runtime.status(task)["run_state"] == "running")
        owner = self.store.get(task)["owner_token"]
        service.kill()
        service.communicate(timeout=TIMEOUT)
        queued = self.submit("after-crash")
        restarted = self.start(1)
        self.assertEqual(self.store.get(task)["owner_token"], owner)
        self.store.cancel(task, idempotency_key="stop-original")
        self.wait(lambda: self.runtime.status(queued)["run_state"] == "finished")
        self.stop(restarted)

    def qualify_session_restart(self, *, crash):
        first = self.submit("legacy-live", steps=1000, interval=50)
        second = self.submit("legacy-pending")
        with self.store.database._transaction(write=True) as db:
            remove_session_bindings(db)
            db.execute("UPDATE runtime_format SET version = 5")
        self.runtime = Runtime(self.temp.name)
        self.store = self.runtime.store
        original = self.store.submit(fixture_config(1000, 50), idempotency_key="legacy-live")
        self.store.bind_session(second, expected_version=1, idempotency_key="bind-pending")
        third = self.submit("new-pending")
        service = self.start(1)
        self.wait(lambda: self.runtime.status(first)["run_state"] == "running")
        owner = self.store.get(first)
        bound = self.store.bind_session(first, expected_version=owner["state_version"],
                                        idempotency_key="bind-live")["snapshot"]
        if crash:
            service.kill()
            service.communicate(timeout=TIMEOUT)
        else:
            self.stop(service)
        self.runtime = Runtime(self.temp.name)
        self.store = self.runtime.store
        code, response = self.cli("status", first)
        self.assertEqual(code, 0, response)
        active = response["result"]["snapshot"]
        for field in ("run_id", "launch_id", "owner_token", "owner_generation", "process_pid", "supervisor_pid"):
            self.assertEqual(active[field], owner[field])
        self.assertEqual(active["session"], bound["session"])
        self.assertEqual(active["run_state"], "running")
        self.assertEqual(self.store.queue_status()["occupied"], 1)
        for task in (second, third):
            self.assertEqual(self.store.get(task)["run_state"], "queued")
        restarted = self.start(1)
        self.cli("cancel", first, "--idempotency-key", "release-bound-owner")
        self.wait(lambda: all(self.runtime.status(task)["run_state"] == "finished" for task in (second, third)))
        self.stop(restarted)
        self.assertEqual(self.store.get(first)["run_state"], "cancelled")
        self.assertEqual(self.store.queue_status()["occupied"], 0)
        sessions = []
        for task, after in ((first, owner["cursor"]["sequence"]), (second, 1), (third, 0)):
            checkpoint = assert_session_history(self, self.store, task, after=after)
            sessions.append(checkpoint["session_id"])
            events = self.store.events_after(task, {"stream": "task_control", "task_id": task, "sequence": 0})["events"]
            self.assertEqual(sum(e["type"] == "run.starting" for e in events), 1)
        self.assertEqual(len(set(sessions)), 3)
        self.assertEqual(sessions[0], bound["session"]["session_id"])
        self.assertEqual(self.store.submit(fixture_config(1000, 50), idempotency_key="legacy-live"), original)
        self.assertEqual(self.store.bind_session(first, expected_version=owner["state_version"],
                                                 idempotency_key="bind-live")["snapshot"], bound)

    def test_session_identity_survives_service_shutdown_with_mixed_queue(self):
        self.qualify_session_restart(crash=False)

    def test_session_identity_survives_service_crash_with_mixed_queue(self):
        self.qualify_session_restart(crash=True)

    def test_direct_run_and_attach_cannot_bypass_limit_after_service_exit(self):
        service = self.start(1)
        self.stop(service)
        first = self.submit("owner", steps=100, interval=50)
        self.supervisors.append(self.runtime.launch(first))
        self.wait(lambda: self.runtime.status(first)["run_state"] == "running")
        code, response = self.cli("run", "--fixture", "counter", "--idempotency-key", "denied",
                                  "--wait-seconds", "1")
        self.assertEqual(code, 10)
        second = response["result"]["snapshot"]["task_id"]
        self.assertEqual(response["result"]["snapshot"]["reason_code"], "execution_capacity_wait")
        self.assertEqual(self.cli("attach", second, "--wait-seconds", "1")[0], 10)
        self.assertEqual(self.store.get(second)["process_resources"], [])
        self.store.cancel(first, idempotency_key="release")
        self.wait(lambda: self.runtime.status(first)["run_state"] == "cancelled")
        self.assertEqual(self.cli("attach", second, "--wait-seconds", "5")[0], 3)

    def test_lost_supervisor_keeps_capacity_and_service_does_not_replay_it(self):
        task = self.submit("short", steps=30, interval=10)
        self.supervisors.append(self.runtime.launch(task))
        self.wait(lambda: self.runtime.status(task)["run_state"] == "running")
        self.supervisors[0].kill()
        self.supervisors[0].wait(timeout=TIMEOUT)
        queued = self.submit("blocked")
        service = self.start(1)
        self.wait(lambda: self.runtime.status(task)["run_state"] == "interrupted")
        time.sleep(0.3)  # Let the finite orphan fixture exit; no PID-based cleanup.
        status = service_status(self.runtime)
        self.assertEqual(status["queue"]["interrupted"], 1)
        self.assertEqual(status["queue"]["available"], 0)
        self.assertEqual(self.store.get(queued)["run_state"], "queued")
        self.assertEqual(self.store.get(queued)["process_resources"], [])
        self.stop(service)

    def test_service_releases_its_lock_when_dispatch_fails(self):
        task = self.submit("spawn-fault")
        before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        with patch("harness_runtime.control.subprocess.Popen", side_effect=OSError("spawn unavailable")):
            with self.assertRaises(OSError):
                run_service(self.runtime, 1)
        with service_lock(self.runtime.directory) as acquired:
            self.assertTrue(acquired)
        self.assertEqual({sig: signal.getsignal(sig) for sig in before}, before)
        self.assertEqual(self.store.get(task)["run_state"], "queued")

    def test_pending_supervisor_startup_is_not_repeated_by_service_ticks(self):
        self.store.configure_queue(1)
        task = self.submit("slow-start", steps=10, interval=10)
        self.submit("waiting")
        service = QueueService(self.runtime)
        popen = subprocess.Popen

        def slow_start(argv, **kwargs):
            # Delay only this test worker before it enters the real supervisor.
            return popen([sys.executable, "-c",
                          "import time; time.sleep(0.3); from harness_runtime.supervisor import main; main()"] + argv[3:],
                         **kwargs)

        with patch("harness_runtime.control.subprocess.Popen", side_effect=slow_start) as launch:
            service.tick()
            self.supervisors.extend(service.children.values())
            service.tick()
            service.tick()
        self.assertEqual(launch.call_count, 1)
        self.wait(lambda: self.runtime.status(task)["run_state"] == "finished")

    def test_failed_configuration_commit_starts_no_supervisor(self):
        task = self.submit("config-fault")
        with self.store.database._transaction(write=True) as db:
            db.execute("""CREATE TRIGGER reject_queue_config BEFORE UPDATE ON runtime_queue
                BEGIN SELECT RAISE(ABORT, 'test fault'); END""")
        with patch.object(self.runtime, "launch") as launch:
            with self.assertRaises(StorageError):
                run_service(self.runtime, 1)
        launch.assert_not_called()
        self.assertIsNone(self.store.queue_status()["max_active"])
        self.assertEqual(self.store.get(task)["run_state"], "queued")
        with service_lock(self.runtime.directory) as acquired:
            self.assertTrue(acquired)

    @unittest.skipUnless(sys.platform == "linux", "Linux descendant scope")
    def test_queue_preserves_linux_scope_cleanup_evidence(self):
        tasks = [self.submit(str(i), scope="linux_subreaper") for i in range(3)]
        service = self.start(1)
        self.wait(lambda: all(self.runtime.status(task)["run_state"] == "finished" for task in tasks))
        for task in tasks:
            self.assertEqual(self.store.get(task)["execution_scope"]["state"], "empty")
        self.stop(service)

    def test_invalid_limit_and_doctor_do_not_migrate_format_four(self):
        with self.store.database._transaction(write=True) as db:
            remove_session_bindings(db)
            db.execute("DROP TABLE runtime_queue")
            db.execute("DROP INDEX runtime_queue_order")
            db.execute("UPDATE runtime_format SET version = 4")
        path = self.runtime.directory / "state.sqlite3"
        with sqlite3.connect(path) as db:
            before = list(db.iterdump())
        self.assertEqual(self.cli("service", "run", "--max-active", "0")[0], 2)
        self.assertEqual(self.cli("doctor")[0], 0)
        with sqlite3.connect(path) as db:
            self.assertEqual(list(db.iterdump()), before)
        # Restore the test runtime before common teardown inspects tasks.
        self.runtime = Runtime(self.temp.name)
        self.store = self.runtime.store


if __name__ == "__main__":
    unittest.main()
