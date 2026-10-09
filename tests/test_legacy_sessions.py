"""Explicit legacy binding, history boundaries, and atomic writer admission."""

import copy
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from harness_state import (Conflict, IdempotencyConflict, IntegrityError, InvalidSnapshot,
                           NotFound, SessionStore, StorageError)
from harness_runtime.control import Runtime, child_environment, owner_lock
from harness_runtime.store import TaskStore, fixture_config
from harness_runtime.supervisor import supervise
from legacy_runtime import remove_session_bindings
from session_assertions import assert_session_history
from test_state import fixture


class LegacySessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-legacy-sessions-")
        self.addCleanup(self.temp.cleanup)
        self.serial = 0

    def legacy(self, *, state="queued", version=5, scope="direct_child", workspace=False):
        self.serial += 1
        runtime = Runtime(Path(self.temp.name) / str(self.serial))
        store = runtime.store
        request = {"repository": self.temp.name, "base_revision": None} if workspace else None
        receipt = store.submit(fixture_config(steps=1), idempotency_key="original",
                               process_scope=scope, workspace_request=request)
        task = receipt["snapshot"]["task_id"]
        if state == "cancelled":
            store.cancel(task, idempotency_key="old-cancel")
        elif state != "queued":
            with owner_lock(runtime.directory, receipt["snapshot"]["run_id"]):
                store.claim(task, "legacy-owner", os.getpid())
                if state != "starting":
                    if scope == "linux_subreaper":
                        store.scope_empty(task, "legacy-owner", expected_generation=1)
                    if version >= 3:
                        resource = store.process_admit(task, "legacy-owner", "fixture", "a" * 64,
                                                       expected_generation=1)
                        store.process_update(task, "legacy-owner", resource, "running", pid=101,
                                             expected_generation=1)
                    if scope == "linux_subreaper":
                        store.process_adopt(task, "legacy-owner", resource, 102, expected_generation=1)
                    store.started(task, "legacy-owner", 101, expected_generation=1)
                    store.append_output(task, "legacy-owner", b"retained legacy output\n", expected_generation=1)
                    if state == "stopping":
                        store.cancel(task, idempotency_key="old-cancel")
                    elif state == "interrupted":
                        store.interrupt_owned(task, "legacy-owner", "test-owner-loss", expected_generation=1)
                    elif state in ("finished", "failed"):
                        code = 0 if state == "finished" else 2
                        store.process_update(task, "legacy-owner", resource, "exited", pid=101,
                                             exit_code=code, expected_generation=1)
                        store.finish(task, "legacy-owner", code, expected_generation=1)
        with store.database._transaction(write=True) as db:
            remove_session_bindings(db)
            columns = []
            if version < 2:
                columns += ["workspace"]
            if version < 3:
                columns += ["owner_generation", "process_tracking", "process_resources"]
            if version < 4:
                columns += ["execution_scope"]
            for column in columns:
                db.execute("ALTER TABLE runtime_tasks DROP COLUMN " + column)
            if version < 5:
                db.execute("DROP TABLE runtime_queue")
                db.execute("DROP INDEX runtime_queue_order")
            for row in db.execute("SELECT key, receipt FROM runtime_requests").fetchall():
                old = json.loads(row["receipt"])
                for column in columns:
                    old["snapshot"].pop(column, None)
                db.execute("UPDATE runtime_requests SET receipt = ? WHERE key = ?",
                           (json.dumps(old), row["key"]))
            db.execute("UPDATE runtime_format SET version = ?", (version,))
        runtime = Runtime(runtime.directory)
        self.assertIsNone(runtime.store.get(task)["session"])
        return runtime, task

    @staticmethod
    def dump(store):
        with store.database._transaction() as db:
            return list(db.iterdump())

    @staticmethod
    def history(store, task):
        with store.database._transaction() as db:
            return {
                "events": [tuple(r) for r in db.execute(
                    "SELECT sequence, body FROM runtime_events WHERE task_id = ? ORDER BY sequence", (task,))],
                "receipts": {r["key"]: (r["digest"], r["receipt"]) for r in db.execute("SELECT * FROM runtime_requests")},
            }

    def assert_old_history(self, store, task, original):
        current = self.history(store, task)
        self.assertEqual(current["events"][:len(original["events"])], original["events"])
        for key, row in original["receipts"].items():
            self.assertEqual(current["receipts"][key], row)

    @staticmethod
    def bind(store, task, *, version=None, key="bind"):
        return store.bind_session(task, expected_version=(store.get(task)["state_version"]
                                                          if version is None else version),
                                  idempotency_key=key)

    def test_all_run_states_preserve_evidence_and_capacity_and_start_only_new_history(self):
        for state in ("queued", "starting", "running", "stopping", "finished", "failed", "cancelled", "interrupted"):
            with self.subTest(state=state):
                runtime, task = self.legacy(state=state, workspace=True)
                store = runtime.store
                store.configure_queue(1)
                before = store.get(task)
                history = self.history(store, task)
                capacity = store.queue_status()
                output_cursor = {"stream": "fixture_output", "task_id": task, "offset": 0}
                output = store.output_after(task, output_cursor)
                with patch("os.kill", side_effect=AssertionError("binding must not signal")), \
                        patch("subprocess.Popen", side_effect=AssertionError("binding must not launch")), \
                        patch.object(runtime, "status", side_effect=AssertionError("binding must not reconcile")):
                    receipt = self.bind(store, task)
                bound = receipt["snapshot"]
                mutable = {"session", "state_version", "updated_at", "cursor"}
                self.assertEqual({k: v for k, v in before.items() if k not in mutable},
                                 {k: v for k, v in bound.items() if k not in mutable})
                self.assertEqual(bound["state_version"], before["state_version"] + 1)
                self.assertEqual(bound["cursor"]["sequence"], before["cursor"]["sequence"] + 1)
                self.assertEqual(store.queue_status(), capacity)
                self.assertEqual(store.output_after(task, output_cursor), output)
                self.assert_old_history(store, task, history)
                session = bound["session"]["session_id"]
                checkpoint = assert_session_history(self, store, task, after=before["cursor"]["sequence"])
                self.assertEqual(checkpoint, SessionStore(store.database.path).get(session))
                events = store.database.events_after(session)
                self.assertEqual([(e["sequence"], e["payload"]["state_version"], e["type"]) for e in events],
                                 [(1, bound["state_version"], "session.created")])
                event = store.events_after(task, before["cursor"])["events"][0]
                self.assertEqual(event["type"], "task.session_bound")
                for version in range(1, bound["state_version"]):
                    with self.assertRaises(NotFound):
                        store.session_projection(task, version=version)
                self.assertEqual(self.bind(TaskStore(store.database.path), task,
                                           version=before["state_version"]), receipt)

    def test_formats_one_through_five_bind_without_inventing_tracking(self):
        for version in range(1, 6):
            with self.subTest(version=version):
                runtime, task = self.legacy(state="running", version=version)
                store = runtime.store
                history = self.history(store, task)
                before = store.get(task)
                self.bind(store, task)
                view = store.session_projection(task)
                self.assertEqual(view["process_tracking"], "legacy_untracked" if version < 3 else "direct_children")
                self.assertEqual(len(view["resources"]), 0 if version < 3 else 1)
                self.assertEqual(view["execution_scope"]["state"], "untracked")
                self.assertEqual(store.get(task)["process_pid"], 101)
                with owner_lock(runtime.directory, before["run_id"]):
                    store.interrupt(task)
                self.assertEqual(store.get(task)["run_state"], "interrupted")
                assert_session_history(self, store, task, after=before["cursor"]["sequence"])
                self.assert_old_history(store, task, history)

    def test_live_counter_can_bind_and_keep_its_original_owner_until_exit(self):
        runtime, task = self.legacy(version=1)
        store = runtime.store
        started = store.started
        captured = {}

        def bind_while_running(*args, **kwargs):
            started(*args, **kwargs)
            before = store.get(task)
            captured["before"] = before
            captured["receipt"] = self.bind(store, task)
            self.assertEqual(store.session_projection(task)["resources"][0]["state"], "live")
            after = self.dump(store)
            for owner, generation in (("stale-owner", 1), (before["owner_token"], 2)):
                with self.assertRaises(Conflict):
                    store.interrupt_owned(task, owner, "stale", expected_generation=generation)
            self.assertEqual(self.dump(store), after)

        with patch.object(store, "started", side_effect=bind_while_running):
            supervise(runtime, task)
        final = store.get(task)
        before = captured["before"]
        self.assertEqual(final["run_state"], "finished")
        self.assertEqual(final["owner_token"], before["owner_token"])
        self.assertEqual(final["owner_generation"], before["owner_generation"])
        self.assertEqual(final["process_resources"][0]["resource_id"], before["process_resources"][0]["resource_id"])
        self.assertEqual(store.session_projection(task)["operations"][0]["state"], "succeeded")
        assert_session_history(self, store, task, after=before["cursor"]["sequence"])
        self.assertEqual(self.bind(store, task, version=before["state_version"]), captured["receipt"])

    def test_linux_descendant_observations_survive_binding_and_owner_loss(self):
        runtime, task = self.legacy(state="running", scope="linux_subreaper")
        store = runtime.store
        store.configure_queue(1)
        before = store.get(task)
        self.bind(store, task)
        view = store.session_projection(task)
        self.assertEqual(view["process_tracking"], "linux_subreaper")
        self.assertEqual(view["operations"][0]["resource_ids"], [r["resource_id"] for r in before["process_resources"]])
        self.assertEqual(view["execution_scope"]["state"], "active")
        with owner_lock(runtime.directory, before["run_id"]):
            store.interrupt(task)
        self.assertEqual(store.queue_status()["available"], 0)
        self.assertEqual(store.session_projection(task)["execution_scope"]["state"], "unknown")
        self.assertEqual([r["state"] for r in store.session_projection(task)["resources"]], ["unknown", "unknown"])
        self.assertEqual(store.session_projection(task, version=view["state_version"]), view)
        assert_session_history(self, store, task, after=before["cursor"]["sequence"])

    def test_retries_conflicts_and_invalid_input_leave_both_histories_unchanged(self):
        runtime, task = self.legacy()
        store = runtime.store
        initial = self.dump(store)
        for version in (True, 0, -1, "1", 2**53 - 1):
            with self.subTest(version=version), self.assertRaises(InvalidSnapshot):
                self.bind(store, task, version=version)
        for key in (None, "", "x" * 257):
            with self.subTest(key=key), self.assertRaises(InvalidSnapshot):
                self.bind(store, task, key=key)
        with self.assertRaises(NotFound):
            self.bind(store, "missing-task", version=1)
        with self.assertRaises(Conflict):
            self.bind(store, task, version=2)
        with self.assertRaises(IdempotencyConflict):
            self.bind(store, task, key="original")
        self.assertEqual(self.dump(store), initial)
        receipt = self.bind(store, task)
        store.cancel(task, idempotency_key="cancel-after-bind")
        saved = self.dump(store)
        self.assertEqual(self.bind(store, task, version=1), receipt)
        for version, key, error in ((2, "bind", IdempotencyConflict), (1, "new-bind", Conflict)):
            with self.assertRaises(error):
                self.bind(store, task, version=version, key=key)
        with self.assertRaises(IdempotencyConflict):
            self.bind(store, "another-task", version=1)
        self.assertEqual(self.dump(store), saved)
        fresh = store.submit(fixture_config(), idempotency_key="fresh")["snapshot"]
        fresh_before = self.dump(store)
        with self.assertRaises(Conflict):
            self.bind(store, fresh["task_id"])
        self.assertEqual(self.dump(store), fresh_before)
        assert_session_history(self, store, task, after=1)

    def test_concurrent_identical_and_distinct_bind_requests_create_one_identity(self):
        for identical in (True, False):
            with self.subTest(identical=identical):
                runtime, task = self.legacy()
                path = runtime.store.database.path
                def bind(number):
                    try:
                        return self.bind(TaskStore(path), task, version=1,
                                         key="bind" if identical else "bind-%d" % number)
                    except Conflict:
                        return None
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = list(pool.map(bind, range(12)))
                successes = [r for r in results if r is not None]
                self.assertEqual(len(successes), 12 if identical else 1)
                self.assertTrue(all(r == successes[0] for r in successes))
                self.assertEqual(len(self.history(runtime.store, task)["receipts"]), 2)
                assert_session_history(self, runtime.store, task, after=1)

    def test_bind_and_cancel_race_preserves_one_ordered_history(self):
        for _ in range(6):
            runtime, task = self.legacy()
            store = runtime.store
            gate = threading.Barrier(2)
            def bind():
                gate.wait(timeout=5)
                try:
                    return self.bind(store, task, version=1)
                except Conflict:
                    return None
            def cancel():
                gate.wait(timeout=5)
                return store.cancel(task, idempotency_key="cancel")
            with ThreadPoolExecutor(max_workers=2) as pool:
                bound, cancelled = pool.submit(bind), pool.submit(cancel)
                result, cancel_result = bound.result(), cancelled.result()
            self.assertEqual(cancel_result["snapshot"]["run_state"], "cancelled")
            if result is None:
                self.assertIsNone(store.get(task)["session"])
                self.bind(store, task, version=2)
            after = 2 if result is None else 1
            self.assertEqual(store.get(task)["state_version"], 3)
            assert_session_history(self, store, task, after=after)

    def test_standalone_collisions_and_races_cannot_split_authority(self):
        for field in ("session_id", "task_id", "run_id"):
            with self.subTest(field=field):
                runtime, task = self.legacy()
                store = runtime.store
                document, artifacts = fixture()
                if field != "session_id":
                    document[field] = store.get(task)[field]
                store.database.create(document, artifacts=artifacts, idempotency_key="import")
                before = self.dump(store)
                from harness_runtime.store import _id
                def collision(kind):
                    return document["session_id"] if kind == "session" and field == "session_id" else _id(kind)
                with patch("harness_runtime.store._id", side_effect=collision), self.assertRaises(Conflict):
                    self.bind(store, task)
                self.assertEqual(self.dump(store), before)
        for field in ("task_id", "run_id"):
            runtime, task = self.legacy()
            store = runtime.store
            document, artifacts = fixture()
            document[field] = store.get(task)[field]
            gate = threading.Barrier(2)
            def attempt(action):
                gate.wait(timeout=5)
                try:
                    action()
                    return True
                except Conflict:
                    return False
            with ThreadPoolExecutor(max_workers=2) as pool:
                bound = pool.submit(attempt, lambda: self.bind(store, task))
                imported = pool.submit(attempt, lambda: store.database.create(
                    document, artifacts=artifacts, idempotency_key="race-import"))
                self.assertEqual(int(bound.result()) + int(imported.result()), 1)
            with store.database._transaction() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 1)
            if store.get(task)["session"] is not None:
                assert_session_history(self, store, task, after=1)

    def test_public_session_writes_cannot_mutate_a_bound_legacy_session(self):
        runtime, task = self.legacy(state="interrupted")
        store = runtime.store
        self.bind(store, task)
        session = store.get(task)["session"]["session_id"]
        checkpoint = store.database.get(session)
        before = self.dump(store)
        changed = copy.deepcopy(checkpoint)
        changed["state_version"] += 1
        with self.assertRaises(Conflict):
            store.database.commit(changed, expected_version=checkpoint["state_version"],
                                  expected_epoch=0, idempotency_key=checkpoint["metadata"]["task_event_id"])
        for field in ("session_id", "task_id", "run_id"):
            document, artifacts = fixture()
            document[field] = checkpoint[field]
            with self.assertRaises(Conflict):
                store.database.create(document, artifacts=artifacts, idempotency_key="fork")
        self.assertEqual(self.dump(store), before)

    def test_binding_storage_faults_roll_back_every_write(self):
        runtime, task = self.legacy(state="interrupted")
        store = runtime.store
        targets = [("UPDATE", "runtime_tasks")] + [("INSERT", table) for table in (
            "runtime_events", "sessions", "artifacts", "snapshots", "events", "requests",
            "runtime_session_events", "runtime_requests")]
        for operation, table in targets:
            with self.subTest(table=table):
                with store.database._transaction(write=True) as db:
                    db.execute("CREATE TRIGGER reject_bind BEFORE " + operation + " ON " + table +
                               " BEGIN SELECT RAISE(ABORT, 'bind fault'); END")
                before = self.dump(store)
                with self.assertRaises(StorageError):
                    self.bind(store, task)
                self.assertEqual(self.dump(store), before)
                with store.database._transaction(write=True) as db:
                    db.execute("DROP TRIGGER reject_bind")
        self.bind(store, task)

    def test_binding_process_crashes_preserve_only_committed_baseline_and_receipt(self):
        boundaries = [("UPDATE runtime_tasks SET session_id", "after")]
        boundaries += [("INSERT INTO " + table, "after") for table in (
            "runtime_events", "sessions", "artifacts", "snapshots", "events", "requests",
            "runtime_session_events", "runtime_requests")]
        boundaries += [("COMMIT", "before"), ("COMMIT", "after")]
        for statement, phase in boundaries:
            with self.subTest(statement=statement, phase=phase):
                runtime, task = self.legacy(state="interrupted")
                store = runtime.store
                store.configure_queue(1)
                before = store.get(task)
                history = self.history(store, task)
                dump = self.dump(store)
                proof = runtime.directory / "crash-proof"
                worker = subprocess.run([sys.executable, str(Path(__file__).with_name("task_session_worker.py")),
                                         str(runtime.directory), "bind", task, statement, phase, str(proof)],
                                        env=child_environment(), capture_output=True, timeout=60)
                self.assertEqual(worker.returncode, 77, worker.stderr.decode())
                self.assertEqual(proof.read_text(), statement + ":" + phase)
                store = TaskStore(store.database.path)
                committed = statement == "COMMIT" and phase == "after"
                self.assertEqual(store.get(task)["session"] is not None, committed)
                if not committed:
                    self.assertEqual(self.dump(store), dump)
                after_crash = self.dump(store)
                receipt = self.bind(store, task, version=before["state_version"])
                if committed:
                    self.assertEqual(self.dump(store), after_crash)
                self.assertEqual(receipt["snapshot"]["state_version"], before["state_version"] + 1)
                self.assertEqual(store.queue_status()["available"], 0)
                self.assert_old_history(store, task, history)
                assert_session_history(self, store, task, after=before["cursor"]["sequence"])

    def test_untracked_projection_rejects_invented_scope_evidence(self):
        runtime, task = self.legacy(state="running", version=2)
        store = runtime.store
        self.bind(store, task)
        # Use a read-path projection directly with already decoded fixture bytes
        # to verify semantic rejection without pretending these bytes are stored.
        from harness_runtime.session_projection import project_checkpoint
        state = store.get(task)
        checkpoint = store.database.get(state["session"]["session_id"])
        for change in (
            lambda s: s["execution_scope"].update(mode="linux_subreaper", state="empty"),
            lambda s: s["execution_scope"].update(reason_code="invented-proof"),
        ):
            forged = copy.deepcopy(state)
            change(forged)
            with self.assertRaises(IntegrityError):
                project_checkpoint(checkpoint, forged)

    @unittest.skipUnless(sys.platform == "linux", "Linux descendant process scope")
    def test_bound_legacy_session_preserves_real_descendant_adoption_crash_evidence(self):
        for scenario in ("pipe", "git_pipe"):
            for fault in ("crash_before_adopt", "crash"):
                with self.subTest(scenario=scenario, fault=fault):
                    runtime, task = self.legacy(scope="linux_subreaper", workspace=scenario.startswith("git_"))
                    store = runtime.store
                    store.configure_queue(1)
                    bound = self.bind(store, task)["snapshot"]
                    (runtime.directory / task).mkdir()
                    worker = subprocess.run([sys.executable, str(Path(__file__).with_name("scope_worker.py")),
                                             str(runtime.directory), task, scenario, fault],
                                            env=child_environment(), capture_output=True, timeout=60)
                    self.assertEqual(worker.returncode, 74, worker.stderr.decode())
                    before = store.get(task)
                    self.assertEqual(before["session"]["session_id"], bound["session"]["session_id"])
                    self.assertEqual(before["execution_scope"]["state"], "active")
                    self.assertEqual(len(before["process_resources"]), 1 if fault == "crash_before_adopt" else 2)
                    assert_session_history(self, store, task, after=1)
                    reconciled = runtime.status(task)
                    self.assertEqual(reconciled["run_state"], "interrupted")
                    self.assertEqual(reconciled["execution_scope"]["state"], "unknown")
                    self.assertTrue(all(r["state"] == "unknown" for r in reconciled["process_resources"]))
                    self.assertEqual(store.queue_status()["available"], 0)
                    self.assertIsNone(runtime.launch(task))
                    assert_session_history(self, store, task, after=1)


if __name__ == "__main__":
    unittest.main()
