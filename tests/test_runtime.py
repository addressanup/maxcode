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

import jsonschema
import harness_runtime
from harness_state import (Conflict, IdempotencyConflict, IncompatibleStore,
                           InvalidSnapshot, NotFound, SessionStore, StorageError)
from harness_runtime.control import Runtime, child_environment, owner_lock
from harness_runtime.store import ACTIVE, TERMINAL, TaskStore, fixture_config
from harness_runtime.supervisor import supervise
from legacy_runtime import remove_session_bindings
from session_assertions import assert_session_history

ROOT = Path(__file__).resolve().parents[1]
# Positive process/startup checks allow a busy VM to schedule Python imports.
# This does not change CLI wait limits or supervisor termination deadlines.
PROCESS_TIMEOUT = 60


def control_cursor(task, sequence=0):
    return {"stream": "task_control", "task_id": task, "sequence": sequence}


def output_cursor(task, offset=0):
    return {"stream": "fixture_output", "task_id": task, "offset": offset}


@unittest.skipUnless(sys.platform in ("linux", "darwin"), "POSIX diagnostic runtime")
class RuntimeCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.runtime = Runtime(self.directory.name)
        self.store = self.runtime.store
        self.children = []

    def tearDown(self):
        # Use actual child objects, never database PIDs, to clean test supervisors.
        for process in self.children:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=PROCESS_TIMEOUT)
        # CLI-launched supervisors are not our children. Request durable cancellation.
        for snapshot in self.store.list_tasks():
            if snapshot["run_state"] in ACTIVE or snapshot["run_state"] == "queued":
                self.store.cancel(snapshot["task_id"], idempotency_key="cleanup-" + snapshot["task_id"])
                self.wait_for(snapshot["task_id"], TERMINAL)
        self.directory.cleanup()

    def submit(self, key="start", **kwargs):
        return self.store.submit(fixture_config(**kwargs), idempotency_key=key)["snapshot"]["task_id"]

    def launch(self, task):
        process = self.runtime.launch(task)
        if process is not None:
            self.children.append(process)
        return process

    def wait_for(self, task, states, timeout=PROCESS_TIMEOUT):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            snapshot = self.runtime.status(task)
            if snapshot["run_state"] in states:
                return snapshot
            time.sleep(0.025)
        self.fail("Timed out waiting for %s: %r" % (states, snapshot))

    def cli(self, *args):
        result = subprocess.run(
            [sys.executable, "-m", "harness_runtime", "--state-dir", self.directory.name] + list(args),
            cwd="/", env=child_environment(), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=PROCESS_TIMEOUT, text=True)
        self.assertEqual(result.stderr, "", result.stderr)
        response = json.loads(result.stdout)
        schema = json.loads(Path(harness_runtime.__file__).with_name("diagnostic-cli.v1.schema.json").read_text())
        jsonschema.Draft202012Validator(schema).validate(response)
        return result.returncode, response

    def test_shared_database_and_atomic_control_receipt(self):
        task = self.submit()
        snapshot = self.store.get(task)
        self.assertEqual(snapshot["run_state"], "queued")
        self.assertEqual(snapshot["acceptance_state"], "unaccepted")
        self.assertEqual(self.store.events_after(task, control_cursor(task))["events"][0]["type"], "task.submitted")
        reopened = TaskStore(self.runtime.directory / "state.sqlite3")
        self.assertEqual(reopened.get(task), snapshot)
        SessionStore(self.runtime.directory / "state.sqlite3")
        with sqlite3.connect(str(self.runtime.directory / "state.sqlite3")) as db:
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
        self.assertTrue({"sessions", "runtime_tasks", "runtime_events", "runtime_requests"} <= names)

    def test_task_pages_reach_beyond_first_thousand_with_timestamp_ties(self):
        with patch("harness_runtime.store._now", return_value="2026-10-08T00:00:00.000000Z"):
            tasks = [self.submit(key="page-%d" % i) for i in range(1003)]
        first = self.store.list_tasks_page(1000)
        self.assertEqual(len(first["tasks"]), 1000)
        self.assertTrue(first["has_more"])
        reopened = TaskStore(self.runtime.directory / "state.sqlite3")
        second = reopened.list_tasks_page(1000, first["cursor"])
        self.assertFalse(second["has_more"])
        self.assertEqual([t["task_id"] for t in first["tasks"] + second["tasks"]],
                         sorted(tasks, reverse=True))
        self.assertEqual(self.store.list_tasks(2), first["tasks"][:2])
        exhausted = reopened.list_tasks_page(1000, second["cursor"])
        self.assertEqual(exhausted, {"tasks": [], "cursor": second["cursor"], "has_more": False})

    def test_task_pages_do_not_shift_when_new_tasks_arrive_or_states_change(self):
        tasks = [self.submit(key="page-%d" % i) for i in range(5)]
        first = self.store.list_tasks_page(2)
        self.assertEqual([t["task_id"] for t in first["tasks"]], tasks[::-1][:2])
        newer = self.submit(key="newer")
        self.store.cancel(tasks[2], idempotency_key="cancel-between-pages")
        second = self.store.list_tasks_page(3, first["cursor"])
        self.assertEqual([t["task_id"] for t in second["tasks"]], tasks[::-1][2:])
        self.assertEqual(second["tasks"][0]["run_state"], "cancelled")
        self.assertFalse(second["has_more"])
        self.assertEqual(self.store.list_tasks_page(1)["tasks"][0]["task_id"], newer)

    def test_task_page_rejects_invalid_and_foreign_cursors_without_changing_tasks(self):
        task = self.submit()
        cursor = {"stream": "task_list", "task_id": task}
        original = self.store.get(task)
        for invalid in ([], 1, True, "cursor", {}, dict(cursor, extra=1),
                        dict(cursor, stream="task_control"), dict(cursor, task_id=1),
                        dict(cursor, task_id="task-' OR 1=1"),
                        dict(cursor, task_id=task + "\n")):
            with self.subTest(cursor=invalid), self.assertRaises(InvalidSnapshot):
                self.store.list_tasks_page(cursor=invalid)
        for limit in (0, 1001, True, "10", 1.5):
            with self.subTest(limit=limit), self.assertRaises(InvalidSnapshot):
                self.store.list_tasks_page(limit)
        with tempfile.TemporaryDirectory() as foreign_directory:
            foreign = Runtime(foreign_directory).store.submit(fixture_config(), idempotency_key="foreign")
            with self.assertRaises(NotFound):
                self.store.list_tasks_page(cursor=dict(cursor, task_id=foreign["snapshot"]["task_id"]))
        self.assertEqual(self.store.get(task), original)

    def test_task_pages_use_creation_order_after_wall_clock_rollback(self):
        with patch("harness_runtime.store._now", return_value="2026-10-08T12:00:00.000000Z"):
            newest = self.submit(key="newest")
        first = self.store.list_tasks_page(1)
        self.assertFalse(first["has_more"])
        with patch("harness_runtime.store._now", return_value="2026-10-08T11:00:00.000000Z"):
            older = self.submit(key="clock-rollback")
        continued = self.store.list_tasks_page(1, first["cursor"])
        self.assertEqual([t["task_id"] for t in continued["tasks"]], [older])
        self.assertEqual([t["task_id"] for t in self.store.list_tasks()], [newest, older])

    def test_task_page_schema_preserves_historical_response_and_pairs_metadata(self):
        schema = json.loads(Path(harness_runtime.__file__).with_name("diagnostic-cli.v1.schema.json").read_text())
        validator = jsonschema.Draft202012Validator(schema)
        response = {"schema_version": 1, "command": "tasks", "operation_id": None,
                    "error": None, "result": {"tasks": []}}
        validator.validate(response)
        for result in ({"tasks": [], "cursor": None}, {"tasks": [], "has_more": False}):
            with self.subTest(result=result), self.assertRaises(jsonschema.ValidationError):
                validator.validate(dict(response, result=result))

    def test_cli_task_pages_are_schema_valid_and_never_dispatch_queued_work(self):
        code, empty = self.cli("tasks")
        self.assertEqual(code, 0)
        self.assertEqual(empty["result"], {"tasks": [], "cursor": None, "has_more": False})
        tasks = [self.submit(key="page-%d" % i) for i in range(3)]
        code, first = self.cli("tasks", "--limit", "2")
        self.assertEqual(code, 0)
        self.assertTrue(first["result"]["has_more"])
        code, second = self.cli("tasks", "--limit", "2", "--cursor", json.dumps(first["result"]["cursor"]))
        self.assertEqual(code, 0)
        self.assertFalse(second["result"]["has_more"])
        self.assertEqual([t["task_id"] for t in first["result"]["tasks"] + second["result"]["tasks"]],
                         tasks[::-1])
        for cursor in ("{", "[]", json.dumps(control_cursor(tasks[0])),
                       json.dumps({"stream": "task_list", "task_id": "task-" + "0" * 32})):
            with self.subTest(cursor=cursor):
                code, response = self.cli("tasks", "--cursor", cursor)
                self.assertEqual(code, 2)
                self.assertIsNone(response["result"])
        for task in tasks:
            snapshot = self.store.get(task)
            self.assertEqual(snapshot["run_state"], "queued")
            self.assertEqual(snapshot["cursor"]["sequence"], 1)
            self.assertIsNone(snapshot["supervisor_pid"])

    def test_duplicate_submission_receipt_survives_completion(self):
        config = fixture_config(steps=1)
        original = self.store.submit(config, idempotency_key="start")
        task = original["snapshot"]["task_id"]
        self.launch(task)
        self.wait_for(task, {"finished"})
        self.assertEqual(self.store.submit(config, idempotency_key="start"), original)
        with self.assertRaises(IdempotencyConflict):
            self.store.submit(fixture_config(steps=2), idempotency_key="start")
        with self.assertRaises(IdempotencyConflict):
            self.store.cancel(task, idempotency_key="start")

    def test_submission_rolls_back_when_event_storage_fails(self):
        with self.store.database._transaction(write=True) as db:
            db.execute("""CREATE TRIGGER reject_task_event BEFORE INSERT ON runtime_events
                BEGIN SELECT RAISE(ABORT, 'test fault'); END""")
        with self.assertRaises(StorageError):
            self.submit()
        self.assertEqual(self.store.list_tasks(), [])
        with self.store.database._transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM runtime_requests").fetchone()[0], 0)

    def test_client_exit_and_reconnect_preserve_same_process(self):
        code, response = self.cli("run", "--fixture", "counter", "--steps", "60", "--interval-ms", "50",
                                  "--idempotency-key", "disconnected-client")
        self.assertEqual(code, 0)
        task = response["result"]["snapshot"]["task_id"]
        first = self.wait_for(task, {"running"})
        time.sleep(0.15)
        code, response = self.cli("status", task)
        second = response["result"]["snapshot"]
        self.assertEqual(code, 0)
        for key in ("run_id", "launch_id", "owner_token", "process_pid", "supervisor_pid"):
            self.assertEqual(first[key], second[key])
        self.assertEqual(second["run_state"], "running")
        self.assertGreater(second["output"]["observed_bytes"], 0)
        self.assertEqual(self.cli("cancel", task, "--idempotency-key", "cancel", "--wait-seconds", "5")[0], 5)

    def test_cli_reconnect_resolves_new_and_live_bound_legacy_checkpoints(self):
        config = fixture_config(steps=1000, interval_ms=50, output_limit=13)
        legacy = self.store.submit(config, idempotency_key="legacy")["snapshot"]["task_id"]
        with self.store.database._transaction(write=True) as db:
            remove_session_bindings(db)
            db.execute("UPDATE runtime_format SET version = 5")
        self.runtime = Runtime(self.directory.name)
        self.store = self.runtime.store
        modern = self.store.submit(config, idempotency_key="modern")["snapshot"]["task_id"]
        for task, key in ((legacy, "legacy"), (modern, "modern")):
            with self.subTest(key=key):
                original = self.store.submit(config, idempotency_key=key)
                args = ("run", "--fixture", "counter", "--steps", "1000", "--interval-ms", "50",
                        "--output-limit", "13", "--idempotency-key", key)
                code, response = self.cli(*args)
                self.assertEqual(code, 0, response)
                self.assertEqual(response["result"]["receipt"], original)
                owner = self.wait_for(task, {"running"})
                deadline = time.monotonic() + PROCESS_TIMEOUT
                while not self.store.get(task)["output"]["truncated"] and time.monotonic() < deadline:
                    time.sleep(0.01)
                before = self.store.get(task)
                self.assertTrue(before["output"]["truncated"])
                after = 0
                if task == legacy:
                    after = before["cursor"]["sequence"]
                    self.store.bind_session(task, expected_version=before["state_version"], idempotency_key="bind")
                bound = self.store.get(task)
                code, response = self.cli("attach", task, "--wait-seconds", "0")
                self.assertEqual(code, 0, response)
                current = response["result"]["snapshot"]
                self.assertEqual(current["session"], bound["session"])
                for field in ("task_id", "run_id", "launch_id", "owner_token", "owner_generation",
                              "supervisor_pid", "process_pid"):
                    self.assertEqual(current[field], owner[field])
                replay = response["result"]["replay"]
                self.assertEqual(base64.b64decode(replay["output"]["data"]), b"tick 0001\ntic")
                self.assertTrue(replay["output"]["truncated"])
                self.cli("cancel", task, "--idempotency-key", "cancel-" + key)
                self.wait_for(task, {"cancelled"})
                code, response = self.cli("attach", task, "--wait-seconds", "0",
                                          "--cursor", json.dumps(replay["control"]["cursor"]),
                                          "--output-cursor", json.dumps(replay["output"]["cursor"]))
                self.assertEqual(code, 0, response)
                delta = response["result"]["replay"]
                self.assertEqual(base64.b64decode(delta["output"]["data"]), b"")
                self.assertTrue(delta["output"]["truncated"])
                self.assertTrue(delta["control"]["events"])
                self.assertTrue(all(e["sequence"] > replay["control"]["cursor"]["sequence"]
                                    for e in delta["control"]["events"]))
                checkpoint = assert_session_history(self, self.store, task, after=after)
                self.assertEqual(checkpoint["session_id"], bound["session"]["session_id"])
                self.assertEqual(self.cli(*args, "--enqueue")[1]["result"]["receipt"], original)
                events, cursor = [], control_cursor(task)
                while True:
                    page = self.store.events_after(task, cursor, limit=2)
                    events.extend(page["events"])
                    cursor = page["cursor"]
                    if not page["has_more"]:
                        break
                self.assertEqual(sum(e["type"] == "run.starting" for e in events), 1)
                self.assertEqual(sum(e["type"] == "output.truncated" for e in events), 1)
                self.assertEqual([e["sequence"] for e in events], list(range(1, len(events) + 1)))
                canonical = self.store.database.events_after(checkpoint["session_id"], limit=1)[0]
                self.assertEqual(canonical["sequence"], 1)
                self.assertEqual(canonical["payload"]["state_version"],
                                 events[after]["payload"]["state_version"])
                for wrong in ({"stream": "session_store", "session_id": checkpoint["session_id"], "sequence": 1},
                              output_cursor(task)):
                    code, rejected = self.cli("attach", task, "--cursor", json.dumps(wrong))
                    self.assertEqual(code, 2, rejected)


    def test_concurrent_duplicate_starts_execute_only_once(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            receipts = list(pool.map(lambda _: self.store.submit(fixture_config(steps=8), idempotency_key="same"), range(8)))
        self.assertTrue(all(item == receipts[0] for item in receipts))
        task = receipts[0]["snapshot"]["task_id"]
        # Spawn duplicate supervisor requests even before either has claimed.
        for _ in range(6):
            process = subprocess.Popen(
                [sys.executable, "-m", "harness_runtime.supervisor", "--state-dir", self.directory.name,
                 "--task-id", task], env=child_environment(), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            self.children.append(process)
        self.wait_for(task, {"finished"})
        events = self.store.events_after(task, control_cursor(task))["events"]
        self.assertEqual([e["type"] for e in events].count("run.starting"), 1)
        output = base64.b64decode(self.store.output_after(task, output_cursor(task))["data"])
        self.assertEqual(output, b"".join(("tick %04d\n" % n).encode() for n in range(1, 9)))
        self.assertEqual(len(self.store.list_tasks()), 1)
        assert_session_history(self, self.store, task)

    def test_queued_cancel_prevents_launch_and_retries_return_receipt(self):
        task = self.submit()
        receipt = self.store.cancel(task, idempotency_key="cancel")
        self.assertEqual(receipt["snapshot"]["run_state"], "cancelled")
        self.assertEqual(self.store.cancel(task, idempotency_key="cancel"), receipt)
        self.assertIsNone(self.launch(task))
        self.assertIsNone(self.store.get(task)["process_pid"])

    def test_starting_cancel_is_preserved_when_launch_is_recorded(self):
        task = self.submit()
        snapshot = self.store.get(task)
        with owner_lock(self.runtime.directory, snapshot["run_id"]) as acquired:
            self.assertTrue(acquired)
            self.store.claim(task, "test-owner", os.getpid())
            self.store.cancel(task, idempotency_key="cancel")
            started = self.store.started(task, "test-owner", 123)
            self.assertEqual(started["run_state"], "stopping")
            self.assertEqual(self.store.finish(task, "test-owner", -15)["run_state"], "cancelled")

    def test_active_cancel_confirms_child_exit_and_preserves_output(self):
        task = self.submit(steps=100, interval_ms=50)
        process = self.launch(task)
        observed = self.wait_for(task, {"running"})
        # Running records process admission, not its first output byte. Wait for
        # the evidence this preservation test needs, including on a busy host.
        deadline = time.monotonic() + PROCESS_TIMEOUT
        while not observed["output"]["retained_bytes"] and time.monotonic() < deadline:
            self.assertEqual(observed["run_state"], "running")
            self.assertIsNone(process.poll())
            time.sleep(0.025)
            observed = self.store.get(task)
        self.assertEqual(observed["run_state"], "running")
        self.assertGreater(observed["output"]["retained_bytes"], 0)
        prefix = base64.b64decode(self.store.output_after(task, output_cursor(task))["data"])
        self.store.cancel(task, idempotency_key="cancel")
        final = self.wait_for(task, {"cancelled"})
        process.wait(timeout=PROCESS_TIMEOUT)
        self.assertIsNotNone(final["exit_code"])
        self.assertGreater(final["output"]["retained_bytes"], 0)
        self.assertTrue(base64.b64decode(self.store.output_after(task, output_cursor(task))["data"]).startswith(prefix))
        self.assertEqual(final["reason_code"], "fixture_termination_confirmed")

    def test_term_resistant_owned_child_is_killed_and_reaped(self):
        task = self.submit(steps=30, interval_ms=50)
        popen = subprocess.Popen
        script = "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); os.write(1, b'ready\\n'); time.sleep(5)"

        def substitute_fixture(argv, **kwargs):
            return popen([sys.executable, "-c", script], **kwargs)

        def cancel_when_ready():
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if self.store.get(task)["output"]["retained_bytes"]:
                    self.store.cancel(task, idempotency_key="cancel-resistant-child")
                    return
                time.sleep(0.025)
            self.fail("Test child never reported its signal handler ready")

        with ThreadPoolExecutor(max_workers=1) as pool:
            cancellation = pool.submit(cancel_when_ready)
            # Only the test substitutes this child. The CLI accepts no shell/code input.
            with patch("harness_runtime.processes.subprocess.Popen", side_effect=substitute_fixture):
                supervise(self.runtime, task)
            cancellation.result()
        final = self.store.get(task)
        self.assertEqual(final["run_state"], "cancelled")
        self.assertEqual(final["exit_code"], -signal.SIGKILL)

    def test_parallel_fixture_cancellation_and_output_remain_separate(self):
        first = self.submit(key="first", steps=30, interval_ms=50)
        second = self.submit(key="second", steps=5, interval_ms=50)
        self.launch(first)
        self.launch(second)
        self.wait_for(first, {"running"})
        self.store.cancel(first, idempotency_key="stop-first")
        self.wait_for(first, {"cancelled"})
        finished = self.wait_for(second, {"finished"})
        self.assertEqual(finished["output"]["observed_bytes"], 50)
        with self.assertRaises(InvalidSnapshot):
            self.store.output_after(second, output_cursor(first))

    def test_owner_loss_is_interrupted_and_not_relaunched(self):
        # Kill before normal exit; the child is deliberately finite and can survive
        # owner loss. We do not treat its recorded PID as authority for a kill.
        task = self.submit(steps=15, interval_ms=50)
        process = self.launch(task)
        before = self.wait_for(task, {"running"})
        process.kill()
        process.wait(timeout=PROCESS_TIMEOUT)
        after = self.runtime.status(task)
        self.assertEqual(after["run_state"], "interrupted")
        self.assertEqual(after["task_state"], "recovering")
        self.assertEqual(after["process_pid"], before["process_pid"])
        self.assertIsNone(self.launch(task))
        code, _ = self.cli("attach", task, "--wait-seconds", "1")
        self.assertEqual(code, 7)
        self.assertEqual(len([e for e in self.store.events_after(task, control_cursor(task))["events"]
                              if e["type"] == "run.starting"]), 1)
        time.sleep(0.8)  # Bound the orphan fixture's lifetime before removing its cwd.

    def test_claim_without_child_is_uncertain_after_crash(self):
        task = self.submit()
        snapshot = self.store.get(task)
        with owner_lock(self.runtime.directory, snapshot["run_id"]) as acquired:
            self.assertTrue(acquired)
            self.store.claim(task, "gone-owner", 123)
        self.assertEqual(self.runtime.status(task)["run_state"], "interrupted")
        self.assertIsNone(self.launch(task))

    def test_process_crash_after_spawn_before_pid_record_never_relaunches(self):
        task = self.submit(steps=10, interval_ms=50)
        script = """
import os, sys
from harness_runtime.control import Runtime
from harness_runtime.supervisor import supervise
runtime = Runtime(sys.argv[1])
runtime.store.started = lambda *args, **kwargs: os._exit(71)
supervise(runtime, sys.argv[2])
"""
        process = subprocess.Popen([sys.executable, "-c", script, self.directory.name, task],
                                   env=child_environment(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.children.append(process)
        self.assertEqual(process.wait(timeout=PROCESS_TIMEOUT), 71)
        before = self.store.get(task)
        self.assertEqual(before["run_state"], "starting")
        self.assertIsNone(before["process_pid"])
        after = self.runtime.status(task)
        self.assertEqual(after["run_state"], "interrupted")
        self.assertIsNone(self.launch(task))
        self.assertEqual(after["launch_id"], before["launch_id"])
        time.sleep(0.6)

    def test_lost_submission_ack_retains_one_pending_start(self):
        script = """
import os, sys
from harness_runtime.control import Runtime
from harness_runtime.store import fixture_config
Runtime(sys.argv[1]).store.submit(fixture_config(steps=1), idempotency_key='lost-ack')
os._exit(72)
"""
        process = subprocess.run([sys.executable, "-c", script, self.directory.name],
                                 env=child_environment(), timeout=PROCESS_TIMEOUT)
        self.assertEqual(process.returncode, 72)
        receipt = self.store.submit(fixture_config(steps=1), idempotency_key="lost-ack")
        task = receipt["snapshot"]["task_id"]
        self.assertEqual(receipt["snapshot"]["run_state"], "queued")
        code, response = self.cli("attach", task, "--wait-seconds", "5")
        self.assertEqual(code, 3)
        self.assertEqual(response["result"]["snapshot"]["run_state"], "finished")
        self.assertEqual(len(self.store.list_tasks()), 1)

    def test_live_owner_reconciliation_does_not_start_another_process(self):
        task = self.submit(steps=40, interval_ms=50)
        self.launch(task)
        before = self.wait_for(task, {"running"})
        reopened = Runtime(self.directory.name)
        self.assertEqual(reopened.status(task)["owner_token"], before["owner_token"])
        self.assertIsNone(reopened.launch(task))

    def test_launch_failure_records_failure_without_retry(self):
        task = self.submit()
        with patch("harness_runtime.processes.subprocess.Popen", side_effect=OSError("test launch failure")):
            supervise(self.runtime, task)
        final = self.store.get(task)
        self.assertEqual(final["run_state"], "failed")
        self.assertEqual(final["reason_code"], "fixture_launch_failed")
        self.assertIsNone(self.launch(task))

    def test_typed_replay_and_output_boundaries(self):
        task = self.submit(steps=10, interval_ms=1, output_limit=13)
        self.launch(task)
        final = self.wait_for(task, {"finished"})
        self.assertEqual(final["task_state"], "needs_verification")
        self.assertEqual(final["verification_state"], "unchecked")
        self.assertEqual(final["acceptance_state"], "unaccepted")
        self.assertEqual(final["output"], {"retained_bytes": 13, "observed_bytes": 100, "truncated": True})
        first = self.store.events_after(task, control_cursor(task), limit=2)
        later = self.store.events_after(task, first["cursor"])
        all_events = first["events"] + later["events"]
        self.assertEqual([event["sequence"] for event in all_events], list(range(1, len(all_events) + 1)))
        self.assertEqual(len({event["event_id"] for event in all_events}), len(all_events))
        self.assertEqual(sum(e["type"] == "output.truncated" for e in all_events), 1)
        self.assertEqual(self.store.events_after(task, first["cursor"]), later)
        page = self.store.output_after(task, output_cursor(task), limit=5)
        rest = self.store.output_after(task, page["cursor"])
        self.assertEqual(base64.b64decode(page["data"]) + base64.b64decode(rest["data"]), b"tick 0001\ntic")
        self.assertTrue(rest["truncated"])
        for cursor in ({}, output_cursor(task), control_cursor("another-task"), control_cursor(task, True)):
            with self.assertRaises(InvalidSnapshot):
                self.store.events_after(task, cursor)
        with self.assertRaises(Conflict):
            self.store.events_after(task, control_cursor(task, 999))
        with self.assertRaises(Conflict):
            self.store.output_after(task, output_cursor(task, 14))

    def test_purge_deletes_retained_content_and_keeps_a_tombstone(self):
        task = self.submit(steps=2, interval_ms=1)
        self.launch(task)
        final = self.wait_for(task, TERMINAL)
        session_id = final["session"]["session_id"]
        receipt = self.store.purge(task, idempotency_key="purge-1")
        tombstone = receipt["snapshot"]
        self.assertTrue(tombstone["purged"])
        self.assertEqual(tombstone["task_state"], "purged")
        self.assertEqual(tombstone["run_id"], final["run_id"])
        self.assertEqual(tombstone["launch_id"], final["launch_id"])
        self.assertIsNone(tombstone["session"])
        self.assertEqual(tombstone["output"],
                         {"retained_bytes": 0, "observed_bytes": 0, "truncated": False})
        self.assertNotIn("candidate", tombstone)
        self.assertNotIn("acceptance", tombstone)
        self.assertEqual(receipt["purged"]["events"],
                         final["cursor"]["sequence"])
        self.assertGreater(receipt["purged"]["output_bytes"], 0)
        self.assertGreater(receipt["purged"]["snapshots"], 0)
        with self.store.database._transaction() as db:
            for table, key, expected in (
                    ("runtime_events", "task_id", 1),  # the task.purged marker
                    ("runtime_session_events", "task_id", 0),
                    ("events", "session_id", 0), ("requests", "session_id", 0),
                    ("artifacts", "session_id", 0), ("snapshots", "session_id", 0),
                    ("sessions", "session_id", 0)):
                owner = task if key == "task_id" else session_id
                self.assertEqual(db.execute(
                    "SELECT COUNT(*) FROM %s WHERE %s = ?" % (table, key),
                    (owner,)).fetchone()[0], expected, table)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        # The marker event is the tombstone's whole replayable history.
        events = self.store.events_after(task, control_cursor(task))["events"]
        self.assertEqual([event["type"] for event in events], ["task.purged"])
        # An identical retry returns the stored receipt, counts included.
        self.assertEqual(self.store.purge(task, idempotency_key="purge-1"), receipt)
        # The surviving key still fences a different request.
        with self.assertRaises(IdempotencyConflict):
            self.store.purge(self.submit(key="other"), idempotency_key="purge-1")
        # A fresh key cannot purge again, and nothing runnable survives.
        with self.assertRaises(Conflict):
            self.store.purge(task, idempotency_key="purge-2")
        with self.assertRaises(Conflict):
            self.store.resume(task, idempotency_key="resume-purged")

    def test_purge_refuses_a_live_or_missing_task(self):
        task = self.submit()
        with self.assertRaises(Conflict):
            self.store.purge(task, idempotency_key="purge-live")
        with self.assertRaises(NotFound):
            self.store.purge("task-missing", idempotency_key="purge-missing")
        self.store.cancel(task, idempotency_key="cancel-1")
        receipt = self.store.purge(task, idempotency_key="purge-1")
        self.assertTrue(receipt["snapshot"]["purged"])
        self.assertEqual(receipt["snapshot"]["run_state"], "cancelled")

    def test_purge_cli_reports_counts_and_tombstone(self):
        task = self.submit(steps=1, interval_ms=1)
        self.launch(task)
        self.wait_for(task, TERMINAL)
        code, response = self.cli("purge", task, "--idempotency-key", "purge-cli")
        self.assertEqual(code, 0, response)
        self.assertEqual(response["result"]["snapshot"]["task_state"], "purged")
        self.assertEqual(response["result"]["receipt"]["snapshot"]["task_state"], "purged")
        self.assertGreaterEqual(response["result"]["receipt"]["purged"]["events"], 1)
        code, again = self.cli("purge", task, "--idempotency-key", "purge-cli")
        self.assertEqual(code, 0, again)
        self.assertEqual(again["result"]["receipt"], response["result"]["receipt"])
        code, tasks = self.cli("tasks")
        states = {item["task_id"]: item["task_state"] for item in tasks["result"]["tasks"]}
        self.assertEqual(states[task], "purged")

    def test_wait_timeout_does_not_cancel_and_attach_dispatches_pending_start(self):
        task = self.submit(steps=70, interval_ms=50)
        code, response = self.cli("attach", task, "--wait-seconds", "1")
        self.assertEqual(code, 10)
        self.assertEqual(response["result"]["snapshot"]["run_state"], "running")
        replay = response["result"]["replay"]
        code, response = self.cli("attach", task, "--wait-seconds", "0",
                                  "--cursor", json.dumps(replay["control"]["cursor"]),
                                  "--output-cursor", json.dumps(replay["output"]["cursor"]))
        self.assertEqual(code, 0)
        self.assertFalse(any(e["type"] == "task.submitted" for e in response["result"]["replay"]["control"]["events"]))

    def test_bad_arguments_and_cursor_do_not_launch_or_hang(self):
        for args in (("run",), ("attach", "missing", "--wait-seconds", "121"),
                     ("swap-model", "missing"), ("run", "--fixture", "counter", "--idempotency-key", "bad", "--steps", "0")):
            code, response = self.cli(*args)
            self.assertEqual(code, 2)
            self.assertIsNotNone(response["error"])
        task = self.submit()
        code, response = self.cli("attach", task, "--cursor", "{}", "--wait-seconds", "0")
        self.assertEqual(code, 2)
        self.assertEqual(self.store.get(task)["run_state"], "queued")

    def test_fixture_does_not_inherit_provider_credentials(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-secret", "ANTHROPIC_API_KEY": "test-secret"}):
            self.assertEqual(set(child_environment()), {"PATH", "LANG", "PYTHONUNBUFFERED", "PYTHONPATH"})

    def test_unknown_runtime_version_is_rejected(self):
        with self.store.database._transaction(write=True) as db:
            db.execute("UPDATE runtime_format SET version = 999")
        with self.assertRaises(IncompatibleStore) as raised:
            TaskStore(self.runtime.directory / "state.sqlite3")
        self.assertNotIn("pre-format", str(raised.exception))
        backup = self.runtime.directory / "state.pre-format-14.sqlite3"
        backup.write_bytes(b"")
        with self.assertRaises(IncompatibleStore) as raised:
            TaskStore(self.runtime.directory / "state.sqlite3")
        self.assertIn("state.pre-format-14.sqlite3", str(raised.exception))
        with self.assertRaises(IncompatibleStore) as raised:
            TaskStore(self.runtime.directory / "state.sqlite3", read_only=True)
        self.assertIn("state.pre-format-14.sqlite3", str(raised.exception))

    def test_format_upgrade_writes_a_kept_pre_migration_backup(self):
        self.submit(key="kept")
        with self.store.database._transaction(write=True) as db:
            remove_session_bindings(db)
            db.execute("UPDATE runtime_format SET version = 5")
        self.runtime = Runtime(self.directory.name)
        self.store = self.runtime.store
        backup = self.runtime.directory / "state.pre-format-5.sqlite3"
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        with sqlite3.connect(str(backup)) as db:
            self.assertEqual(db.execute("SELECT version FROM runtime_format").fetchone()[0], 5)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM runtime_tasks").fetchone()[0], 1)
            self.assertNotIn("purged", {row[1] for row in
                                        db.execute("PRAGMA table_info(runtime_tasks)")})
        self.submit(key="later")
        with self.store.database._transaction(write=True) as db:
            remove_session_bindings(db)
            db.execute("UPDATE runtime_format SET version = 5")
        self.runtime = Runtime(self.directory.name)
        self.store = self.runtime.store
        with sqlite3.connect(str(backup)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM runtime_tasks").fetchone()[0], 1)
        self.assertEqual(len(self.store.list_tasks()), 2)

    def test_current_format_and_read_only_opens_write_no_backup(self):
        self.submit()
        TaskStore(self.runtime.directory / "state.sqlite3")
        self.assertEqual(list(self.runtime.directory.glob("state.pre-*")), [])
        with self.store.database._transaction(write=True) as db:
            remove_session_bindings(db)
            db.execute("UPDATE runtime_format SET version = 5")
        with self.assertRaises(IncompatibleStore):
            TaskStore(self.runtime.directory / "state.sqlite3", read_only=True)
        self.assertEqual(list(self.runtime.directory.glob("state.pre-*")), [])
        self.runtime = Runtime(self.directory.name)
        self.store = self.runtime.store

    def test_private_state_directory_and_files(self):
        code, response = self.cli("doctor")
        self.assertEqual(code, 0)
        self.assertFalse(response["result"]["capabilities"]["security_isolation"])
        for path in self.runtime.directory.glob("state.sqlite3*"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with tempfile.TemporaryDirectory() as parent:
            public = Path(parent) / "public"
            public.mkdir(mode=0o755)
            public.chmod(0o755)
            with self.assertRaises(StorageError):
                Runtime(public)

    def test_doctor_reports_permissions_and_landed_capabilities(self):
        code, response = self.cli("doctor")
        self.assertEqual(code, 0)
        result = response["result"]
        permissions = result["permissions"]["state_directory"]
        self.assertEqual(permissions,
                         {"path": str(self.runtime.directory), "exists": True,
                          "owner_current": True, "private_mode": True,
                          "writable": True, "pre_migration_backups": []})
        capabilities = result["capabilities"]
        for name in ("coding_agents", "approval_enforcement", "verification",
                     "model_switching", "context_management", "pause_resume",
                     "retention_purge"):
            self.assertTrue(capabilities[name], name)
        self.assertEqual(capabilities["command_sandbox"],
                         result["sandbox"]["available"])
        self.assertEqual(capabilities["resource_limits"],
                         any(control["supported"] for control in
                             result["resource_limits"]["controls"].values()))
        self.assertFalse(capabilities["security_isolation"])
        self.assertFalse(result["remote_listener"])
        self.assertFalse(capabilities["resource_broker"])


if __name__ == "__main__":
    unittest.main()
