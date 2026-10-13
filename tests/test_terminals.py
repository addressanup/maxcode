import base64
import copy
import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import harness_runtime
import jsonschema
from harness_state import Conflict, IdempotencyConflict, IntegrityError, InvalidSnapshot, StorageError
from harness_runtime.control import Runtime, child_environment, owner_lock
from harness_runtime.cli import main
from harness_runtime.processes import ProcessOwner, ProcessStopped
from harness_runtime.session_projection import project_checkpoint
from harness_runtime.store import ACTIVE, RUNTIME_FORMAT, TERMINAL, TaskStore, fixture_config
from harness_runtime.terminal_broker import TerminalBroker
from harness_runtime.terminal_state import TerminalUnavailable, decode_input, terminal_config
from session_assertions import assert_session_history


def encoded(data):
    return base64.b64encode(data).decode("ascii")


def input_args(snapshot):
    return {"run_id": snapshot["run_id"], "terminal_id": snapshot["terminal"]["terminal_id"],
            "expected_generation": snapshot["owner_generation"]}


def cursor(snapshot, offset=0):
    return {"stream": "terminal_output", "task_id": snapshot["task_id"],
            "terminal_id": snapshot["terminal"]["terminal_id"], "offset": offset}


class TerminalStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-terminal-store-")
        self.addCleanup(self.temp.cleanup)
        self.runtime = Runtime(self.temp.name)
        self.store = self.runtime.store
        self.store.configure_queue(1)
        self.original = self.store.submit(terminal_config(), idempotency_key="start")
        self.task = self.original["snapshot"]["task_id"]
        self.store.claim(self.task, "owner", os.getpid())
        self.resource = self.store.process_admit(self.task, "owner", "terminal_fixture", "a" * 64,
                                                expected_generation=1)
        self.store.process_update(self.task, "owner", self.resource, "running", pid=123, expected_generation=1)
        self.store.started(self.task, "owner", 123, expected_generation=1)

    def submit_input(self, data=b"hello\n", key="input", **guards):
        arguments = input_args(self.store.get(self.task))
        arguments.update(guards)
        return self.store.terminals.submit_input(self.task, encoded(data), idempotency_key=key, **arguments)

    def begin(self):
        return self.store.terminals.begin_input(self.task, "owner", expected_generation=1)

    def finish(self, request, count):
        self.store.terminals.finish_input(self.task, "owner", request["operation_id"], count, expected_generation=1)

    def test_receipt_replays_original_admission_after_partial_result_and_cancellation(self):
        receipt = self.submit_input()
        request = self.begin()
        self.finish(request, 2)
        self.store.cancel(self.task, idempotency_key="stop")
        self.assertEqual(self.submit_input(), receipt)
        current = self.store.get(self.task)
        self.assertEqual(current["terminal"]["inputs"][0]["state"], "partial")
        self.assertEqual(current["terminal"]["inputs"][0]["accepted_bytes"], 2)
        with self.assertRaises(IdempotencyConflict):
            self.submit_input(b"different")
        with self.assertRaises(IdempotencyConflict):
            self.store.cancel(self.task, idempotency_key="input")
        assert_session_history(self, self.store, self.task)

    def test_invalid_input_and_stale_identity_create_no_request(self):
        before = self.store.get(self.task)
        for value in (None, "", "!", "Zg", "Zh==", encoded(b"x" * 4097)):
            with self.subTest(value=str(value)[:20]), self.assertRaises(InvalidSnapshot):
                decode_input(value)
        for guards in ({"run_id": "run-wrong"}, {"terminal_id": "terminal-wrong"},
                       {"expected_generation": 2}):
            with self.subTest(guards=guards), self.assertRaises(Conflict):
                self.submit_input(**guards)
        self.assertEqual(self.store.get(self.task), before)

    def test_input_expiry_and_dispatching_request_cannot_be_retried(self):
        self.submit_input()
        with patch("harness_runtime.terminal_state._now", return_value="2100-01-01T00:00:00.000000Z"):
            self.assertIsNone(self.begin())
        self.assertEqual(self.store.get(self.task)["terminal"]["inputs"][0]["reason_code"], "input_deadline_exceeded")
        self.submit_input(key="next")
        request = self.begin()
        self.assertIsNone(request["accepted_bytes"])
        with self.assertRaises(Conflict):
            self.begin()
        self.store.interrupt(self.task)
        inputs = self.store.get(self.task)["terminal"]["inputs"]
        self.assertEqual([item["state"] for item in inputs], ["rejected", "unknown"])
        self.assertEqual(self.store.queue_status()["available"], 0)
        assert_session_history(self, self.store, self.task)

    def test_input_byte_and_pending_limits_are_enforced_transactionally(self):
        for i in range(8):
            self.submit_input(b"x" * 4096, key=str(i))
        with self.assertRaises(Conflict):
            self.submit_input(b"x", key="overflow")
        for _ in range(8):
            self.finish(self.begin(), 4096)
        for i in range(8, 16):
            self.submit_input(b"x" * 4096, key=str(i))
            self.finish(self.begin(), 4096)
        with self.assertRaises(Conflict):
            self.submit_input(b"x", key="total")
        self.assertEqual(len(self.store.get(self.task)["terminal"]["inputs"]), 16)

    def test_pending_request_limit_and_identical_concurrent_admission(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            receipts = list(pool.map(lambda _: self.submit_input(), range(4)))
        self.assertTrue(all(receipt == receipts[0] for receipt in receipts))
        for i in range(15):
            self.submit_input(b"x", key=str(i))
        with self.assertRaises(Conflict):
            self.submit_input(b"x", key="overflow")
        self.assertEqual(len(self.store.get(self.task)["terminal"]["inputs"]), 16)

    def test_total_request_limit_keeps_original_receipt_retryable(self):
        original = self.submit_input(b"x")
        self.finish(self.begin(), 1)
        for i in range(63):
            self.submit_input(b"x", key=str(i))
            self.finish(self.begin(), 1)
        with self.assertRaises(Conflict):
            self.submit_input(b"x", key="overflow")
        self.assertEqual(self.submit_input(b"x"), original)
        assert_session_history(self, self.store, self.task)

    def test_cancel_and_dispatch_have_one_serialized_winner(self):
        self.submit_input()
        barrier = threading.Barrier(2)

        def begin():
            barrier.wait()
            return self.begin()

        def cancel():
            barrier.wait()
            return self.store.cancel(self.task, idempotency_key="stop")

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(begin)
            second = pool.submit(cancel)
            request = first.result()
            second.result()
        if request is None:
            self.assertEqual(self.store.get(self.task)["terminal"]["inputs"][0]["state"], "rejected")
        else:
            self.finish(request, request["byte_length"])
            self.assertEqual(self.store.get(self.task)["terminal"]["inputs"][0]["state"], "written")
        self.assertIsNone(self.begin())
        assert_session_history(self, self.store, self.task)

    def test_output_gaps_advance_observed_cursor_and_reject_other_namespaces(self):
        with self.store.database._transaction(write=True) as db:
            config = terminal_config(output_limit=5)
            db.execute("UPDATE runtime_tasks SET config = ? WHERE task_id = ?", (json.dumps(config), self.task))
        snapshot = self.store.get(self.task)
        self.store.append_output(self.task, "owner", b"abcdefgh", expected_generation=1)
        first = self.store.output_after(self.task, cursor(snapshot), limit=3)
        self.assertEqual(base64.b64decode(first["data"]), b"abc")
        self.assertEqual(first["gaps"], [])
        second = self.store.output_after(self.task, first["cursor"], limit=3)
        self.assertEqual(base64.b64decode(second["data"]), b"de")
        self.assertEqual(second["gaps"], [{"start": 5, "end": 8}])
        self.store.append_output(self.task, "owner", b"ijk", expected_generation=1)
        third = self.store.output_after(self.task, second["cursor"])
        self.assertEqual(third["data"], "")
        self.assertEqual(third["gaps"], [{"start": 8, "end": 11}])
        for bad in (dict(cursor(snapshot), terminal_id="terminal-wrong"),
                    {"stream": "fixture_output", "task_id": self.task, "offset": 0},
                    {"stream": "session_store", "session_id": snapshot["session"]["session_id"], "sequence": 0}):
            with self.assertRaises(InvalidSnapshot):
                self.store.output_after(self.task, bad)

    def test_input_mutation_faults_preserve_atomic_checkpoint_and_receipt(self):
        for table, action in (("runtime_tasks", "UPDATE"), ("runtime_events", "INSERT"),
                              ("artifacts", "INSERT"), ("snapshots", "INSERT"), ("sessions", "UPDATE"),
                              ("events", "INSERT"), ("requests", "INSERT"), ("runtime_session_events", "INSERT"),
                              ("runtime_requests", "INSERT")):
            with self.subTest(table=table):
                with self.store.database._transaction(write=True) as db:
                    db.execute("CREATE TRIGGER fail_input BEFORE " + action + " ON " + table +
                               " BEGIN SELECT RAISE(ABORT, 'input fault'); END")
                    before = list(db.iterdump())
                with self.assertRaises(StorageError):
                    self.submit_input()
                with self.store.database._transaction(write=True) as db:
                    self.assertEqual(list(db.iterdump()), before)
                    db.execute("DROP TRIGGER fail_input")
        assert_session_history(self, self.store, self.task)

    def test_projection_rejects_corrupt_terminal_identity_bytes_and_outcome(self):
        self.submit_input()
        request = self.begin()
        self.finish(request, request["byte_length"])
        current = self.store.get(self.task)
        checkpoint = self.store.database.get(current["session"]["session_id"])
        for mutate in (lambda t: t.update(process_resource_id="resource-" + "0" * 32),
                       lambda t: t["inputs"][0].update(data_base64="!"),
                       lambda t: t["inputs"][0].update(accepted_bytes=1),
                       lambda t: t["inputs"][0].update(owner_generation=2)):
            changed = copy.deepcopy(current)
            mutate(changed["terminal"])
            with self.assertRaises(IntegrityError):
                project_checkpoint(checkpoint, changed)

    def test_format_six_upgrade_preserves_counter_history(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Runtime(directory).store
            receipt = store.submit(fixture_config(), idempotency_key="old")
            task = receipt["snapshot"]["task_id"]
            with store.database._transaction(write=True) as db:
                db.execute("ALTER TABLE runtime_tasks DROP COLUMN terminal")
                db.execute("ALTER TABLE runtime_tasks DROP COLUMN resource_limits")
                db.execute("ALTER TABLE runtime_tasks DROP COLUMN sandbox")
                db.execute("ALTER TABLE runtime_tasks DROP COLUMN candidate")
                db.execute("ALTER TABLE runtime_tasks DROP COLUMN acceptance")
                db.execute("ALTER TABLE runtime_tasks DROP COLUMN purged")
                db.execute("UPDATE runtime_format SET version = 6")
                before = {table: [tuple(row) for row in db.execute("SELECT * FROM " + table)]
                          for table in ("runtime_requests", "runtime_events", "snapshots", "artifacts", "events", "requests")}
            reopened = TaskStore(store.database.path)
            self.assertEqual(reopened.get(task), receipt["snapshot"])
            self.assertEqual(reopened.submit(fixture_config(), idempotency_key="old"), receipt)
            with reopened.database._transaction() as db:
                for table, rows in before.items():
                    self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM " + table)], rows)
                self.assertEqual(db.execute("SELECT version FROM runtime_format").fetchone()[0], RUNTIME_FORMAT)
            assert_session_history(self, reopened, task)

    def test_unavailable_terminal_rejects_before_database_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch("harness_runtime.cli.require_terminal", side_effect=TerminalUnavailable("test allocation failure")):
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    code = main(["--state-dir", directory, "run", "--fixture", "terminal", "--idempotency-key", "no"])
            self.assertEqual(code, 8)
            self.assertEqual(json.loads(output.getvalue())["error"]["code"], "terminal_unavailable")
            self.assertFalse((Path(directory) / "state.sqlite3").exists())


class TerminalRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-terminal-runtime-")
        self.runtime = Runtime(self.temp.name)
        self.store = self.runtime.store
        self.children = []
        self.schema = json.loads(Path(harness_runtime.__file__).with_name("diagnostic-cli.v1.schema.json").read_text())

    def tearDown(self):
        for child in self.children:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=30)
        for snapshot in self.store.list_tasks():
            if snapshot["run_state"] in ACTIVE or snapshot["run_state"] == "queued":
                self.store.cancel(snapshot["task_id"], idempotency_key="cleanup-" + snapshot["task_id"])
                self.wait(snapshot["task_id"], lambda s: s["run_state"] in TERMINAL)
        self.temp.cleanup()

    def cli(self, *args):
        result = subprocess.run([sys.executable, "-m", "harness_runtime", "--state-dir", self.temp.name, *args],
                                env=child_environment(), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stderr, "")
        response = json.loads(result.stdout)
        jsonschema.Draft202012Validator(self.schema).validate(response)
        return result.returncode, response["result"] if response["error"] is None else response

    def wait(self, task, predicate):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            snapshot = self.runtime.status(task)
            if predicate(snapshot):
                return snapshot
            time.sleep(.02)
        self.fail("Terminal wait timed out: " + repr(snapshot))

    def run_terminal(self, *extra):
        code, result = self.cli("run", "--fixture", "terminal", "--lifetime-seconds", "20",
                                "--idempotency-key", "run", *extra)
        self.assertEqual(code, 0)
        task = result["snapshot"]["task_id"]
        return self.wait(task, lambda s: s["run_state"] == "running")

    def input(self, snapshot, data, key="input"):
        return self.cli("input", snapshot["task_id"], "--run-id", snapshot["run_id"],
                        "--terminal-id", snapshot["terminal"]["terminal_id"],
                        "--owner-generation", str(snapshot["owner_generation"]),
                        "--data-base64", encoded(data), "--idempotency-key", key)

    def test_cli_detach_binary_input_reconnect_and_overflow_keep_one_owner(self):
        snapshot = self.run_terminal("--output-limit", "17")
        task = snapshot["task_id"]
        identity = {key: snapshot[key] for key in ("run_id", "owner_token", "owner_generation", "supervisor_pid", "process_pid")}
        first = self.cli("attach", task, "--wait-seconds", "0")[1]
        code, submitted = self.input(snapshot, b"\x00\xff\rhello\n")
        self.assertEqual(code, 0)
        self.wait(task, lambda s: s["terminal"]["inputs"][0]["state"] == "written" and s["output"]["truncated"])
        after = self.cli("attach", task, "--wait-seconds", "0", "--cursor", json.dumps(first["replay"]["control"]["cursor"]),
                         "--output-cursor", json.dumps(first["replay"]["output"]["cursor"]))[1]
        self.assertEqual({key: after["snapshot"][key] for key in identity}, identity)
        self.assertEqual(after["snapshot"]["terminal"]["terminal_id"], snapshot["terminal"]["terminal_id"])
        self.assertTrue(after["replay"]["output"]["gaps"])
        self.assertEqual(self.input(snapshot, b"\x00\xff\rhello\n")[1]["receipt"], submitted["receipt"])
        self.input(snapshot, b"quit\n", key="quit")
        final = self.wait(task, lambda s: s["run_state"] == "finished")
        self.assertTrue(final["terminal"]["eof"])
        self.assertEqual(final["terminal"]["state"], "closed")
        self.assertEqual(len(final["process_resources"]), 1)
        self.assertEqual(self.input(snapshot, b"quit\n", key="quit")[0], 0)
        self.assertEqual(self.input(snapshot, b"new\n", key="closed")[0], 11)
        assert_session_history(self, self.store, task)

    def test_execution_interrupt_is_distinct_from_client_sigint(self):
        snapshot = self.run_terminal()
        task = snapshot["task_id"]
        client = subprocess.Popen([sys.executable, "-m", "harness_runtime", "--state-dir", self.temp.name,
                                   "attach", task, "--wait-seconds", "10"], env=child_environment(),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.children.append(client)
        time.sleep(.2)
        client.send_signal(signal.SIGINT)
        client.communicate(timeout=10)
        self.assertEqual(self.runtime.status(task)["run_state"], "running")
        self.assertEqual(self.store.get(task)["terminal"]["inputs"], [])
        self.input(snapshot, b"\x03")
        final = self.wait(task, lambda s: s["run_state"] in TERMINAL)
        self.assertEqual(final["exit_code"], 130)
        self.assertEqual(final["terminal"]["inputs"][0]["state"], "written")
        self.assertEqual(final["terminal"]["inputs"][0]["data_base64"], "Aw==")
        assert_session_history(self, self.store, task)

    def test_queued_terminal_cancellation_launches_nothing(self):
        code, result = self.cli("run", "--fixture", "terminal", "--enqueue", "--idempotency-key", "queued")
        self.assertEqual(code, 0)
        task = result["snapshot"]["task_id"]
        code, result = self.cli("cancel", task, "--idempotency-key", "stop")
        self.assertEqual(code, 0)
        self.assertEqual(result["snapshot"]["run_state"], "cancelled")
        self.assertEqual(result["snapshot"]["process_resources"], [])
        self.assertEqual(result["snapshot"]["terminal"]["state"], "closed")
        self.assertIsNone(self.runtime.launch(task))
        assert_session_history(self, self.store, task)

    def service_restart(self, crash):
        service = subprocess.Popen([sys.executable, "-m", "harness_runtime", "--state-dir", self.temp.name,
                                    "service", "run", "--max-active", "1"], env=child_environment(),
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.children.append(service)
        snapshot = self.run_terminal("--enqueue")
        task = snapshot["task_id"]
        pending = self.store.submit(fixture_config(steps=1), idempotency_key="pending")["snapshot"]["task_id"]
        service.kill() if crash else service.terminate()
        service.wait(timeout=10)
        self.assertEqual(self.runtime.status(task)["owner_token"], snapshot["owner_token"])
        self.assertEqual(self.store.get(pending)["run_state"], "queued")
        restarted = subprocess.Popen(service.args, env=child_environment(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.children.append(restarted)
        self.assertEqual(self.input(snapshot, b"after restart\n")[0], 0)
        self.wait(task, lambda s: s["terminal"]["inputs"][0]["state"] == "written")
        self.cli("cancel", task, "--idempotency-key", "stop")
        final = self.wait(task, lambda s: s["run_state"] == "cancelled")
        self.assertEqual(final["terminal"]["terminal_id"], snapshot["terminal"]["terminal_id"])
        self.wait(pending, lambda s: s["run_state"] == "finished")
        assert_session_history(self, self.store, task)

    def test_service_crash_preserves_terminal_and_queued_capacity(self):
        self.service_restart(True)

    def test_service_shutdown_preserves_terminal_and_queued_capacity(self):
        self.service_restart(False)

    @unittest.skipUnless(sys.platform == "linux", "Linux subreaper terminal")
    def test_terminal_fixture_finishes_with_confirmed_linux_scope(self):
        snapshot = self.run_terminal("--process-scope", "linux-subreaper")
        self.input(snapshot, b"quit\n")
        final = self.wait(snapshot["task_id"], lambda s: s["run_state"] == "finished")
        self.assertEqual(final["execution_scope"]["state"], "empty")
        assert_session_history(self, self.store, snapshot["task_id"])


class TerminalBrokerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-terminal-broker-")
        self.addCleanup(self.temp.cleanup)
        self.runtime = Runtime(self.temp.name)
        self.store = self.runtime.store
        self.store.configure_queue(1)
        snapshot = self.store.submit(terminal_config(1), idempotency_key="run")["snapshot"]
        self.task = snapshot["task_id"]
        self.lock = owner_lock(self.runtime.directory, snapshot["run_id"])
        self.lease = self.lock.__enter__()
        self.addCleanup(self.lock.__exit__, None, None, None)
        self.store.claim(self.task, "owner", os.getpid())
        self.owner = ProcessOwner(self.store, self.task, "owner", lambda: False, lease=self.lease, generation=1)
        self.broker = TerminalBroker(self.owner, self.lease)

    def inject_input_on_ready(self):
        started = self.store.started

        def ready(*args, **kwargs):
            result = started(*args, **kwargs)
            self.store.terminals.submit_input(self.task, encoded(b"hello\n"), idempotency_key="input", **input_args(result))
            return result
        return patch.object(self.store, "started", side_effect=ready)

    def test_partial_write_is_recorded_once(self):
        with self.inject_input_on_ready(), patch.object(self.broker, "_write_input", return_value=2) as write:
            result = self.broker.run_terminal(self.runtime.directory)
        self.assertEqual(write.call_count, 1)
        self.store.finish(self.task, "owner", result.returncode, expected_generation=1)
        request = self.store.get(self.task)["terminal"]["inputs"][0]
        self.assertEqual((request["state"], request["accepted_bytes"]), ("partial", 2))
        with self.assertRaises(Conflict):
            self.broker._write_input(b"x")
        assert_session_history(self, self.store, self.task)

    def test_backpressure_rejects_without_automatic_retry(self):
        with self.inject_input_on_ready(), patch.object(self.broker, "_write_input", side_effect=BlockingIOError) as write:
            result = self.broker.run_terminal(self.runtime.directory)
        self.assertEqual(write.call_count, 1)
        self.store.finish(self.task, "owner", result.returncode, expected_generation=1)
        request = self.store.get(self.task)["terminal"]["inputs"][0]
        self.assertEqual((request["state"], request["accepted_bytes"], request["reason_code"]),
                         ("rejected", 0, "terminal_backpressure"))

    def test_expired_lease_rejects_launch_and_keeps_terminal_pending(self):
        self.lease._active = False
        with patch("harness_runtime.terminal_broker.subprocess.Popen") as spawn, self.assertRaises(Conflict):
            self.broker.run_terminal(self.runtime.directory)
        spawn.assert_not_called()
        self.assertEqual(self.store.get(self.task)["terminal"]["state"], "pending")

    def test_helper_exit_without_readiness_cannot_report_success(self):
        helper = Path(self.temp.name) / "failed_helper.py"
        helper.write_text("pass\n")
        with patch.object(self.broker, "_fixture_path", helper), self.assertRaises(ProcessStopped) as stopped:
            self.broker.run_terminal(self.runtime.directory)
        self.assertEqual(stopped.exception.reason, "terminal_setup_failed")
        self.assertIsNone(self.store.get(self.task)["process_pid"])
        self.store.finish(self.task, "owner", stopped.exception.returncode,
                          failure=stopped.exception.reason, expected_generation=1)
        self.assertEqual(self.store.get(self.task)["run_state"], "failed")
        self.assertIsNone(self.broker._master)

    def test_result_commit_failure_leaves_unknown_effect_and_stops_retained_child(self):
        with self.inject_input_on_ready(), patch.object(self.store.terminals, "finish_input", side_effect=StorageError("fault")):
            with self.assertRaises(StorageError):
                self.broker.run_terminal(self.runtime.directory)
        self.assertIsNotNone(self.broker._process.poll())
        self.assertIsNone(self.broker._master)
        self.assertEqual(self.store.get(self.task)["terminal"]["inputs"][0]["state"], "dispatching")
        self.store.interrupt_owned(self.task, "owner", "supervisor_failure", expected_generation=1)
        self.assertEqual(self.store.get(self.task)["terminal"]["inputs"][0]["state"], "unknown")
        self.assertEqual(self.store.queue_status()["available"], 0)

    def test_stale_generation_after_dispatch_intent_never_writes(self):
        begin = self.store.terminals.begin_input

        def stale(*args, **kwargs):
            request = begin(*args, **kwargs)
            if request:
                with self.store.database._transaction(write=True) as db:
                    db.execute("UPDATE runtime_tasks SET owner_generation = 2 WHERE task_id = ?", (self.task,))
            return request

        with self.inject_input_on_ready(), patch.object(self.store.terminals, "begin_input", side_effect=stale):
            with patch.object(self.broker, "_write_input") as write, self.assertRaises(Conflict):
                self.broker.run_terminal(self.runtime.directory)
            write.assert_not_called()
        self.assertIsNotNone(self.broker._process.poll())


class TerminalCrashTests(unittest.TestCase):
    def crash_case(self, checkpoint, phase, scope="direct_child", *, tree=False):
        with tempfile.TemporaryDirectory(prefix="maxcode-terminal-crash-") as directory:
            runtime = Runtime(directory)
            runtime.store.configure_queue(1)
            original = runtime.store.submit(terminal_config(3), idempotency_key="start", process_scope=scope)
            initial = original["snapshot"]
            task = initial["task_id"]
            proof_file = Path(directory) / "proof.json"
            child = subprocess.Popen([sys.executable, str(Path(__file__).with_name("terminal_crash_worker.py")),
                                      directory, task, checkpoint, phase, str(proof_file), *(["tree"] if tree else [])],
                                     env=child_environment(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            receipt = None
            arguments = None
            try:
                if checkpoint.startswith("terminal.") or checkpoint in ("write", "run.finished"):
                    deadline = time.monotonic() + 30
                    while child.poll() is None and time.monotonic() < deadline:
                        snapshot = runtime.store.get(task)
                        if snapshot["run_state"] == "running":
                            arguments = input_args(snapshot)
                            receipt = runtime.store.terminals.submit_input(
                                task, encoded(b"quit\n"), idempotency_key="input", **arguments)
                            break
                        time.sleep(.01)
                _, error = child.communicate(timeout=30)
                self.assertEqual(child.returncode, 77, error.decode())
                self.assertEqual(error, b"")
                proof = json.loads(proof_file.read_text())
                before = runtime.store.get(task)
                self.assertEqual(before, proof["before" if phase == "before" else "candidate"])
                assert_session_history(self, runtime.store, task)
                after = runtime.status(task)
                self.assertEqual(after["terminal"]["terminal_id"], initial["terminal"]["terminal_id"])
                self.assertEqual(after["session"]["session_id"], initial["session"]["session_id"])
                expected = "queued" if checkpoint == "run.starting" and phase == "before" else (
                    "finished" if checkpoint == "run.finished" and phase == "after" else "interrupted")
                self.assertEqual(after["run_state"], expected)
                self.assertEqual(runtime.store.queue_status()["occupied"], int(expected == "interrupted"))
                if expected == "interrupted":
                    self.assertEqual(after["terminal"]["state"], "unknown")
                    self.assertIsNone(runtime.launch(task))
                if receipt is not None:
                    self.assertEqual(runtime.store.terminals.submit_input(
                        task, encoded(b"quit\n"), idempotency_key="input", **arguments), receipt)
                    request = after["terminal"]["inputs"][0]
                    if checkpoint == "terminal.input_dispatching" and phase == "before":
                        self.assertEqual((request["state"], request["accepted_bytes"]), ("rejected", 0))
                    elif checkpoint in ("write", "terminal.input_dispatching") or (
                            checkpoint == "terminal.input_written" and phase == "before"):
                        self.assertEqual((request["state"], request["accepted_bytes"]), ("unknown", None))
                    else:
                        self.assertEqual((request["state"], request["accepted_bytes"]), ("written", 5))
                self.assertLessEqual(len(proof["writes"]), 1)
                assert_session_history(self, runtime.store, task)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
                child.stderr.close()

    def test_native_terminal_commit_launch_and_input_crash_boundaries(self):
        for checkpoint in ("run.starting", "process.admitted", "run.started", "terminal.input_dispatching",
                           "write", "terminal.input_written", "terminal.eof", "run.finished"):
            for phase in ("before", "after"):
                with self.subTest(checkpoint=checkpoint, phase=phase):
                    self.crash_case(checkpoint, phase)
        self.crash_case("spawned", "after")

    @unittest.skipUnless(sys.platform == "linux", "Linux subreaper terminal crash matrix")
    def test_linux_terminal_input_and_scope_crash_boundaries(self):
        for checkpoint in ("run.started", "write", "terminal.eof", "run.finished"):
            for phase in ("before", "after"):
                with self.subTest(checkpoint=checkpoint, phase=phase):
                    self.crash_case(checkpoint, phase, "linux_subreaper")

    @unittest.skipUnless(sys.platform == "linux", "Linux PTY descendant ownership")
    def test_linux_pty_descendant_is_adopted_and_drained(self):
        with tempfile.TemporaryDirectory(prefix="maxcode-pty-tree-") as directory:
            runtime = Runtime(directory)
            initial = runtime.store.submit(terminal_config(3), idempotency_key="tree", process_scope="linux_subreaper")["snapshot"]
            task = initial["task_id"]
            result = subprocess.run([sys.executable, str(Path(__file__).with_name("terminal_crash_worker.py")),
                                     directory, task, "none", "after", str(Path(directory) / "unused"), "tree"],
                                    env=child_environment(), capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            final = runtime.status(task)
            self.assertEqual(final["run_state"], "finished")
            self.assertEqual(final["execution_scope"]["state"], "empty")
            self.assertEqual([r["scope"] for r in final["process_resources"]], ["direct_child", "adopted_child"])
            self.assertTrue(all(r["state"] == "exited" for r in final["process_resources"]))
            self.assertTrue(final["terminal"]["eof"])
            assert_session_history(self, runtime.store, task)

    @unittest.skipUnless(sys.platform == "linux", "Linux PTY descendant owner loss")
    def test_linux_pty_descendant_adoption_crashes_keep_uncertain_scope(self):
        for phase in ("before", "after"):
            with self.subTest(phase=phase):
                self.crash_case("process.adopted", phase, "linux_subreaper", tree=True)


if __name__ == "__main__":
    unittest.main()
