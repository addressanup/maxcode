"""Canonical identity, writer isolation, atomic linkage, and compatibility."""

import copy
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from harness_state import (Conflict, IntegrityError, InvalidSnapshot, SessionStore,
                           StorageError, validate_snapshot)
from harness_state.validation import canonical_json
from harness_runtime.control import Runtime, child_environment, owner_lock
from harness_runtime.store import TaskStore, fixture_config
from harness_runtime.supervisor import supervise
from legacy_runtime import remove_session_bindings
from session_assertions import assert_session_history
from test_state import fixture


class TaskSessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-task-sessions-")
        self.addCleanup(self.temp.cleanup)
        self.runtime = Runtime(Path(self.temp.name) / "state")
        self.store = self.runtime.store
        self.path = self.store.database.path

    def submit(self, key="original"):
        return self.store.submit(fixture_config(steps=1), idempotency_key=key)

    def contents(self):
        with self.store.database._transaction() as db:
            return list(db.iterdump())

    def test_submission_and_complete_counter_have_one_canonical_history(self):
        receipt = self.submit()
        initial = receipt["snapshot"]
        task = initial["task_id"]
        first = assert_session_history(self, self.store, task)
        self.assertEqual(first["instructions"], [])
        self.assertEqual(first["model_epoch"], 0)
        self.assertIsNone(first["metadata"]["model_profile_ref"])
        supervise(self.runtime, task)
        reopened = TaskStore(self.path)
        final = assert_session_history(self, reopened, task)
        self.assertEqual(final["session_id"], initial["session"]["session_id"])
        state = json.loads(reopened.database.get_artifact(final["session_id"], final["metadata"]["runtime_state_ref"]))
        self.assertEqual(state, reopened.get(task))
        self.assertEqual(state["run_state"], "finished")
        self.assertEqual(state["process_resources"][0]["state"], "exited")
        self.assertEqual(reopened.submit(fixture_config(steps=1), idempotency_key="original"), receipt)
        self.assertEqual(reopened.database.get(first["session_id"], version=1), first)
        events = reopened.database.events_after(first["session_id"])
        self.assertTrue(all(e["stream"] == "session_store" for e in events))
        with self.assertRaises(InvalidSnapshot):
            reopened.events_after(task, {"stream": "session_store", "task_id": task, "sequence": 1})

    def test_duplicate_submit_and_claim_races_share_identity_and_one_writer(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            receipts = list(pool.map(lambda _: TaskStore(self.path).submit(
                fixture_config(steps=1), idempotency_key="original"), range(12)))
        self.assertTrue(all(receipt == receipts[0] for receipt in receipts))
        task = receipts[0]["snapshot"]["task_id"]
        run = receipts[0]["snapshot"]["run_id"]

        def claim(number):
            with owner_lock(self.runtime.directory, run) as lease:
                if lease:
                    return self.store.claim(task, "owner-%d" % number, os.getpid())
            return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            claims = list(pool.map(claim, range(12)))
        self.assertEqual(sum(c is not None for c in claims), 1)
        assert_session_history(self, self.store, task)
        with self.store.database._transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM runtime_requests").fetchone()[0], 1)

    def test_standalone_writes_cannot_fork_or_mutate_runtime_authority(self):
        task = self.submit()["snapshot"]["task_id"]
        checkpoint = assert_session_history(self, self.store, task)
        before = self.contents()
        standalone = SessionStore(self.path)
        changed = copy.deepcopy(checkpoint)
        changed["state_version"] += 1
        for key in ("external", checkpoint["metadata"]["task_event_id"]):
            with self.subTest(key=key):
                with self.assertRaises(Conflict):
                    standalone.commit(changed, expected_version=1, expected_epoch=0, idempotency_key=key)
                with self.assertRaises(Conflict):
                    standalone.create(checkpoint, idempotency_key=key)
        for field in ("session_id", "task_id", "run_id"):
            document, artifacts = fixture()
            document[field] = checkpoint[field]
            with self.subTest(field=field), self.assertRaises(Conflict):
                standalone.create(document, artifacts=artifacts, idempotency_key="fork-" + field)
        self.assertEqual(self.contents(), before)

    def test_runtime_binding_cannot_take_over_an_imported_task_or_run(self):
        document, artifacts = fixture()
        self.store.database.create(document, artifacts=artifacts, idempotency_key="import")
        from harness_runtime.store import _id
        for field, prefix in (("session_id", "session"), ("task_id", "task"), ("run_id", "run")):
            before = self.contents()
            with patch("harness_runtime.store._id", side_effect=lambda kind: document[field] if kind == prefix else _id(kind)):
                with self.subTest(field=field), self.assertRaises(Conflict):
                    self.submit()
            self.assertEqual(self.contents(), before)

    def test_stale_owner_and_generation_leave_both_histories_unchanged(self):
        snapshot = self.submit()["snapshot"]
        task = snapshot["task_id"]
        with owner_lock(self.runtime.directory, snapshot["run_id"]):
            self.store.claim(task, "original-owner", os.getpid())
            before = self.contents()
            for owner, generation in (("replacement-owner", 1), ("original-owner", 2)):
                with self.subTest(owner=owner, generation=generation):
                    with self.assertRaises(Conflict):
                        self.store.process_admit(task, owner, "fixture", "a" * 64, expected_generation=generation)
                    with self.assertRaises(Conflict):
                        self.store.interrupt_owned(task, owner, "test-interruption", expected_generation=generation)
            self.assertEqual(self.contents(), before)
        self.assertEqual(self.runtime.status(task)["run_state"], "interrupted")
        assert_session_history(self, self.store, task)

    def test_submission_storage_faults_never_leave_partial_identity_or_receipts(self):
        for table in ("sessions", "artifacts", "snapshots", "events", "requests", "runtime_session_events", "runtime_requests"):
            with self.subTest(table=table):
                with self.store.database._transaction(write=True) as db:
                    db.execute("CREATE TRIGGER reject_write BEFORE INSERT ON " + table +
                               " BEGIN SELECT RAISE(ABORT, 'test fault'); END")
                before = self.contents()
                with self.assertRaises(StorageError):
                    self.submit()
                self.assertEqual(self.contents(), before)
                with self.store.database._transaction(write=True) as db:
                    db.execute("DROP TRIGGER reject_write")
        task = self.submit()["snapshot"]["task_id"]
        assert_session_history(self, self.store, task)

    def test_multi_event_interruption_rolls_back_all_canonical_revisions_on_fault(self):
        snapshot = self.submit()["snapshot"]
        task = snapshot["task_id"]
        with owner_lock(self.runtime.directory, snapshot["run_id"]):
            self.store.claim(task, "owner", os.getpid())
            self.store.process_admit(task, "owner", "fixture", "a" * 64, expected_generation=1)
            version = self.store.get(task)["state_version"]
            with self.store.database._transaction(write=True) as db:
                db.execute("""CREATE TRIGGER reject_late_revision BEFORE INSERT ON runtime_session_events
                    WHEN NEW.state_version > %d BEGIN SELECT RAISE(ABORT, 'late fault'); END""" % (version + 1))
            before = self.contents()
            with self.assertRaises(StorageError):
                self.store.interrupt_owned(task, "owner", "test-interruption", expected_generation=1)
            self.assertEqual(self.contents(), before)
            with self.store.database._transaction(write=True) as db:
                db.execute("DROP TRIGGER reject_late_revision")
            self.store.interrupt_owned(task, "owner", "test-interruption", expected_generation=1)
        self.assertEqual(self.store.get(task)["state_version"], version + 2)
        assert_session_history(self, self.store, task)

    def crash(self, directory, operation, task, statement, phase):
        proof = Path(directory) / "crash-proof"
        worker = subprocess.run([sys.executable, str(Path(__file__).with_name("task_session_worker.py")),
                                 str(directory), operation, task, statement, phase, str(proof)],
                                env=child_environment(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(worker.returncode, 77, worker.stderr.decode())
        self.assertEqual(proof.read_text(), statement + ":" + phase)

    def test_submission_process_crashes_preserve_only_committed_identity(self):
        boundaries = [("INSERT INTO " + table, "after") for table in
                      ("runtime_tasks", "runtime_events", "sessions", "artifacts", "snapshots",
                       "events", "requests", "runtime_session_events", "runtime_requests")]
        boundaries += [("COMMIT", "before"), ("COMMIT", "after")]
        for number, (statement, phase) in enumerate(boundaries):
            with self.subTest(statement=statement, phase=phase):
                runtime = Runtime(Path(self.temp.name) / str(number))
                self.crash(runtime.directory, "submit", "unused", statement, phase)
                store = TaskStore(runtime.store.database.path)
                committed = statement == "COMMIT" and phase == "after"
                self.assertEqual(len(store.list_tasks()), int(committed))
                with store.database._transaction() as db:
                    for table in ("sessions", "snapshots", "artifacts", "events", "requests", "runtime_events",
                                  "runtime_session_events", "runtime_requests"):
                        self.assertEqual(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], int(committed), table)
                receipt = store.submit(fixture_config(steps=1), idempotency_key="original")
                task = receipt["snapshot"]["task_id"]
                self.assertEqual(len(store.list_tasks()), 1)
                assert_session_history(self, store, task)

    def test_claim_commit_crashes_preserve_linkage_and_uncertain_capacity(self):
        for phase in ("before", "after"):
            with self.subTest(phase=phase):
                runtime = Runtime(Path(self.temp.name) / phase)
                runtime.store.configure_queue(1)
                receipt = runtime.store.submit(fixture_config(steps=1), idempotency_key="original")
                task = receipt["snapshot"]["task_id"]
                self.crash(runtime.directory, "claim", task, "COMMIT", phase)
                self.assertEqual(runtime.store.get(task)["run_state"], "queued" if phase == "before" else "starting")
                assert_session_history(self, runtime.store, task)
                self.assertEqual(runtime.status(task)["run_state"], "queued" if phase == "before" else "interrupted")
                self.assertEqual(runtime.store.queue_status()["available"], int(phase == "before"))
                self.assertEqual(runtime.store.submit(fixture_config(steps=1), idempotency_key="original"), receipt)
                assert_session_history(self, runtime.store, task)

    def test_legacy_runtime_migration_keeps_history_unbound_and_binds_new_runs(self):
        receipt = self.submit()
        task = receipt["snapshot"]["task_id"]
        receipt["snapshot"].pop("session")
        with self.store.database._transaction(write=True) as db:
            remove_session_bindings(db)
            db.execute("UPDATE runtime_format SET version = 5")
            original_events = list(db.execute("SELECT body FROM runtime_events"))
            original_receipts = list(db.execute("SELECT receipt FROM runtime_requests"))
        store = TaskStore(self.path)
        self.assertEqual(store.submit(fixture_config(steps=1), idempotency_key="original"), receipt)
        self.assertIsNone(store.get(task)["session"])
        with store.database._transaction() as db:
            self.assertEqual(list(db.execute("SELECT body FROM runtime_events")), original_events)
            self.assertEqual(list(db.execute("SELECT receipt FROM runtime_requests")), original_receipts)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)
        store.cancel(task, idempotency_key="legacy-cancel")
        self.assertIsNone(store.get(task)["session"])
        new_task = store.submit(fixture_config(steps=1), idempotency_key="new")["snapshot"]["task_id"]
        assert_session_history(self, store, new_task)

    def test_format_one_session_migration_preserves_original_rows(self):
        document, artifacts = fixture()
        original = self.store.database.create(document, artifacts=artifacts, idempotency_key="import")
        with self.store.database._transaction(write=True) as db:
            db.execute("ALTER TABLE sessions DROP COLUMN writer")
            db.execute("DROP INDEX sessions_task_identity")
            db.execute("PRAGMA user_version = 1")
            rows = {table: list(db.execute("SELECT * FROM " + table)) for table in ("snapshots", "artifacts", "events", "requests")}
        migrated = SessionStore(self.path)
        replay = migrated.create(document, artifacts=artifacts, idempotency_key="import")
        self.assertEqual(replay.snapshot, original.snapshot)
        self.assertEqual(replay.event, original.event)
        self.assertTrue(replay.replayed)
        with migrated._transaction() as db:
            for table, expected in rows.items():
                self.assertEqual(list(db.execute("SELECT * FROM " + table)), expected)
            self.assertEqual(db.execute("SELECT writer FROM sessions").fetchone()[0], "standalone")
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)

    def test_session_migration_fault_rolls_back_column_and_version(self):
        with self.store.database._transaction(write=True) as db:
            db.execute("ALTER TABLE sessions DROP COLUMN writer")
            db.execute("DROP INDEX sessions_task_identity")
            db.execute("PRAGMA user_version = 1")
        connection = SessionStore._connection

        class FailVersion:
            def __init__(self, db):
                self.db = db

            def __getattr__(self, name):
                return getattr(self.db, name)

            def execute(self, sql, *args):
                if sql == "PRAGMA user_version = 2":
                    raise sqlite3.OperationalError("migration fault")
                return self.db.execute(sql, *args)

        @contextmanager
        def failed_connection(store):
            with connection(store) as db:
                yield FailVersion(db)

        with patch.object(SessionStore, "_connection", failed_connection), self.assertRaises(StorageError):
            SessionStore(self.path)
        with self.store.database._transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertNotIn("writer", [r[1] for r in db.execute("PRAGMA table_info(sessions)")])
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name = 'sessions_task_identity'").fetchone())
        SessionStore(self.path)

    def test_diagnostic_schema_rejects_model_state_and_invalid_event_identity(self):
        task = self.submit()["snapshot"]["task_id"]
        original = assert_session_history(self, self.store, task)
        for change in (
            lambda s: s.update(schema_version=3),
            lambda s: s.update(schema_version=[]),
            lambda s: s.update(model_epoch=1),
            lambda s: s["instructions"].append({"authority": "system"}),
            lambda s: s["conversation"].update(through_sequence=1),
            lambda s: s["metadata"].update(model_profile_ref={"id": "invented", "version": 1}),
            lambda s: s["metadata"].update(operations=[]),
            lambda s: s["metadata"]["task_control_cursor"].update(stream="session_store"),
            lambda s: s["metadata"]["task_control_cursor"].update(task_id="another-task"),
        ):
            changed = copy.deepcopy(original)
            change(changed)
            with self.assertRaises(InvalidSnapshot):
                validate_snapshot(changed)

    def test_diagnostic_blob_integrity_and_identity_are_checked_on_read(self):
        task = self.submit()["snapshot"]["task_id"]
        original = assert_session_history(self, self.store, task)
        session = original["session_id"]
        reference = original["metadata"]["runtime_state_ref"]
        with self.store.database._transaction(write=True) as db:
            db.execute("UPDATE artifacts SET data = X'00' WHERE session_id = ?", (session,))
        with self.assertRaises(IntegrityError):
            self.store.database.get(session)
        # Even coordinated bytes/digests cannot change the blob's task identity.
        state = self.store.get(task)
        state["task_id"] = "another-task"
        data = canonical_json(state).encode()
        digest = hashlib.sha256(data).hexdigest()
        reference.update(sha256=digest, byte_length=len(data))
        payload = canonical_json(original)
        with self.store.database._transaction(write=True) as db:
            db.execute("UPDATE artifacts SET data = ?, sha256 = ?, byte_length = ? WHERE session_id = ?",
                       (data, digest, len(data), session))
            db.execute("UPDATE snapshots SET payload = ?, sha256 = ? WHERE session_id = ?",
                       (payload, hashlib.sha256(payload.encode()).hexdigest(), session))
        with self.assertRaisesRegex(IntegrityError, "identity differ"):
            self.store.database.get(session)


if __name__ == "__main__":
    unittest.main()
