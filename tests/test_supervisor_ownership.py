"""Failure-path fencing with real transactions and deterministic fault injection.

Synthetic PIDs below describe store records only; no test treats them as handles.
Real broker/process/descendant lifetime tests live in the existing suites.
"""

import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from harness_state import Conflict, InvalidSnapshot, StorageError
from harness_runtime.control import Runtime, owner_lock
from harness_runtime.git_workspace import workspace_request
from harness_runtime.linux_scope import ScopeUnavailable
from harness_runtime.processes import ProcessStopped
from harness_runtime.store import fixture_config
from harness_runtime.supervisor import supervise


class SupervisorOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-supervisor-ownership-")
        self.addCleanup(self.temp.cleanup)
        self.serial = 0

    def runtime(self, *, workspace=False, scope="direct_child"):
        self.serial += 1
        runtime = Runtime(Path(self.temp.name) / str(self.serial))
        runtime.store.configure_queue(1)
        request = workspace_request(self.temp.name) if workspace else None
        receipt = runtime.store.submit(fixture_config(steps=1), idempotency_key="run",
                                       workspace_request=request, process_scope=scope)
        return runtime, receipt["snapshot"]["task_id"]

    @staticmethod
    def evidence(runtime, task):
        return (runtime.store.get(task), runtime.store.events_after(task,
                {"stream": "task_control", "task_id": task, "sequence": 0}),
                runtime.store.queue_status())

    @staticmethod
    def change_claim(runtime, task, change):
        with runtime.store.database._transaction(write=True) as db:
            if change == "generation":
                db.execute("UPDATE runtime_tasks SET owner_generation = 2 WHERE task_id = ?", (task,))
            else:
                db.execute("UPDATE runtime_tasks SET owner = 'replacement-owner' WHERE task_id = ?", (task,))

    @staticmethod
    def seed_command(runtime, task, *, settled=False):
        store = runtime.store
        snapshot = store.get(task)
        owner = snapshot["owner_token"]
        workspace = snapshot["workspace"] is not None
        if workspace:
            store.workspace_preparing(task, owner, {}, expected_generation=1)
        root = store.process_admit(task, owner, "workspace_git" if workspace else "fixture",
                                   "a" * 64, expected_generation=1)
        store.process_update(task, owner, root, "running", pid=12345, expected_generation=1)
        if not workspace:
            store.started(task, owner, 12345, expected_generation=1)
            store.append_output(task, owner, b"retained output\n", expected_generation=1)
        if settled:
            store.process_update(task, owner, root, "exited", pid=12345, exit_code=0,
                                 expected_generation=1)

    def assert_reconciled_once(self, runtime, task):
        before = runtime.store.get(task)
        # Observers may reconcile only after the supervisor released the lock.
        with patch("harness_runtime.control.subprocess.Popen") as spawn, \
                patch("os.kill") as kill, patch("os.killpg") as killpg:
            reopened = Runtime(runtime.directory)
            after = reopened.status(task)
            self.assertEqual(after["run_state"], "interrupted")
            stable = self.evidence(reopened, task)
            self.assertEqual(reopened.status(task), after)
            self.assertIsNone(reopened.launch(task))
            self.assertEqual(self.evidence(reopened, task), stable)
            spawn.assert_not_called()
            kill.assert_not_called()
            killpg.assert_not_called()
        for key in ("task_id", "run_id", "launch_id", "owner_token", "owner_generation", "output"):
            self.assertEqual(after[key], before[key])
        self.assertEqual(stable[2]["occupied"], 1)
        self.assertEqual(stable[2]["available"], 0)
        self.assertEqual(sum(e["type"] == "run.interrupted" for e in stable[1]["events"]), 1)

    def test_stale_supervisor_failure_paths_cannot_rewrite_newer_claim(self):
        for workspace in (False, True):
            for change in ("generation", "token"):
                for failure in ("unexpected", "unconfirmed", "shutdown"):
                    with self.subTest(workspace=workspace, change=change, failure=failure):
                        runtime, task = self.runtime(workspace=workspace)
                        expected = []
                        error = (RuntimeError("injected supervisor failure") if failure == "unexpected" else
                                 ProcessStopped("supervisor_shutdown" if failure == "shutdown" else
                                                "process_termination_unconfirmed", confirmed=failure == "shutdown"))

                        def fail(*args):
                            self.seed_command(runtime, task, settled=failure == "shutdown")
                            self.change_claim(runtime, task, change)
                            expected.append(self.evidence(runtime, task))
                            raise error

                        raised = None
                        with patch("harness_runtime.supervisor.CounterBroker.run_counter", side_effect=fail), \
                                patch("harness_runtime.supervisor.Workspaces") as workspaces:
                            workspaces.return_value.prepare.side_effect = fail
                            try:
                                supervise(runtime, task)
                            except Exception as exc:
                                raised = exc
                        self.assertEqual(len(expected), 1)
                        # Read without status(): reconciliation would hide a stale write.
                        self.assertEqual(self.evidence(runtime, task), expected[0])
                        if failure == "unexpected":
                            self.assertIs(raised, error)
                        else:
                            self.assertIsInstance(raised, Conflict)
                        self.assert_reconciled_once(runtime, task)

    def test_current_supervisor_failure_paths_still_record_uncertainty(self):
        for workspace in (False, True):
            for failure, reason in (("unexpected", "supervisor_failure"),
                                    ("unconfirmed", "process_termination_unconfirmed"),
                                    ("shutdown", "supervisor_shutdown_child_stopped")):
                with self.subTest(workspace=workspace, failure=failure):
                    runtime, task = self.runtime(workspace=workspace)
                    error = (RuntimeError("injected supervisor failure") if failure == "unexpected" else
                             ProcessStopped("supervisor_shutdown" if failure == "shutdown" else reason,
                                            confirmed=failure == "shutdown"))

                    def fail(*args):
                        self.seed_command(runtime, task, settled=failure == "shutdown")
                        raise error

                    with patch("harness_runtime.supervisor.CounterBroker.run_counter", side_effect=fail), \
                            patch("harness_runtime.supervisor.Workspaces") as workspaces:
                        workspaces.return_value.prepare.side_effect = fail
                        if failure == "unexpected":
                            with self.assertRaises(RuntimeError) as caught:
                                supervise(runtime, task)
                            self.assertIs(caught.exception, error)
                        else:
                            supervise(runtime, task)
                    snapshot = runtime.store.get(task)
                    self.assertEqual(snapshot["run_state"], "interrupted")
                    self.assertEqual(snapshot["reason_code"], reason)
                    self.assertEqual(snapshot["process_resources"][0]["state"],
                                     "exited" if failure == "shutdown" else "unknown")
                    if workspace:
                        self.assertEqual(snapshot["workspace"]["state"], "interrupted")
                    self.assert_reconciled_once(runtime, task)

    def test_unavailable_scope_refuses_before_workspace_preparation(self):
        runtime, task = self.runtime(workspace=True, scope="linux_subreaper")
        with patch("harness_runtime.supervisor.LinuxScope", side_effect=ScopeUnavailable("Unavailable kernel")), \
                patch("harness_runtime.supervisor.Workspaces") as workspaces, \
                patch("harness_runtime.supervisor.CounterBroker") as fixture:
            supervise(runtime, task, dedicated_worker=True)
        workspaces.assert_not_called()
        fixture.assert_not_called()
        snapshot = runtime.store.get(task)
        self.assertEqual(snapshot["run_state"], "failed")
        self.assertEqual(snapshot["reason_code"], "linux_scope_unavailable")
        self.assertEqual(snapshot["execution_scope"]["state"], "unsupported")
        self.assertEqual(snapshot["process_resources"], [])
        self.assertEqual(snapshot["workspace"]["state"], "requested")
        self.assertEqual(runtime.store.queue_status()["occupied"], 0)

    def owned_scope(self):
        runtime, task = self.runtime(workspace=True, scope="linux_subreaper")
        store = runtime.store
        lock = owner_lock(runtime.directory, store.get(task)["run_id"])
        self.assertTrue(lock.__enter__())
        self.addCleanup(lock.__exit__, None, None, None)
        owner = "original-owner"
        store.claim(task, owner, os.getpid())
        store.workspace_preparing(task, owner, {}, expected_generation=1)
        store.scope_empty(task, owner, expected_generation=1)
        settled = store.process_admit(task, owner, "workspace_git", "b" * 64, expected_generation=1)
        store.process_update(task, owner, settled, "exited", pid=12340, exit_code=0, expected_generation=1)
        store.scope_empty(task, owner, expected_generation=1)
        root = store.process_admit(task, owner, "workspace_git", "a" * 64, expected_generation=1)
        store.process_update(task, owner, root, "running", pid=12345, expected_generation=1)
        store.process_adopt(task, owner, root, 12346, expected_generation=1)
        return runtime, task, owner

    def test_claim_change_at_transaction_entry_preserves_all_records(self):
        for change in ("generation", "token"):
            with self.subTest(change=change):
                runtime, task, owner = self.owned_scope()
                transaction = runtime.store.database._transaction
                injected = []
                expected = []

                @contextmanager
                def race(write=False):
                    if write and not injected:
                        injected.append(True)
                        self.change_claim(runtime, task, change)
                        expected.append(self.evidence(runtime, task))
                    with transaction(write=write) as db:
                        yield db

                with patch.object(runtime.store.database, "_transaction", race):
                    with self.assertRaises(Conflict):
                        runtime.store.interrupt_owned(task, owner, "stale-failure", expected_generation=1)
                self.assertEqual(len(expected), 1)
                self.assertEqual(self.evidence(Runtime(runtime.directory), task), expected[0])

    def test_interruption_events_and_records_roll_back_together(self):
        runtime, task, owner = self.owned_scope()
        store = runtime.store
        before = self.evidence(runtime, task)
        request = dict(idempotency_key="run", workspace_request=workspace_request(self.temp.name),
                       process_scope="linux_subreaper")
        receipt = store.submit(fixture_config(steps=1), **request)
        event = store._event
        for kind in ("process.unknown", "execution_scope.unknown", "workspace.interrupted", "run.interrupted"):
            with self.subTest(event=kind):
                def fail_event(db, task_id, event_kind, resource_id=None):
                    if event_kind == kind:
                        raise StorageError("injected interruption event failure")
                    return event(db, task_id, event_kind, resource_id)

                with patch.object(store, "_event", side_effect=fail_event):
                    with self.assertRaises(StorageError):
                        store.interrupt_owned(task, owner, "supervisor_failure", expected_generation=1)
                self.assertEqual(self.evidence(Runtime(runtime.directory), task), before)
        after = store.interrupt_owned(task, owner, "supervisor_failure", expected_generation=1)
        self.assertEqual(after["run_state"], "interrupted")
        self.assertEqual(after["process_resources"][0], before[0]["process_resources"][0])
        self.assertEqual([r["state"] for r in after["process_resources"]], ["exited", "unknown", "unknown"])
        self.assertEqual(after["execution_scope"]["state"], "unknown")
        self.assertEqual(after["workspace"]["state"], "interrupted")
        self.assertEqual(store.queue_status()["occupied"], 1)
        self.assertEqual(store.submit(fixture_config(steps=1), **request), receipt)

    def test_owned_interruption_requires_explicit_valid_generation(self):
        runtime, task, owner = self.owned_scope()
        before = self.evidence(runtime, task)
        for generation in (None, True, 0, -1, "1", 2**53):
            with self.subTest(generation=generation), self.assertRaises(InvalidSnapshot):
                runtime.store.interrupt_owned(task, owner, "invalid-failure", expected_generation=generation)
        self.assertEqual(self.evidence(runtime, task), before)

    def test_owned_interruption_cannot_rewrite_terminal_or_unclaimed_runs(self):
        for state in ("queued", "finished", "failed", "cancelled", "interrupted"):
            with self.subTest(state=state):
                runtime, task = self.runtime()
                store = runtime.store
                with owner_lock(runtime.directory, store.get(task)["run_id"]):
                    owner = "original-owner"
                    if state != "queued":
                        store.claim(task, owner, os.getpid())
                        if state == "interrupted":
                            store.interrupt_owned(task, owner, "original-failure", expected_generation=1)
                        else:
                            if state == "cancelled":
                                store.cancel(task, idempotency_key="cancel")
                            store.finish(task, owner, 0, failure="failure" if state == "failed" else None,
                                         expected_generation=1)
                    before = self.evidence(runtime, task)
                    self.assertEqual(before[0]["run_state"], state)
                    with self.assertRaises(Conflict):
                        store.interrupt_owned(task, owner, "late-failure", expected_generation=1)
                    self.assertEqual(self.evidence(runtime, task), before)

    def test_failed_interruption_write_preserves_original_unexpected_error(self):
        runtime, task = self.runtime()
        original = RuntimeError("original supervisor failure")
        expected = []

        def fail(*args):
            self.seed_command(runtime, task)
            expected.append(self.evidence(runtime, task))
            raise original

        with patch("harness_runtime.supervisor.CounterBroker.run_counter", side_effect=fail), \
                patch.object(runtime.store, "interrupt_owned", side_effect=StorageError("cannot persist")):
            with self.assertRaises(RuntimeError) as caught:
                supervise(runtime, task)
            self.assertIs(caught.exception, original)
        self.assertEqual(self.evidence(runtime, task), expected[0])
        self.assert_reconciled_once(runtime, task)


if __name__ == "__main__":
    unittest.main()
