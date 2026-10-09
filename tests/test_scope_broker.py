"""Portable authority tests with real leases/store and simulated Linux handles.

Real pidfd acquisition and descendant lifetime evidence live in test_linux_scope.
"""

import contextlib
import json
import os
import signal
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness_state import Conflict, StorageError
from harness_runtime.control import Runtime, owner_lock
from harness_runtime.linux_scope import Child, LinuxScope, ScopeUncertain
from harness_runtime.processes import ProcessOwner
from harness_runtime.store import TaskStore, fixture_config


class ScopeBrokerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-scope-broker-")
        self.addCleanup(self.temp.cleanup)
        self.runtime = Runtime(self.temp.name)
        self.store = self.runtime.store
        self.store.configure_queue(1)
        snapshot = self.store.submit(fixture_config(steps=1), idempotency_key="scope",
                                     process_scope="linux_subreaper")["snapshot"]
        self.task, self.run = snapshot["task_id"], snapshot["run_id"]
        self.lock = owner_lock(self.runtime.directory, self.run)
        self.lease = self.lock.__enter__()
        self.addCleanup(self.release_lock)
        claim = self.store.claim(self.task, "scope-owner", os.getpid())
        self.owner = ProcessOwner(self.store, self.task, "scope-owner", lambda: False,
                                  lease=self.lease, generation=claim["owner_generation"])
        self.patches = contextlib.ExitStack()
        self.addCleanup(self.patches.close)
        self.inventory = self.patches.enter_context(patch("harness_runtime.linux_scope._children", return_value=set()))
        self.empty = self.patches.enter_context(patch("harness_runtime.linux_scope._no_children", return_value=True))
        self.prctl = self.patches.enter_context(patch("harness_runtime.linux_scope._prctl"))
        self.send = self.patches.enter_context(patch("harness_runtime.linux_scope.signal.pidfd_send_signal", create=True))
        self.real_waitpid = os.waitpid
        self.wait = self.patches.enter_context(patch("harness_runtime.linux_scope.os.waitpid", return_value=(0, 0)))
        self.scope = self.make_scope(self.owner)
        self.addCleanup(self.scope.close)
        self.owner.scope = self.scope
        self.scope.confirm_empty()

    def release_lock(self):
        if self.lock is not None:
            self.lock.__exit__(None, None, None)
            self.lock = None

    def make_scope(self, owner, *, probe=None):
        with patch("harness_runtime.linux_scope.require_available", side_effect=probe), \
                patch("harness_runtime.linux_scope._subreaper", return_value=0), \
                patch("harness_runtime.linux_scope.signal.signal"), \
                patch("harness_runtime.linux_scope.signal.getsignal", return_value=signal.SIG_DFL), \
                patch.object(Path, "iterdir", return_value=iter([Path("1")])):
            return LinuxScope(owner, dedicated_worker=True)

    def command(self):
        root = self.owner.admit("workspace_git", ["test-only-command"], self.runtime.directory)
        self.owner.update(root, "running", pid=12345)
        return root

    def retained_child(self):
        # An ordinary owned FD stands in for a pidfd; kernel calls are mocked.
        child = Child(23456, os.open(os.devnull, os.O_RDONLY))
        self.scope.children[child.pid] = child
        return child

    def live_child(self):
        root = self.command()
        child = self.retained_child()
        self.scope._service(root, persist=True)
        return root, child

    def advance_generation(self, *, resources=False):
        with self.store.database._transaction(write=True) as db:
            db.execute("UPDATE runtime_tasks SET owner_generation = 2 WHERE task_id = ?", (self.task,))
            if resources:
                records = json.loads(db.execute("SELECT process_resources FROM runtime_tasks WHERE task_id = ?",
                                                (self.task,)).fetchone()[0])
                for record in records:
                    record["owner_generation"] = 2
                db.execute("UPDATE runtime_tasks SET process_resources = ? WHERE task_id = ?",
                           (json.dumps(records), self.task))

    def test_descriptor_binds_reopened_records_to_retained_handle(self):
        root, child = self.live_child()
        descriptor = self.scope.describe(child.resource_id)
        snapshot = TaskStore(self.runtime.directory / "state.sqlite3").get(self.task)
        recorded = snapshot["process_resources"][1]
        for key in ("task_id", "run_id", "owner_token", "owner_generation", "resource_id", "state"):
            self.assertEqual(descriptor[key], recorded[key])
        self.assertEqual(descriptor["origin_resource_id"], root)
        self.assertTrue(descriptor["handle_retained"])
        self.assertEqual(descriptor["recovery_class"], "retained_by_owner")
        self.assertEqual(descriptor["owner_loss"], "not_recoverable")
        self.scope.close()
        self.scope.close()  # Closing twice cannot close a reused FD.
        with self.assertRaises(Conflict):
            self.scope.describe(child.resource_id)
        with self.assertRaises(Conflict):
            self.scope.step(root)

    def test_setup_rejects_missing_foreign_and_stale_claim_authority(self):
        other = self.store.submit(fixture_config(), idempotency_key="other")["snapshot"]
        with owner_lock(self.runtime.directory, other["run_id"]) as foreign:
            for lease in (None, foreign):
                self.owner.lease = lease
                with self.assertRaises(Conflict):
                    self.make_scope(self.owner)
        with tempfile.TemporaryDirectory() as directory:
            foreign_runtime = Runtime(directory)
            with owner_lock(foreign_runtime.directory, self.run) as foreign:
                self.owner.lease = foreign
                with self.assertRaises(Conflict):
                    self.make_scope(self.owner)
        self.owner.lease = self.lease
        self.advance_generation()
        self.prctl.reset_mock()
        with self.assertRaises(Conflict):
            self.make_scope(self.owner)
        self.prctl.assert_not_called()

    def test_expired_lease_rejects_discovery_signals_reaping_and_confirmation(self):
        root, child = self.live_child()
        self.release_lock()
        self.inventory.reset_mock()
        self.send.reset_mock()
        self.wait.reset_mock()
        for action in (self.scope.begin, self.scope.confirm_empty,
                       lambda: self.scope.step(root), lambda: self.scope.describe(child.resource_id),
                       lambda: self.scope._signal(child, signal.SIGTERM)):
            with self.assertRaises(Conflict):
                action()
        self.scope.emergency_cleanup(root)
        self.inventory.assert_not_called()
        self.send.assert_not_called()
        self.wait.assert_not_called()
        snapshot = self.runtime.status(self.task)
        self.assertEqual(snapshot["execution_scope"]["state"], "unknown")
        self.assertEqual(self.store.queue_status()["occupied"], 1)

    def test_setup_rechecks_generation_after_primitive_probe(self):
        self.prctl.reset_mock()
        with self.assertRaises(Conflict):
            extra = self.make_scope(self.owner, probe=self.advance_generation)
            self.addCleanup(extra.close)
        self.prctl.assert_not_called()

    def test_forked_lease_memory_cannot_control_inherited_handles(self):
        root, child = self.live_child()
        # Use actual fork and the real wait for the test parent's own child.
        pid = os.fork()
        if pid == 0:
            try:
                self.scope.step(root)
            except Conflict:
                self.send.reset_mock()
                self.wait.reset_mock()
                self.scope.emergency_cleanup(root)
                os._exit(0 if not self.send.called and not self.wait.called else 2)
            except BaseException:
                os._exit(3)
            os._exit(1)
        waited, status = self.real_waitpid(pid, 0)
        self.assertEqual(waited, pid)
        self.assertEqual(os.waitstatus_to_exitcode(status), 0)
        self.assertTrue(self.lease.active)
        self.assertTrue(self.scope.describe(child.resource_id)["handle_retained"])

    def test_stale_owner_rejects_normal_control_but_can_teardown_with_original_lease(self):
        root, child = self.live_child()
        self.store.interrupt(self.task)
        self.send.reset_mock()
        with self.assertRaises(Conflict):
            self.scope.step(root)
        with self.assertRaises(Conflict):
            self.scope._signal(child, signal.SIGTERM)
        with self.assertRaises(Conflict):
            self.scope.confirm_empty()
        self.send.assert_not_called()
        self.scope._signal(child, signal.SIGKILL, emergency=True)
        self.send.assert_called_once_with(child.fd, signal.SIGKILL)
        self.assertEqual(self.store.get(self.task)["process_resources"][1]["state"], "unknown")
        self.assertEqual(self.store.queue_status()["occupied"], 1)
        self.assertIsNone(self.runtime.launch(self.task))

    def test_generation_change_cannot_refresh_scope_or_adopt(self):
        root = self.command()
        self.retained_child()
        self.advance_generation(resources=True)
        self.send.reset_mock()
        self.wait.reset_mock()
        with self.assertRaises(Conflict):
            self.scope._service(root, persist=True)
        with self.assertRaises(Conflict):
            self.make_scope(self.owner)
        self.send.assert_not_called()
        self.wait.assert_not_called()
        self.assertEqual(len(self.store.get(self.task)["process_resources"]), 1)

    def test_adoption_generation_race_is_rejected_in_transaction(self):
        root = self.command()
        self.retained_child()
        adopt = self.store.process_adopt

        def race(*args, **kwargs):
            self.advance_generation(resources=True)
            return adopt(*args, **kwargs)

        with patch.object(self.store, "process_adopt", side_effect=race):
            with self.assertRaises(Conflict):
                self.scope._service(root, persist=True)
        self.assertEqual(len(self.store.get(self.task)["process_resources"]), 1)
        self.send.assert_not_called()
        self.wait.assert_not_called()

    def test_exit_record_generation_race_cannot_settle_replaced_owner_records(self):
        root, child = self.live_child()
        self.wait.return_value = (child.pid, 0)
        update = self.store.process_update

        def race(*args, **kwargs):
            self.advance_generation(resources=True)
            return update(*args, **kwargs)

        with patch.object(self.store, "process_update", side_effect=race):
            with self.assertRaises(Conflict):
                self.scope._service(root, persist=True)
        self.assertEqual(self.scope.children, {})
        self.assertEqual(self.store.get(self.task)["process_resources"][1]["state"], "stopping")
        self.assertEqual(self.store.queue_status()["occupied"], 1)

    def test_empty_scope_generation_race_cannot_publish_confirmation(self):
        root = self.command()
        self.owner.update(root, "exited", pid=12345, exit_code=0)
        confirm = self.store.scope_empty

        def race(*args, **kwargs):
            self.advance_generation()
            return confirm(*args, **kwargs)

        with patch.object(self.store, "scope_empty", side_effect=race):
            with self.assertRaises(Conflict):
                self.scope.confirm_empty()
        self.assertEqual(self.store.get(self.task)["execution_scope"]["state"], "active")
        self.assertEqual(self.store.queue_status()["occupied"], 1)

    def test_unavailable_setup_generation_race_cannot_fail_new_owner(self):
        other = self.store.submit(fixture_config(), idempotency_key="pending",
                                  process_scope="linux_subreaper")["snapshot"]["task_id"]
        self.store.configure_queue(2)
        self.store.claim(other, "scope-owner", os.getpid())
        with self.store.database._transaction(write=True) as db:
            db.execute("UPDATE runtime_tasks SET owner_generation = 2 WHERE task_id = ?", (other,))
        with self.assertRaises(Conflict):
            self.store.scope_unavailable(other, "scope-owner", expected_generation=1)
        self.assertEqual(self.store.get(other)["execution_scope"]["state"], "pending")
        self.assertEqual(self.store.get(other)["run_state"], "starting")

    def test_wrong_origin_cannot_discover_or_teardown_children(self):
        root, _ = self.live_child()
        self.inventory.reset_mock()
        self.send.reset_mock()
        self.wait.reset_mock()
        with self.assertRaises(Conflict):
            self.scope.step("resource-foreign")
        self.scope.emergency_cleanup("resource-foreign")
        self.inventory.assert_not_called()
        self.send.assert_not_called()
        self.wait.assert_not_called()
        with self.assertRaises(Conflict):
            self.scope.bind(root)

    def test_next_command_cannot_reuse_previous_handle_or_origin(self):
        root, child = self.live_child()
        self.wait.return_value = (child.pid, 0)
        self.assertTrue(self.scope.step(root))
        self.owner.update(root, "exited", pid=12345, exit_code=0)
        self.scope.confirm_empty()
        next_root = self.command()
        self.assertNotEqual(root, next_root)
        with self.assertRaises(Conflict):
            self.scope.step(root)
        with self.assertRaises(Conflict):
            self.scope.describe(child.resource_id)
        with self.assertRaises(Conflict):
            self.scope._signal(child, signal.SIGKILL, emergency=True)

    def test_storage_failure_preserves_emergency_handle_authority_only_while_leased(self):
        root, child = self.live_child()
        with patch.object(self.store, "get", side_effect=StorageError("injected unavailable store")):
            self.send.reset_mock()
            self.scope._service(root, persist=False, force_kill=True)
            self.send.assert_called_once_with(child.fd, signal.SIGKILL)
            self.release_lock()
            self.send.reset_mock()
            self.scope.emergency_cleanup(root)
            self.send.assert_not_called()
        self.assertEqual(self.store.get(self.task)["execution_scope"]["state"], "active")

    def test_kernel_children_block_empty_confirmation(self):
        self.empty.return_value = False
        with self.assertRaises(ScopeUncertain):
            self.scope.confirm_empty()


if __name__ == "__main__":
    unittest.main()
