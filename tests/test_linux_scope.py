import contextlib
import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from legacy_runtime import remove_session_bindings
from session_assertions import assert_session_history

import harness_runtime
import jsonschema
from harness_state import Conflict, IdempotencyConflict, InvalidSnapshot
from harness_runtime.cli import main
from harness_runtime.control import Runtime, child_environment
from harness_runtime.linux_scope import ScopeUnavailable
from harness_runtime.store import RUNTIME_FORMAT, TaskStore, fixture_config
from harness_runtime.supervisor import supervise


def validate_snapshot(snapshot):
    schema = json.loads(Path(harness_runtime.__file__).with_name("diagnostic-cli.v1.schema.json").read_text())
    jsonschema.Draft202012Validator(schema).validate({"schema_version": 1, "command": "status", "operation_id": None,
                                                    "result": {"snapshot": snapshot}, "error": None})


class ScopeStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.runtime = Runtime(self.temp.name)
        self.store = self.runtime.store
        self.owner = "owner-" + "a" * 32

    def tearDown(self):
        self.temp.cleanup()

    def submit(self, key="scope", scope="linux_subreaper"):
        return self.store.submit(fixture_config(steps=1), idempotency_key=key, process_scope=scope)["snapshot"]["task_id"]

    def test_root_exit_is_insufficient_for_scope_confirmation(self):
        task = self.submit()
        self.store.claim(task, self.owner, os.getpid())
        with self.assertRaises(Conflict):
            self.store.process_admit(task, self.owner, "fixture", "a" * 64)
        self.store.scope_empty(task, self.owner)
        root = self.store.process_admit(task, self.owner, "fixture", "a" * 64)
        self.store.process_update(task, self.owner, root, "running", pid=123)
        descendant = self.store.process_adopt(task, self.owner, root, 124)
        with self.assertRaises(Conflict):
            self.store.process_adopt(task, self.owner, root, 124)
        self.store.process_update(task, self.owner, root, "exited", pid=123, exit_code=0)
        with self.assertRaises(Conflict):
            self.store.scope_empty(task, self.owner)
        with self.assertRaises(Conflict):
            self.store.finish(task, self.owner, 0)
        self.store.process_update(task, self.owner, descendant, "exited", pid=124, exit_code=-9)
        # Even all recorded exits do not prove that no unrecorded descendants remain.
        with self.assertRaises(Conflict):
            self.store.finish(task, self.owner, 0)
        self.store.scope_empty(task, self.owner)
        snapshot = self.store.finish(task, self.owner, 0)
        self.assertEqual(snapshot["execution_scope"]["state"], "empty")
        validate_snapshot(snapshot)

    def test_unknown_scope_cannot_be_reopened_or_adopt_saved_pid(self):
        task = self.submit()
        self.store.claim(task, self.owner, os.getpid())
        self.store.scope_empty(task, self.owner)
        root = self.store.process_admit(task, self.owner, "fixture", "a" * 64)
        self.store.process_update(task, self.owner, root, "running", pid=123)
        snapshot = self.store.interrupt(task)
        self.assertEqual(snapshot["execution_scope"]["state"], "unknown")
        with self.assertRaises(Conflict):
            self.store.scope_empty(task, self.owner)
        with self.assertRaises(Conflict):
            self.store.process_adopt(task, self.owner, root, 123)
        self.assertIsNone(self.runtime.launch(task))

    def test_scope_changes_conflict_with_idempotency_key(self):
        task = self.submit()
        self.assertEqual(self.submit(), task)
        with self.assertRaises(IdempotencyConflict):
            self.submit(scope="direct_child")
        with self.assertRaises(InvalidSnapshot):
            self.submit(key="invalid", scope="anything")

    def test_format_three_migration_preserves_records_and_original_receipt(self):
        receipt = self.store.submit(fixture_config(steps=1), idempotency_key="old")
        task = receipt["snapshot"]["task_id"]
        self.store.claim(task, self.owner, os.getpid())
        root = self.store.process_admit(task, self.owner, "fixture", "a" * 64)
        self.store.process_update(task, self.owner, root, "exited", pid=123, exit_code=0)
        before = self.store.get(task)["process_resources"]
        receipt["snapshot"].pop("session")
        receipt["snapshot"].pop("execution_scope")
        with self.store.database._transaction(write=True) as db:
            remove_session_bindings(db)
            db.execute("ALTER TABLE runtime_tasks DROP COLUMN execution_scope")
            db.execute("DROP TABLE runtime_queue")
            db.execute("DROP INDEX runtime_queue_order")
            db.execute("UPDATE runtime_format SET version = 3")
            db.execute("UPDATE runtime_requests SET receipt = ? WHERE key = 'old'", (json.dumps(receipt),))
        migrated = TaskStore(self.runtime.directory / "state.sqlite3")
        self.assertEqual(migrated.submit(fixture_config(steps=1), idempotency_key="old"), receipt)
        self.assertEqual(migrated.get(task)["process_resources"], before)
        self.assertEqual(migrated.get(task)["execution_scope"],
                         {"mode": "direct_child", "state": "untracked", "reason_code": None})
        validate_snapshot(receipt["snapshot"])
        with migrated.database._transaction() as db:
            self.assertEqual(db.execute("SELECT version FROM runtime_format").fetchone()[0], RUNTIME_FORMAT)

    def test_unavailable_cli_mode_rejects_without_creating_a_task(self):
        stdout = io.StringIO()
        with patch("harness_runtime.cli.require_available", side_effect=ScopeUnavailable("Unavailable test kernel")):
            with contextlib.redirect_stdout(stdout):
                code = main(["--state-dir", self.temp.name, "run", "--fixture", "counter", "--process-scope",
                             "linux-subreaper", "--idempotency-key", "unsupported"])
        self.assertEqual(code, 8)
        self.assertEqual(json.loads(stdout.getvalue())["error"]["code"], "linux_scope_unavailable")
        self.assertEqual(self.store.list_tasks(), [])

    def test_doctor_and_rejected_mode_do_not_migrate_format_three(self):
        with self.store.database._transaction(write=True) as db:
            remove_session_bindings(db)
            db.execute("ALTER TABLE runtime_tasks DROP COLUMN execution_scope")
            db.execute("DROP TABLE runtime_queue")
            db.execute("DROP INDEX runtime_queue_order")
            db.execute("UPDATE runtime_format SET version = 3")
        path = self.runtime.directory / "state.sqlite3"
        with sqlite3.connect(path) as db:
            before = list(db.iterdump())
        for args, expected in ((["doctor"], 0),
                               (["run", "--fixture", "counter", "--process-scope", "linux-subreaper",
                                 "--idempotency-key", "rejected"], 8)):
            with self.subTest(command=args[0]), contextlib.redirect_stdout(io.StringIO()):
                with patch("harness_runtime.cli.require_available", side_effect=ScopeUnavailable("Unavailable kernel")):
                    self.assertEqual(main(["--state-dir", self.temp.name] + args), expected)
                with sqlite3.connect(path) as db:
                    self.assertEqual(list(db.iterdump()), before)

    def test_doctor_and_rejected_mode_do_not_create_database(self):
        for command in (["doctor"], ["run", "--fixture", "counter", "--process-scope", "linux-subreaper",
                                   "--idempotency-key", "rejected"]):
            with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
                with patch("harness_runtime.cli.require_available", side_effect=ScopeUnavailable("Unavailable kernel")):
                    main(["--state-dir", directory] + command)
                self.assertFalse((Path(directory) / "state.sqlite3").exists())

    def test_in_process_supervision_cannot_enable_subreaper_mode(self):
        task = self.submit()
        supervise(self.runtime, task)
        snapshot = self.store.get(task)
        self.assertEqual(snapshot["run_state"], "failed")
        self.assertEqual(snapshot["execution_scope"]["state"], "unsupported")
        self.assertEqual(snapshot["process_resources"], [])


