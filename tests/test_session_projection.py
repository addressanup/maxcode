"""Historical execution evidence, not another process-control authority."""

import copy
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness_state import Conflict, IntegrityError, InvalidSnapshot, NotFound
from harness_state.validation import canonical_json
from harness_runtime.control import Runtime, owner_lock
from harness_runtime.session_projection import projection_validator
from harness_runtime.store import TaskStore, fixture_config
from harness_runtime.supervisor import supervise
from legacy_runtime import remove_session_bindings
from session_assertions import assert_session_history


class SessionProjectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-session-projection-")
        self.addCleanup(self.temp.cleanup)
        self.runtime = Runtime(Path(self.temp.name) / "state")
        self.store = self.runtime.store
        self.serial = 0
        self.owner = "fixture-owner"

    def submit(self, *, scope="direct_child", claim=True):
        self.serial += 1
        receipt = self.store.submit(fixture_config(steps=1, interval_ms=1),
                                    idempotency_key="create-%d" % self.serial, process_scope=scope)
        task = receipt["snapshot"]["task_id"]
        if claim:
            lock = owner_lock(self.runtime.directory, receipt["snapshot"]["run_id"])
            lease = lock.__enter__()
            self.addCleanup(lock.__exit__, None, None, None)
            self.assertTrue(lease)
            self.store.claim(task, self.owner, os.getpid())
            if scope == "linux_subreaper":
                self.store.scope_empty(task, self.owner, expected_generation=1)
        return task

    def admit(self, task, purpose="fixture"):
        return self.store.process_admit(task, self.owner, purpose, "a" * 64, expected_generation=1)

    def update(self, task, resource, state, **fields):
        self.store.process_update(task, self.owner, resource, state, expected_generation=1, **fields)

    def dump(self):
        with self.store.database._transaction() as db:
            return list(db.iterdump())

    def test_real_counter_projects_exact_history_and_reopens_without_writes(self):
        task = self.submit(claim=False)
        first = self.store.session_projection(task)
        self.assertEqual(first["operations"], [])
        self.assertEqual(first["resources"], [])
        supervise(self.runtime, task)
        final = self.store.session_projection(task)
        self.assertEqual(final["run_state"], "finished")
        self.assertEqual(final["operations"][0]["state"], "succeeded")
        self.assertEqual(final["operations"][0]["outcome_scope"], "root_process")
        self.assertEqual(final["resources"][0]["state"], "closed")
        self.assertEqual(final["resources"][0]["descriptor"]["exit_code"], 0)
        self.assertEqual(self.store.session_projection(task, version=1), first)
        reopened = TaskStore(self.store.database.path)
        before = self.dump()
        self.assertEqual(reopened.session_projection(task), final)
        assert_session_history(self, reopened, task)
        self.assertEqual(self.dump(), before)
        final["resources"][0]["descriptor"]["pid"] = 99
        self.assertNotEqual(final, reopened.session_projection(task))

    def test_root_outcomes_preserve_intent_exit_codes_and_unknown_effects(self):
        cases = [
            ("launching", {}, "launching", "unknown"),
            ("not_started", {"reason": "process_launch_failed"}, "not_started", "closed"),
            ("exited", {"pid": 101, "exit_code": 0}, "succeeded", "closed"),
            ("exited", {"pid": 101, "exit_code": 2}, "failed", "closed"),
            ("exited", {"pid": 101, "exit_code": -15, "reason": "cancellation_requested"}, "cancelled", "closed"),
            ("exited", {"pid": 101, "exit_code": 0, "reason": "process_monitor_failure"}, "failed", "closed"),
            ("unknown", {"reason": "process_termination_unconfirmed"}, "unknown", "unknown"),
        ]
        for state, fields, operation_state, resource_state in cases:
            with self.subTest(state=state, fields=fields):
                task = self.submit()
                resource = self.admit(task)
                initial = self.store.session_projection(task)
                self.assertIsNone(initial["resources"][0]["descriptor"]["pid"])
                if state != "launching":
                    self.update(task, resource, state, **fields)
                view = self.store.session_projection(task)
                operation, projected = view["operations"][0], view["resources"][0]
                self.assertEqual(operation["state"], operation_state)
                self.assertEqual(projected["state"], resource_state)
                self.assertEqual(projected["descriptor"]["observed_state"], state)
                self.assertEqual(operation["exit_code"], fields.get("exit_code"))
                self.assertEqual(operation["reason_code"], fields.get("reason"))
                self.assertEqual(operation["arguments"], {"availability": "digest_only", "command_digest": "a" * 64})
                self.assertEqual(operation["operation_id"], initial["operations"][0]["operation_id"])
                self.assertEqual(operation["owner_ref"], self.owner)
                self.assertEqual(operation["owner_generation"], 1)
                projection_validator().validate(view)

    def test_adopted_children_share_root_operation_and_do_not_prove_empty_scope(self):
        task = self.submit(scope="linux_subreaper")
        root = self.admit(task, "workspace_git")
        self.update(task, root, "running", pid=101)
        child = self.store.process_adopt(task, self.owner, root, 102, expected_generation=1)
        running = self.store.session_projection(task)
        self.assertEqual(len(running["operations"]), 1)
        operation = running["operations"][0]
        self.assertEqual(operation["tool_name"], "diagnostic.git")
        self.assertEqual(operation["resource_ids"], [root, child])
        self.assertEqual({r["operation_id"] for r in running["resources"]}, {operation["operation_id"]})
        self.assertTrue(all(r["state"] == "live" for r in running["resources"]))
        self.update(task, root, "exited", pid=101, exit_code=0)
        uncertain = self.store.session_projection(task)
        self.assertEqual(uncertain["operations"][0]["state"], "succeeded")
        self.assertEqual(uncertain["execution_scope"]["state"], "active")
        self.assertEqual(uncertain["resources"][1]["state"], "live")
        with self.assertRaises(Conflict):
            self.store.finish(task, self.owner, 0, expected_generation=1)
        self.store.interrupt_owned(task, self.owner, "test-owner-loss", expected_generation=1)
        lost = self.store.session_projection(task)
        self.assertEqual(lost["run_state"], "interrupted")
        self.assertEqual(lost["execution_scope"]["state"], "unknown")
        self.assertEqual([r["state"] for r in lost["resources"]], ["closed", "unknown"])
        self.assertTrue(all(r["owner_loss"] == "not_recoverable" for r in lost["resources"]))
        self.assertEqual(self.store.session_projection(task, version=running["state_version"]), running)

    def test_same_command_and_reused_pid_do_not_merge_distinct_operations(self):
        task = self.submit()
        roots = []
        for _ in range(2):
            root = self.admit(task, "workspace_git")
            self.update(task, root, "exited", pid=101, exit_code=0)
            roots.append(root)
        view = self.store.session_projection(task)
        self.assertEqual([op["root_resource_id"] for op in view["operations"]], roots)
        self.assertEqual(len({op["operation_id"] for op in view["operations"]}), 2)
        self.assertEqual([op["resource_ids"] for op in view["operations"]], [[root] for root in roots])

    def test_cancellation_intent_does_not_invent_a_confirmed_operation_outcome(self):
        task = self.submit()
        root = self.admit(task)
        self.update(task, root, "running", pid=101)
        self.store.cancel(task, idempotency_key="cancel-intent")
        requested = self.store.session_projection(task)
        self.assertEqual(requested["run_state"], "stopping")
        self.assertEqual(requested["operations"][0]["state"], "running")
        self.assertEqual(requested["resources"][0]["state"], "live")
        self.update(task, root, "stopping", reason="cancellation_requested")
        stopping = self.store.session_projection(task)
        self.assertEqual(stopping["operations"][0]["state"], "stopping")
        self.assertIsNone(stopping["operations"][0]["exit_code"])

    def test_read_never_reconciles_dead_owner_or_releases_capacity(self):
        self.store.configure_queue(1)
        task = self.submit()
        resource = self.admit(task)
        self.update(task, resource, "running", pid=101)
        self.store.interrupt_owned(task, self.owner, "test-owner-loss", expected_generation=1)
        before = self.dump()
        with patch("harness_runtime.control.Runtime.status", side_effect=AssertionError("no reconciliation")), \
                patch("os.kill", side_effect=AssertionError("no signal")), \
                patch("os.killpg", side_effect=AssertionError("no group signal")):
            view = self.store.session_projection(task)
        self.assertEqual(view["resources"][0]["state"], "unknown")
        self.assertEqual(self.store.queue_status()["available"], 0)
        self.assertEqual(self.dump(), before)

    def test_concurrent_commit_cannot_mix_task_and_checkpoint_versions(self):
        task = self.submit(claim=False)
        original = self.store.session_projection(task)
        writer = TaskStore(self.store.database.path)
        load = self.store.database._load_snapshot

        def commit_during_read(*args, **kwargs):
            writer.cancel(task, idempotency_key="racing-cancel")
            return load(*args, **kwargs)

        with patch.object(self.store.database, "_load_snapshot", side_effect=commit_during_read):
            self.assertEqual(self.store.session_projection(task), original)
        newer = self.store.session_projection(task)
        self.assertEqual(newer["state_version"], original["state_version"] + 1)
        self.assertEqual(newer["run_state"], "cancelled")

    def test_unbound_legacy_and_invalid_versions_do_not_manufacture_history(self):
        task = self.submit(claim=False)
        for version in (True, 0, -1, 2**53, "1"):
            with self.subTest(version=version), self.assertRaises(InvalidSnapshot):
                self.store.session_projection(task, version=version)
        with self.assertRaises(NotFound):
            self.store.session_projection(task, version=999)
        with self.assertRaises(NotFound):
            self.store.session_projection("missing-task")
        with self.store.database._transaction(write=True) as db:
            remove_session_bindings(db)
            db.execute("UPDATE runtime_format SET version = 5")
        migrated = TaskStore(self.store.database.path)
        before = self.dump()
        with self.assertRaises(Conflict):
            migrated.session_projection(task)
        self.assertEqual(self.dump(), before)

    def rewrite_state(self, task, change):
        """Test semantic validation even if an attacker also replaces digests."""
        current = self.store.get(task)
        session, version = current["session"]["session_id"], current["state_version"]
        with self.store.database._transaction(write=True) as db:
            row = db.execute("SELECT payload FROM snapshots WHERE session_id = ? AND state_version = ?",
                             (session, version)).fetchone()
            checkpoint = json.loads(row[0])
            reference = checkpoint["metadata"]["runtime_state_ref"]
            blob = db.execute("SELECT data FROM artifacts WHERE session_id = ? AND artifact_id = ?",
                              (session, reference["id"])).fetchone()
            state = json.loads(blob[0])
            change(state)
            data = canonical_json(state).encode()
            reference.update(sha256=hashlib.sha256(data).hexdigest(), byte_length=len(data))
            db.execute("UPDATE artifacts SET data = ?, sha256 = ?, byte_length = ? WHERE session_id = ? AND artifact_id = ?",
                       (data, reference["sha256"], len(data), session, reference["id"]))
            payload = canonical_json(checkpoint)
            db.execute("UPDATE snapshots SET payload = ?, sha256 = ? WHERE session_id = ? AND state_version = ?",
                       (payload, hashlib.sha256(payload.encode()).hexdigest(), session, version))

    def test_forged_resource_graphs_and_malformed_sources_fail_closed(self):
        cases = [
            lambda s: s["process_resources"].append(copy.deepcopy(s["process_resources"][0])),
            lambda s: s["process_resources"][0].update(task_id="task-" + "b" * 32),
            lambda s: s["process_resources"][0].update(run_id="run-" + "b" * 32),
            lambda s: s["process_resources"][1].update(owner_token="another-owner"),
            lambda s: s["process_resources"][1].update(owner_generation=2),
            lambda s: s["process_resources"][1].update(origin_resource_id="resource-" + "b" * 32),
            lambda s: s["process_resources"][1].update(origin_resource_id=s["process_resources"][1]["resource_id"]),
            lambda s: s["process_resources"].reverse(),
            lambda s: s["process_resources"][1].update(command_digest="a" * 64),
            lambda s: s["process_resources"][0].update(pid=None),
            lambda s: s["process_resources"][0].update(owner_generation=True),
            lambda s: s["process_resources"][0].update(unrecognized="not retained"),
            lambda s: s["execution_scope"].update(mode="direct_child", state="untracked"),
            lambda s: s["execution_scope"].update(state="empty"),
            lambda s: s["execution_scope"].update(state="pending"),
            lambda s: s["execution_scope"].update(state="unsupported", reason_code="linux_scope_unavailable"),
            lambda s: s.update(process_tracking="legacy_untracked"),
            lambda s: s.pop("process_resources"),
        ]
        for index, change in enumerate(cases):
            with self.subTest(case=index):
                task = self.submit(scope="linux_subreaper")
                root = self.admit(task)
                self.update(task, root, "running", pid=101)
                self.store.process_adopt(task, self.owner, root, 102, expected_generation=1)
                self.rewrite_state(task, change)
                before = self.dump()
                with self.assertRaises(IntegrityError):
                    self.store.session_projection(task)
                self.assertEqual(self.dump(), before)

    def test_broken_event_correspondence_is_rejected(self):
        changes = [
            lambda e: e.update(event_id="event-" + "b" * 32),
            lambda e: e.update(run_id="run-" + "b" * 32),
            lambda e: e.update(stream="session_store"),
            lambda e: e.update(sequence=True),
            lambda e: e["payload"].update(state_version=True),
            lambda e: e["payload"].update(session={"session_id": "other", "state_version": 1}),
            lambda e: e["payload"].update(reason_code="invented"),
            lambda e: e["payload"].update(resource_id="resource-" + "b" * 32),
            lambda e: e.update(type="process.admitted"),
        ]
        for index, change in enumerate(changes):
            with self.subTest(case=index):
                task = self.submit(claim=False)
                with self.store.database._transaction(write=True) as db:
                    event = json.loads(db.execute("SELECT body FROM runtime_events WHERE task_id = ?", (task,)).fetchone()[0])
                    change(event)
                    db.execute("UPDATE runtime_events SET body = ? WHERE task_id = ?", (canonical_json(event), task))
                with self.assertRaises(IntegrityError):
                    self.store.session_projection(task)
        task = self.submit(claim=False)
        with self.store.database._transaction(write=True) as db:
            db.execute("DELETE FROM runtime_session_events WHERE task_id = ?", (task,))
        with self.assertRaises(IntegrityError):
            self.store.session_projection(task)
        task = self.submit(claim=False)
        session = self.store.get(task)["session"]["session_id"]
        with self.store.database._transaction(write=True) as db:
            db.execute("UPDATE sessions SET latest_version = latest_version + 1 WHERE session_id = ?", (session,))
        with self.assertRaises(IntegrityError):
            self.store.session_projection(task)

    def test_corrupt_blob_and_replaced_writer_are_rejected(self):
        task = self.submit(claim=False)
        session = self.store.get(task)["session"]["session_id"]
        with self.store.database._transaction(write=True) as db:
            db.execute("UPDATE artifacts SET data = X'00' WHERE session_id = ?", (session,))
        with self.assertRaises(IntegrityError):
            self.store.session_projection(task)
        task = self.submit(claim=False)
        session = self.store.get(task)["session"]["session_id"]
        with self.store.database._transaction(write=True) as db:
            db.execute("UPDATE sessions SET writer = 'standalone' WHERE session_id = ?", (session,))
        with self.assertRaises(IntegrityError):
            self.store.session_projection(task)


if __name__ == "__main__":
    unittest.main()