@unittest.skipUnless(sys.platform == "linux", "Linux subreaper and pidfd integration")
class LinuxScopeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.runtime = Runtime(self.directory)
        self.store = self.runtime.store
        self.workers = []

    def tearDown(self):
        for worker in self.workers:
            if worker.poll() is None:
                worker.terminate()
            worker.wait(timeout=60)
        self.temp.cleanup()

    def launch(self, scenario="detached", fault="none"):
        task = self.store.submit(fixture_config(steps=100, interval_ms=100), idempotency_key="start-" + str(len(self.workers)),
                                 workspace_request=({"repository": str(self.directory), "base_revision": None}
                                                    if scenario.startswith("git_") else None),
                                 process_scope="linux_subreaper")["snapshot"]["task_id"]
        (self.directory / task).mkdir()
        worker = subprocess.Popen([sys.executable, str(Path(__file__).with_name("scope_worker.py")),
                                   self.temp.name, task, scenario, fault], env=child_environment(),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.workers.append(worker)
        return task, worker

    def wait_for(self, predicate):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail("Timed out waiting for Linux test worker")

    def completed(self, task, worker):
        _, error = worker.communicate(timeout=60)
        self.assertEqual(worker.returncode, 0, error)
        self.assertEqual(error, b"")
        snapshot = self.runtime.status(task)
        validate_snapshot(snapshot)
        proof = json.loads((self.directory / task / "worker-proof.json").read_text())
        self.assertEqual(proof["member_count"], len(list((self.directory / task).glob("child-*.json"))))
        return snapshot, proof

    def assert_drained(self, snapshot, proof, count=1):
        self.assertEqual(proof["children_after_supervise"], [])
        self.assertTrue(proof["kernel_has_no_children"])
        self.assertEqual(proof["live_members"], [])
        self.assertGreaterEqual(proof["member_count"], count)
        self.assertEqual(snapshot["execution_scope"]["state"], "empty")
        descendants = [r for r in snapshot["process_resources"] if r["scope"] == "adopted_child"]
        self.assertEqual(len(descendants), count)
        self.assertTrue(all(r["state"] == "exited" for r in snapshot["process_resources"]))
        self.assertEqual(len({r["pid"] for r in snapshot["process_resources"]}), count + 1)
        root = snapshot["process_resources"][0]
        self.assertTrue(all(r["origin_resource_id"] == root["resource_id"] for r in descendants))
        return descendants

    def test_detached_child_is_reaped_after_root_exit(self):
        snapshot, proof = self.completed(*self.launch())
        descendants = self.assert_drained(snapshot, proof)
        self.assertEqual(snapshot["run_state"], "finished")
        self.assertEqual(descendants[0]["exit_code"], -signal.SIGTERM)
        descriptor = proof["descriptors"][0]
        for key in ("task_id", "run_id", "resource_id", "origin_resource_id", "owner_token", "owner_generation"):
            self.assertEqual(descriptor[key], descendants[0][key])
        self.assertTrue(descriptor["handle_retained"])
        self.assertEqual(descriptor["owner_loss"], "not_recoverable")
        assert_session_history(self, self.store, snapshot["task_id"])

    def test_stale_descendant_owner_tears_down_but_keeps_uncertainty_and_capacity(self):
        self.store.configure_queue(1)
        for fault in ("generation_after_adopt", "owner_after_adopt"):
            for scenario in ("pipe", "git_pipe"):
                with self.subTest(fault=fault, scenario=scenario):
                    # Interrupted runs retain slots, so make space explicitly for
                    # each separate fixture without erasing earlier reservations.
                    self.store.configure_queue(len(self.workers) + 1)
                    snapshot, proof = self.completed(*self.launch(scenario, fault))
                    self.assertEqual(proof["failure"], "state_conflict")
                    self.assertEqual(proof["live_members"], [])
                    self.assertTrue(proof["kernel_has_no_children"])
                    before_reconcile = proof["snapshot_after_supervise"]
                    if fault == "generation_after_adopt":
                        self.assertEqual(before_reconcile["run_state"],
                                         "starting" if scenario.startswith("git_") else "running")
                        self.assertEqual(before_reconcile["execution_scope"]["state"], "active")
                        self.assertTrue(all(r["state"] == "running"
                                            for r in before_reconcile["process_resources"]))
                    else:
                        self.assertEqual(before_reconcile["run_state"], "interrupted")
                    self.assertEqual(snapshot["run_state"], "interrupted")
                    self.assertEqual(snapshot["execution_scope"]["state"], "unknown")
                    self.assertTrue(all(r["state"] == "unknown" for r in snapshot["process_resources"]))
                    self.assertTrue(proof["signals"])
                    self.assertTrue(all(sig == signal.SIGKILL for _, sig, _ in proof["signals"]))
                    self.assertEqual(self.store.queue_status()["available"], 0)
                    self.assertIsNone(self.runtime.launch(snapshot["task_id"]))

    def test_expired_descendant_lease_cannot_even_emergency_signal_or_reap(self):
        snapshot, proof = self.completed(*self.launch("pipe", "lease_after_adopt"))
        self.assertEqual(proof["failure"], "state_conflict")
        self.assertEqual(proof["signals"], [])
        self.assertEqual(len(proof["live_members"]), 1)
        self.assertFalse(proof["kernel_has_no_children"])
        self.assertEqual(snapshot["run_state"], "interrupted")
        self.assertEqual(snapshot["execution_scope"]["state"], "unknown")
        self.assertIsNone(self.runtime.launch(snapshot["task_id"]))

    def test_scope_confirmation_generation_races_do_not_publish_empty_or_finish(self):
        for fault in ("initial_scope_generation", "empty_scope_generation"):
            with self.subTest(fault=fault):
                snapshot, proof = self.completed(*self.launch("pipe", fault))
                self.assertEqual(proof["failure"], "state_conflict")
                self.assertEqual(proof["live_members"], [])
                self.assertTrue(proof["kernel_has_no_children"])
                before_reconcile = proof["snapshot_after_supervise"]
                self.assertEqual(before_reconcile["run_state"],
                                 "starting" if fault == "initial_scope_generation" else "running")
                self.assertEqual(before_reconcile["execution_scope"]["state"],
                                 "pending" if fault == "initial_scope_generation" else "active")
                self.assertEqual(snapshot["run_state"], "interrupted")
                self.assertEqual(snapshot["execution_scope"]["state"], "unknown")
                if fault == "initial_scope_generation":
                    self.assertEqual(snapshot["process_resources"], [])
                    self.assertEqual(proof["member_count"], 0)
                events = self.store.events_after(snapshot["task_id"],
                    {"stream": "task_control", "task_id": snapshot["task_id"], "sequence": 0})["events"]
                self.assertNotIn("run.finished", [e["type"] for e in events])
                self.assertEqual(sum(e["type"] == "execution_scope.empty" for e in events),
                                 0 if fault == "initial_scope_generation" else 1)

    def test_double_fork_is_adopted_without_stdout_evidence(self):
        snapshot, proof = self.completed(*self.launch("double"))
        self.assert_drained(snapshot, proof)
        self.assertEqual(snapshot["run_state"], "finished")
        self.assertEqual(snapshot["output"]["observed_bytes"], 0)

    def test_later_generation_is_reaped_with_one_drain_deadline(self):
        snapshot, proof = self.completed(*self.launch("tree"))
        descendants = self.assert_drained(snapshot, proof, count=2)
        self.assertTrue(all(r["exit_code"] == -signal.SIGKILL for r in descendants))
        for child in descendants:
            term = next(t for pid, sig, t in proof["signals"] if pid == child["pid"] and sig == signal.SIGTERM)
            kill = next(t for pid, sig, t in proof["signals"] if pid == child["pid"] and sig == signal.SIGKILL)
            self.assertGreaterEqual(kill - term, 0.5)

    def test_later_generation_gets_time_to_exit_gracefully(self):
        task, worker = self.launch("graceful_leaf")
        snapshot, proof = self.completed(task, worker)
        descendants = self.assert_drained(snapshot, proof, count=2)
        self.assertTrue((self.directory / task / "graceful-child-exited").exists())
        self.assertEqual(sorted(r["exit_code"] for r in descendants), [-signal.SIGKILL, 0])

    def test_command_deadline_stops_at_root_reap_for_fixture_and_git(self):
        for scenario in ("deadline", "git_deadline"):
            with self.subTest(scenario=scenario):
                snapshot, proof = self.completed(*self.launch(scenario, "deadline"))
                self.assertEqual(proof["live_members"], [])
                self.assertEqual(snapshot["run_state"], "finished")
                self.assertEqual(snapshot["execution_scope"]["state"], "empty")
                self.assertTrue(all(r["exit_code"] == 0 and r["reason_code"] is None
                                    for r in snapshot["process_resources"] if r["scope"] == "direct_child"))

    def test_inherited_ignored_sigchld_is_reset(self):
        snapshot, proof = self.completed(*self.launch(fault="ignore_sigchld"))
        self.assert_drained(snapshot, proof)
        self.assertEqual(snapshot["run_state"], "finished")

    def test_graceful_root_does_not_cut_short_denied_child_drain(self):
        for shutdown in (False, True):
            with self.subTest(shutdown=shutdown):
                task, worker = self.launch("graceful", "deny_graceful")
                self.wait_for(lambda: (self.directory / task / "root-ready").exists())
                if shutdown:
                    worker.terminate()
                else:
                    self.store.cancel(task, idempotency_key="denied-" + task)
                snapshot, proof = self.completed(task, worker)
                self.assertEqual(snapshot["reason_code"], "descendant_cleanup_unconfirmed")
                self.assertEqual(snapshot["process_resources"][0]["exit_code"], 0)
                self.assertEqual(snapshot["execution_scope"]["state"], "unknown")
                self.assertEqual(len(proof["live_members"]), 1)
                self.assertEqual(len(proof["emergencies"]), 1)
                self.assertGreaterEqual(proof["emergencies"][0] - proof["drain_started"], 2.5)

    def test_deep_chain_has_full_drain_then_recorded_emergency_cleanup(self):
        for mode in ("natural", "cancel", "shutdown"):
            with self.subTest(mode=mode):
                task, worker = self.launch("chain" if mode == "natural" else "chain_active")
                if mode != "natural":
                    self.wait_for(lambda: (self.directory / task / "root-ready").exists())
                    if mode == "shutdown":
                        worker.terminate()
                    else:
                        self.store.cancel(task, idempotency_key="chain-" + task)
                snapshot, proof = self.completed(task, worker)
                self.assertEqual(proof["member_count"], 30)
                self.assertEqual(proof["live_members"], [])
                self.assertEqual(proof["children_after_supervise"], [])
                self.assertTrue(proof["kernel_has_no_children"])
                self.assertEqual(snapshot["reason_code"], "descendant_cleanup_unconfirmed")
                self.assertEqual(snapshot["execution_scope"]["state"], "unknown")
                self.assertEqual(snapshot["process_resources"][0]["exit_code"], 0)
                self.assertGreaterEqual(proof["emergencies"][0] - proof["drain_started"], 2.5)
                descendants = [r for r in snapshot["process_resources"] if r["scope"] == "adopted_child"]
                self.assertEqual(len(descendants), 30)
                self.assertTrue(all(r["state"] == "exited" for r in descendants))

    def test_linux_git_cancellation_drains_graceful_root_and_child(self):
        task, worker = self.launch("git_graceful")
        self.wait_for(lambda: (self.directory / task / "root-ready").exists())
        self.store.cancel(task, idempotency_key="git-cancel")
        snapshot, proof = self.completed(task, worker)
        self.assert_drained(snapshot, proof)
        self.assertEqual(snapshot["run_state"], "cancelled")
        self.assertIsNone(snapshot["process_pid"])
        self.assertEqual(snapshot["process_resources"][0]["purpose"], "workspace_git")
        self.assertEqual(snapshot["process_resources"][0]["exit_code"], 0)

    def test_linux_git_unconfirmed_cleanup_preserves_scope_failure(self):
        for mode in ("natural", "cancel", "shutdown"):
            with self.subTest(mode=mode):
                task, worker = self.launch("git_pipe" if mode == "natural" else "git_graceful", "deny_signal")
                if mode != "natural":
                    self.wait_for(lambda: (self.directory / task / "root-ready").exists())
                    if mode == "shutdown":
                        worker.terminate()
                    else:
                        self.store.cancel(task, idempotency_key="git-denied-" + task)
                snapshot, proof = self.completed(task, worker)
                self.assertIsNone(proof["failure"])
                self.assertEqual(snapshot["run_state"], "interrupted")
                self.assertEqual(snapshot["reason_code"], "descendant_cleanup_unconfirmed")
                self.assertEqual(snapshot["execution_scope"]["state"], "unknown")
                self.assertEqual(snapshot["execution_scope"]["reason_code"], "descendant_cleanup_unconfirmed")
                self.assertIsNone(snapshot["process_pid"])
                self.assertEqual(snapshot["process_resources"][0]["exit_code"], 0)
                self.assertEqual(snapshot["process_resources"][1]["state"], "unknown")
                self.assertEqual(len(proof["live_members"]), 1)
                self.assertEqual(len(proof["emergencies"]), 1)
                self.assertIsNone(self.runtime.launch(task))

    def test_scope_empty_and_finish_commit_failures_do_not_confirm_run(self):
        for fault in ("scope_empty_commit", "finish_commit"):
            with self.subTest(fault=fault):
                snapshot, proof = self.completed(*self.launch("pipe", fault))
                self.assertEqual(proof["failure"], "storage_error")
                self.assertEqual(proof["live_members"], [])
                self.assertTrue(proof["kernel_has_no_children"])
                self.assertEqual(snapshot["run_state"], "interrupted")
                self.assertEqual(snapshot["execution_scope"]["state"],
                                 "unknown" if fault == "scope_empty_commit" else "empty")
                events = self.store.events_after(snapshot["task_id"],
                            {"stream": "task_control", "task_id": snapshot["task_id"], "sequence": 0})["events"]
                self.assertNotIn("run.finished", [e["type"] for e in events])
                self.assertEqual(sum(e["type"] == "execution_scope.empty" for e in events),
                                 1 if fault == "scope_empty_commit" else 2)

    def test_descendant_holding_output_pipe_cannot_block_drain(self):
        snapshot, proof = self.completed(*self.launch("pipe"))
        self.assert_drained(snapshot, proof)
        self.assertEqual(snapshot["run_state"], "finished")
        self.assertEqual(snapshot["output"]["observed_bytes"], len(b"detached descendant output\n"))

    def test_cancellation_stops_detached_descendants_of_live_root(self):
        task, worker = self.launch("active")
        self.wait_for(lambda: (self.directory / task / "root-ready").exists())
        self.store.cancel(task, idempotency_key="cancel")
        snapshot, proof = self.completed(task, worker)
        self.assert_drained(snapshot, proof)
        self.assertEqual(snapshot["run_state"], "cancelled")

    def test_cancellation_after_root_exit_wins_before_finish(self):
        task, worker = self.launch("pipe", "hold_after_adopt")
        self.wait_for(lambda: len(self.store.get(task)["process_resources"]) == 2)
        self.store.cancel(task, idempotency_key="cancel")
        (self.directory / task / "continue").touch()
        snapshot, proof = self.completed(task, worker)
        self.assert_drained(snapshot, proof)
        self.assertEqual(snapshot["run_state"], "cancelled")

    def test_supervisor_shutdown_drains_then_records_interruption(self):
        task, worker = self.launch("active")
        self.wait_for(lambda: (self.directory / task / "root-ready").exists())
        worker.terminate()  # Actual owned supervisor object, never a stored PID.
        snapshot, proof = self.completed(task, worker)
        self.assert_drained(snapshot, proof)
        self.assertEqual(snapshot["run_state"], "interrupted")

    def test_missing_worker_primitive_fails_before_any_spawn(self):
        snapshot, proof = self.completed(*self.launch(fault="unavailable"))
        self.assertEqual(snapshot["run_state"], "failed")
        self.assertEqual(snapshot["reason_code"], "linux_scope_unavailable")
        self.assertEqual(snapshot["execution_scope"]["state"], "unsupported")
        self.assertEqual(snapshot["process_resources"], [])
        self.assertEqual(proof["children_after_supervise"], [])

    def test_persistence_failure_cleans_retained_handles_without_false_confirmation(self):
        snapshot, proof = self.completed(*self.launch("pipe", "persist"))
        self.assertEqual(proof["children_after_supervise"], [])
        self.assertEqual(proof["failure"], "storage_error")
        self.assertEqual(snapshot["execution_scope"]["state"], "unknown")
        self.assertEqual(snapshot["run_state"], "interrupted")

    def test_exit_record_failure_keeps_durable_outcome_unknown(self):
        snapshot, proof = self.completed(*self.launch("pipe", "exit_record"))
        self.assertEqual(proof["children_after_supervise"], [])
        self.assertEqual(snapshot["execution_scope"]["state"], "unknown")
        self.assertEqual(snapshot["process_resources"][1]["state"], "unknown")

    def test_inventory_failure_uses_best_effort_cleanup_and_blocks_completion(self):
        snapshot, proof = self.completed(*self.launch("pipe", "discovery"))
        self.assertEqual(proof["children_after_supervise"], [])
        self.assertEqual(proof["live_members"], [])
        self.assertEqual(snapshot["execution_scope"]["state"], "unknown")
        self.assertEqual(snapshot["run_state"], "interrupted")
        self.assertEqual(len(snapshot["process_resources"]), 2)
        self.assertEqual(snapshot["process_resources"][1]["state"], "exited")

    def test_emergency_retries_failed_adoption_record(self):
        snapshot, proof = self.completed(*self.launch("tree", "persist_once"))
        self.assertEqual(proof["live_members"], [])
        self.assertTrue(proof["kernel_has_no_children"])
        self.assertEqual(snapshot["execution_scope"]["state"], "unknown")
        self.assertEqual(len(snapshot["process_resources"]), 3)
        self.assertTrue(all(r["state"] == "exited" for r in snapshot["process_resources"]))

    def test_signal_denial_reports_unknown_instead_of_empty(self):
        snapshot, proof = self.completed(*self.launch("pipe", "deny_signal"))
        self.assertNotEqual(proof["children_after_supervise"], [])
        self.assertEqual(len(proof["live_members"]), 1)
        self.assertEqual(snapshot["execution_scope"]["state"], "unknown")
        self.assertEqual(snapshot["run_state"], "interrupted")
        self.assertEqual(snapshot["process_resources"][1]["state"], "unknown")

    def test_empty_proc_inventory_is_not_empty_scope_evidence(self):
        snapshot, proof = self.completed(*self.launch("pipe", "empty_inventory"))
        self.assertFalse(proof["kernel_has_no_children"])
        self.assertNotEqual(proof["children_after_supervise"], [])
        self.assertEqual(snapshot["execution_scope"]["state"], "unknown")
        self.assertEqual(snapshot["run_state"], "interrupted")

    def test_two_run_scopes_do_not_signal_each_others_children(self):
        first, first_worker = self.launch("active")
        second, second_worker = self.launch("active")
        self.wait_for(lambda: all((self.directory / task / "root-ready").exists() for task in (first, second)))
        self.store.cancel(first, idempotency_key="first-stop")
        one, proof = self.completed(first, first_worker)
        self.assert_drained(one, proof)
        self.assertIsNone(second_worker.poll())
        self.assertEqual(self.runtime.status(second)["run_state"], "running")
        self.store.cancel(second, idempotency_key="second-stop")
        two, proof = self.completed(second, second_worker)
        self.assert_drained(two, proof)
        self.assertTrue({r["pid"] for r in one["process_resources"]}.isdisjoint(
            {r["pid"] for r in two["process_resources"]}))
        self.assertNotEqual(one["owner_token"], two["owner_token"])

    def test_installed_cli_scope_contract_and_repeated_git_preparation(self):
        repository = self.directory / "source"
        repository.mkdir()
        for args in (("init", "-q"), ("config", "user.name", "Scope Test"),
                     ("config", "user.email", "scope@example.invalid")):
            subprocess.run(["git", "-C", str(repository)] + list(args), env=child_environment(), check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        (repository / "file.txt").write_text("fixture\n")
        for args in (("add", "file.txt"), ("-c", "commit.gpgsign=false", "commit", "-qm", "fixture")):
            subprocess.run(["git", "-C", str(repository)] + list(args), env=child_environment(), check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        result = subprocess.run([sys.executable, "-m", "harness_runtime", "--state-dir", self.temp.name,
                                 "run", "--fixture", "counter", "--steps", "1", "--interval-ms", "1",
                                 "--process-scope", "linux-subreaper", "--repository", str(repository),
                                 "--idempotency-key", "cli", "--wait-seconds", "10"], env=child_environment(),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.returncode, 3, result.stdout)
        snapshot = json.loads(result.stdout)["result"]["snapshot"]
        validate_snapshot(snapshot)
        self.assertEqual(snapshot["execution_scope"]["state"], "empty")
        self.assertEqual(snapshot["workspace"]["state"], "ready")
        resources = snapshot["process_resources"]
        self.assertGreater(len(resources), 2)
        self.assertTrue(all(r["state"] == "exited" for r in resources))
        self.assertEqual(resources[-1]["purpose"], "fixture")

    def test_adoption_cap_does_not_claim_empty_scope(self):
        snapshot, proof = self.completed(*self.launch("tree", "adoption_limit"))
        self.assertEqual(snapshot["execution_scope"]["state"], "unknown")
        self.assertEqual(snapshot["run_state"], "interrupted")

    def test_supervisor_crash_does_not_reconstruct_pidfd_ownership(self):
        for scenario in ("pipe", "git_pipe"):
            for fault in ("crash_before_adopt", "crash"):
                with self.subTest(scenario=scenario, fault=fault):
                    self.store.configure_queue(len(self.workers) + 1)
                    task, worker = self.launch(scenario, fault)
                    _, error = worker.communicate(timeout=60)
                    self.assertEqual(worker.returncode, 74, error)
                    before = self.store.get(task)
                    self.assertEqual(before["execution_scope"]["state"], "active")
                    self.assertEqual(len(before["process_resources"]), 1 if fault == "crash_before_adopt" else 2)
                    assert_session_history(self, self.store, task)
                    snapshot = self.runtime.status(task)
                    self.assertIsNone(self.runtime.launch(task))
                    self.assertEqual(snapshot["execution_scope"]["state"], "unknown")
                    self.assertEqual(snapshot["run_state"], "interrupted")
                    self.assertTrue(all(r["state"] == "unknown" for r in snapshot["process_resources"]))
                    self.assertEqual(self.runtime.status(task), snapshot)
                    self.assertEqual(self.store.queue_status()["available"], 0)
                    assert_session_history(self, self.store, task)


if __name__ == "__main__":
    unittest.main()
