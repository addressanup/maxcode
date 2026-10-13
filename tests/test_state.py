import base64
import copy
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest import mock

from harness_state import (Artifact, Conflict, IdempotencyConflict, IncompatibleStore,
                           IntegrityError, InvalidSnapshot, NotFound, SessionStore,
                           StorageError, validate_snapshot)
from harness_state.validation import canonical_json

ROOT = Path(__file__).resolve().parents[1]


def fixture():
    document = json.loads((ROOT / "schemas/examples/session-state.v1.json").read_text())
    bundle = json.loads((ROOT / "schemas/examples/session-state.v1.artifacts.json").read_text())
    artifacts = tuple(Artifact(name, item["media_type"], base64.b64decode(item["data"], validate=True))
                      for name, item in bundle["artifacts"].items())
    return document, artifacts


def append_user(snapshot, artifact_id="artifact-followup", data=b"Keep the public API."):
    document = copy.deepcopy(snapshot)
    artifact = Artifact(artifact_id, "text/plain; charset=utf-8", data)
    document["state_version"] += 1
    document["conversation"]["through_sequence"] += 1
    sequence = document["conversation"]["through_sequence"]
    document["conversation"]["messages"].append({
        "message_id": "message-followup-" + str(sequence), "event_sequence": sequence,
        "role": "user", "trust": "user_instruction", "source_ref": {"id": "event-followup-" + str(sequence), "version": 1},
        "content_ref": artifact.reference, "operation_ids": [],
    })
    return document, (artifact,)


class ValidationTests(unittest.TestCase):
    def test_fixture_is_valid_and_detached(self):
        source, artifacts = fixture()
        validated = validate_snapshot(source)
        self.assertEqual(validated, source)
        self.assertEqual(len(artifacts), 10)
        validated["metadata"]["resources"].clear()
        self.assertEqual(len(source["metadata"]["resources"]), 2)

    def test_shape_trust_and_calendar_failures(self):
        mutations = {
            "unsupported schema": lambda s: s.update(schema_version=2),
            "boolean schema": lambda s: s.update(schema_version=True),
            "unknown provider field": lambda s: s.update(provider_messages=[]),
            "boolean counter": lambda s: s.update(state_version=True),
            "unsafe counter": lambda s: s.update(state_version=2**53),
            "non-JSON tuple": lambda s: s.update(instructions=tuple(s["instructions"])),
            "noninteger number": lambda s: s.update(state_version=19.0),
            "system in conversation": lambda s: s["conversation"]["messages"][0].update(role="system"),
            "promoted assistant": lambda s: s["conversation"]["messages"][1].update(trust="user_instruction"),
            "raw handle": lambda s: s["metadata"]["resources"][0].update(fd=7),
            "missing dispatch": lambda s: s["metadata"]["operations"][0].update(dispatch_record_ref=None),
            "invented success": lambda s: s["metadata"]["operations"][0].update(state="succeeded"),
            "wrong date": lambda s: s["conversation"]["summary"].update(created_at="2026-02-31T00:00:00Z"),
            "invalid date": lambda s: s["conversation"]["summary"].update(created_at="yesterday"),
            "missing projection": lambda s: s["metadata"]["swap"].update(projection_ref=None),
        }
        for label, change in mutations.items():
            with self.subTest(label=label):
                document, _ = fixture()
                change(document)
                with self.assertRaises(InvalidSnapshot):
                    validate_snapshot(document)

    def test_cross_record_failures(self):
        mutations = {
            "duplicate message": lambda s: s["conversation"]["messages"].append(copy.deepcopy(s["conversation"]["messages"][0])),
            "duplicate operation": lambda s: s["metadata"]["operations"].append(copy.deepcopy(s["metadata"]["operations"][0])),
            "absent resource": lambda s: s["metadata"]["operations"][0].update(resource_ids=["missing"]),
            "wrong owner": lambda s: s["metadata"]["resources"][0].update(owner_generation=8),
            "future operation": lambda s: s["metadata"]["operations"][0].update(origin_model_epoch=5),
            "absent approval": lambda s: s["metadata"]["operations"][0].update(approval_ref="missing"),
            "missing operation": lambda s: s["conversation"]["messages"][1].update(operation_ids=["missing"]),
            "cursor behind": lambda s: s["conversation"].update(through_sequence=2),
            "reverse ordering": lambda s: s["conversation"]["messages"].reverse(),
            "bad summary range": lambda s: s["conversation"]["summary"].update(source_through_sequence=99),
            "missing summary source": lambda s: s["conversation"]["summary"].update(source_refs=[{"id": "missing", "version": 1}]),
            "jumped epoch": lambda s: s["metadata"]["swap"].update(from_epoch=1),
            "wrong profile": lambda s: s["metadata"]["model_profile_ref"].update(id="other-profile"),
            "invalid switch base": lambda s: s["metadata"]["swap"].update(base_state_version=19),
            "unmatched tool result": lambda s: s["conversation"]["messages"][1].update(role="tool", trust="tool_output"),
        }
        for label, change in mutations.items():
            with self.subTest(label=label):
                document, _ = fixture()
                change(document)
                with self.assertRaises(InvalidSnapshot):
                    validate_snapshot(document)

    def test_timestamp_fraction_widths_are_preserved(self):
        document, _ = fixture()
        for width in range(10):
            fraction = "" if width == 0 else "." + "123456789"[:width]
            timestamp = "2024-02-29T23:59:59" + fraction + "Z"
            document["conversation"]["summary"]["created_at"] = timestamp
            with self.subTest(width=width):
                actual = validate_snapshot(document)
                self.assertEqual(actual["conversation"]["summary"]["created_at"], timestamp)

    def test_invalid_timestamp_diagnostics_identify_the_field(self):
        document, _ = fixture()
        invalid = ("2026-02-29T00:00:00.5Z", "2026-02-31T00:00:00.123456789Z",
                   "0000-01-01T00:00:00Z", "2026-10-07T24:00:00Z",
                   "2026-10-07T00:00:00.1234567890Z", "2026-10-07T00:00:00+00:00",
                   "2026-10-07T00:00:00.Z", "2026-10-07T00:00:00Z\n")
        for timestamp in invalid:
            document["conversation"]["summary"]["created_at"] = timestamp
            with self.subTest(timestamp=timestamp):
                with self.assertRaisesRegex(InvalidSnapshot, "/conversation/summary/created_at"):
                    validate_snapshot(document)

    def test_switch_failure_after_commit_keeps_the_target_binding(self):
        document, _ = fixture()
        switch = document["metadata"]["swap"]
        switch.update(status="failed_after_commit", reason_code="context_not_representable")
        validated = validate_snapshot(document)
        self.assertEqual(validated["model_epoch"], switch["to_epoch"])
        for change in (
            lambda s: s["metadata"]["swap"].update(reason_code=None),
            lambda s: s["metadata"]["swap"].update(projection_ref=None),
            lambda s: s.update(model_epoch=3),
            lambda s: s["metadata"].update(model_profile_ref={"id": "model-profile-a", "version": 1}),
            lambda s: s["metadata"]["swap"].update(status="blocked"),
        ):
            changed = copy.deepcopy(document)
            change(changed)
            with self.assertRaises(InvalidSnapshot):
                validate_snapshot(changed)

    def test_precommit_terminal_switch_states_keep_the_source_binding(self):
        for state in ("blocked", "aborted"):
            document, _ = fixture()
            document["model_epoch"] = 3
            document["metadata"]["model_profile_ref"] = {"id": "model-profile-a", "version": 1}
            document["metadata"]["swap"].update(status=state, reason_code="requested_stop", projection_ref=None)
            self.assertEqual(validate_snapshot(document), document)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "sessions.sqlite3"
        self.store = SessionStore(self.path)
        self.snapshot, self.artifacts = fixture()
        self.receipt = self.store.create(self.snapshot, artifacts=self.artifacts, idempotency_key="create-01")

    def sql(self, statement, parameters=()):
        with closing(sqlite3.connect(self.path)) as connection:
            cursor = connection.execute(statement, parameters)
            rows = cursor.fetchall()
            connection.commit()
            return rows

    def commit(self, document, artifacts=(), key="update-01", version=19, epoch=4):
        return self.store.commit(document, artifacts=artifacts, expected_version=version,
                                 expected_epoch=epoch, idempotency_key=key)

    def test_restart_preserves_snapshot_and_every_artifact_byte(self):
        reopened = SessionStore(self.path)
        self.assertEqual(reopened.get("session-01"), self.snapshot)
        for artifact in self.artifacts:
            self.assertEqual(reopened.get_artifact("session-01", artifact.reference), artifact.data)
        self.assertEqual(reopened.events_after("session-01"), [self.receipt.event])

    def test_database_configuration_and_new_file_permissions(self):
        self.assertEqual(self.sql("PRAGMA journal_mode")[0][0], "wal")
        with self.store._connection() as connection:
            self.assertEqual(connection.execute("PRAGMA synchronous").fetchone()[0], 2)
            self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        if os.name == "posix":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_replay_returns_original_receipt_after_later_updates(self):
        following, artifacts = append_user(self.snapshot)
        committed = self.commit(following, artifacts)
        replay = self.store.create(self.snapshot, artifacts=reversed(self.artifacts), idempotency_key="create-01")
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.snapshot, self.receipt.snapshot)
        self.assertEqual(replay.event, self.receipt.event)
        repeat_update = self.commit(following, artifacts)
        self.assertTrue(repeat_update.replayed)
        self.assertEqual(repeat_update.event, committed.event)
        self.assertEqual(len(self.store.events_after("session-01")), 2)
        self.assertEqual(self.store.get("session-01"), following)

    def test_reused_key_cannot_change_payload_or_preconditions(self):
        following, artifacts = append_user(self.snapshot)
        self.commit(following, artifacts)
        for version in (19, 20):
            changed = copy.deepcopy(following)
            if version == 19:
                changed["metadata"]["budget_ref"]["version"] += 1
            with self.subTest(version=version), self.assertRaises(IdempotencyConflict):
                self.commit(changed, artifacts, version=version)
        self.assertEqual(len(self.store.events_after("session-01")), 2)

    def test_compare_and_swap_rejects_stale_version_and_epoch(self):
        following, artifacts = append_user(self.snapshot)
        with self.assertRaises(Conflict):
            self.commit(following, artifacts, epoch=3)
        self.commit(following, artifacts)
        with self.assertRaises(Conflict):
            self.commit(following, artifacts, key="other-writer")
        self.assertEqual(self.store.get("session-01", version=19), self.snapshot)

    def test_snapshot_and_run_identity_cannot_be_rebound(self):
        following, artifacts = append_user(self.snapshot)
        for field in ("task_id", "run_id"):
            with self.subTest(field=field), self.assertRaises(InvalidSnapshot):
                changed = copy.deepcopy(following)
                changed[field] = "another-owner"
                self.commit(changed, artifacts)
        other = copy.deepcopy(self.snapshot)
        other["session_id"] = "session-02"
        with self.assertRaises(Conflict):
            self.store.create(other, artifacts=self.artifacts, idempotency_key="create-02")

    def test_separate_sessions_cannot_resolve_each_others_artifacts(self):
        other = copy.deepcopy(self.snapshot)
        other.update(session_id="session-02", run_id="run-02")
        with self.assertRaises(IntegrityError):
            self.store.create(other, idempotency_key="create-02")
        with self.assertRaises(NotFound):
            self.store.get("session-02")
        self.store.create(other, artifacts=self.artifacts, idempotency_key="create-02")
        self.assertEqual(self.store.get("session-02")["task_id"], "task-01")

    def test_missing_or_corrupt_artifact_rolls_back_creation(self):
        other = copy.deepcopy(self.snapshot)
        other.update(session_id="session-02", run_id="run-02")
        broken = self.artifacts[:-1]
        with self.assertRaises(IntegrityError):
            self.store.create(other, artifacts=broken, idempotency_key="create-02")
        self.assertEqual(self.sql("SELECT COUNT(*) FROM artifacts WHERE session_id = 'session-02'")[0][0], 0)
        changed = list(self.artifacts)
        first = changed[0]
        changed[0] = Artifact(first.artifact_id, first.media_type, b"damaged")
        with self.assertRaises(IntegrityError):
            self.store.create(other, artifacts=changed, idempotency_key="create-02")
        self.assertEqual(len(self.sql("SELECT * FROM sessions")), 1)

    def test_artifact_replacement_cannot_overwrite_history(self):
        previous = self.artifacts[0]
        # New user input can append a message, but cannot redefine bytes under
        # an ID already referenced by protected instructions or old messages.
        changed, artifacts = append_user(self.snapshot, previous.artifact_id, b"replacement")
        with self.assertRaises(IntegrityError):
            self.commit(changed, artifacts)
        self.assertEqual(self.store.get_artifact("session-01", previous.reference), previous.data)

    def test_corruption_is_detected_on_read(self):
        artifact = self.artifacts[0]
        self.sql("UPDATE artifacts SET data = ? WHERE artifact_id = ?", (b"corrupted", artifact.artifact_id))
        with self.assertRaises(IntegrityError):
            self.store.get("session-01")
        with self.assertRaises(IntegrityError):
            self.store.get_artifact("session-01", artifact.reference)

    def test_snapshot_corruption_and_forged_ownership_are_detected(self):
        self.sql("UPDATE snapshots SET payload = '{}' WHERE session_id = 'session-01'")
        with self.assertRaises(IntegrityError):
            self.store.get("session-01")
        changed = copy.deepcopy(self.snapshot)
        changed["task_id"] = "another-task"
        payload = canonical_json(changed)
        self.sql("UPDATE snapshots SET payload = ?, sha256 = ?", (payload, hashlib.sha256(payload.encode()).hexdigest()))
        with self.assertRaises(IntegrityError):
            self.store.get("session-01")

    def test_event_failure_rolls_back_all_mutation_records(self):
        following, artifacts = append_user(self.snapshot)
        self.sql("""CREATE TRIGGER fail_event BEFORE INSERT ON events
                    BEGIN SELECT RAISE(ABORT, 'injected event failure'); END""")
        with self.assertRaises(StorageError):
            self.commit(following, artifacts)
        self.assertEqual(self.store.get("session-01"), self.snapshot)
        for table, count in (("snapshots", 1), ("events", 1), ("requests", 1), ("artifacts", 10)):
            self.assertEqual(self.sql("SELECT COUNT(*) FROM " + table)[0][0], count)
        self.sql("DROP TRIGGER fail_event")
        self.assertEqual(self.commit(following, artifacts).snapshot, following)

    def test_old_epoch_tool_result_is_retained_with_unchanged_owner(self):
        following = copy.deepcopy(self.snapshot)
        following["state_version"] += 1
        result = Artifact("artifact-result", "application/octet-stream", b"\x00\xff\xfe\n")
        operation = following["metadata"]["operations"][0]
        operation.update(state="succeeded", result_ref=result.reference)
        following["conversation"]["through_sequence"] = 15
        following["conversation"]["messages"].append({
            "message_id": "message-result", "event_sequence": 15, "role": "tool", "trust": "tool_output",
            "source_ref": {"id": "event-result", "version": 1}, "content_ref": result.reference,
            "operation_ids": [operation["operation_id"]],
        })
        self.commit(following, (result,))
        self.assertEqual(operation["origin_model_epoch"], 3)
        self.assertEqual(self.store.get("session-01")["model_epoch"], 4)
        self.assertEqual(self.store.get_artifact("session-01", result.reference), result.data)

    def test_resource_and_operation_ownership_cannot_change(self):
        changed = copy.deepcopy(self.snapshot)
        changed["state_version"] += 1
        changed["metadata"]["operations"][0]["owner_generation"] = 8
        changed["metadata"]["resources"][0]["owner_generation"] = 8
        with self.assertRaises(InvalidSnapshot):
            self.commit(changed)

    def test_unknown_effect_cannot_return_to_dispatch(self):
        uncertain = copy.deepcopy(self.snapshot)
        uncertain["state_version"] += 1
        uncertain["metadata"]["operations"][0]["state"] = "unknown"
        self.commit(uncertain)
        replay = copy.deepcopy(uncertain)
        replay["state_version"] += 1
        replay["metadata"]["operations"][0]["state"] = "dispatched"
        with self.assertRaises(InvalidSnapshot):
            self.commit(replay, version=20, key="repeat-external-action")
        self.assertEqual(self.store.get("session-01"), uncertain)

    def test_plain_commit_cannot_perform_an_unprepared_model_swap(self):
        changed = copy.deepcopy(self.snapshot)
        changed["state_version"] += 1
        changed["model_epoch"] += 1
        metadata = changed["metadata"]
        metadata["model_profile_ref"] = {"id": "model-profile-c", "version": 1}
        metadata["swap"].update(from_epoch=4, to_epoch=5, base_state_version=19,
                                from_profile_ref={"id": "model-profile-b", "version": 1},
                                to_profile_ref={"id": "model-profile-c", "version": 1})
        validate_snapshot(changed)
        with self.assertRaises(InvalidSnapshot):
            self.commit(changed)

    def test_history_cannot_be_removed_or_rewritten(self):
        mutations = (
            lambda s: s["conversation"]["messages"].pop(),
            lambda s: s["conversation"]["messages"][1]["source_ref"].update(id="rewritten"),
            lambda s: s["metadata"]["operations"].clear(),
        )
        for change in mutations:
            changed = copy.deepcopy(self.snapshot)
            changed["state_version"] += 1
            change(changed)
            with self.assertRaises(InvalidSnapshot):
                self.commit(changed)

    def test_versioned_instruction_changes_require_a_configuration_boundary(self):
        changed = copy.deepcopy(self.snapshot)
        changed["state_version"] += 1
        content = Artifact("artifact-new-instruction", "text/plain", b"Preserve API compatibility.")
        instruction = changed["instructions"][0]
        instruction["content_ref"] = content.reference
        with self.assertRaises(InvalidSnapshot):
            self.commit(changed, (content,))
        instruction["version"] += 1
        instruction["source_ref"]["version"] += 1
        with self.assertRaises(InvalidSnapshot):
            self.commit(changed, (content,))
        self.assertEqual(self.store.get("session-01", version=19), self.snapshot)

    def test_ordinary_commits_cannot_remove_escalate_add_or_reorder_instructions(self):
        baseline = copy.deepcopy(self.snapshot)
        baseline.update(session_id="session-protected", run_id="run-protected")
        instruction = copy.deepcopy(baseline["instructions"][0])
        instruction.update(instruction_id="instruction-02", authority="developer")
        baseline["instructions"].append(instruction)
        self.store.create(baseline, artifacts=self.artifacts, idempotency_key="protected-bootstrap")
        mutations = (
            lambda s: s["instructions"].pop(0),
            lambda s: s["instructions"][1].update(authority="system", version=2),
            lambda s: s["instructions"].append(dict(instruction, instruction_id="instruction-03")),
            lambda s: s["instructions"].reverse(),
        )
        for change in mutations:
            changed = copy.deepcopy(baseline)
            changed["state_version"] += 1
            change(changed)
            validate_snapshot(changed)  # Each attack is shape-valid.
            with self.assertRaisesRegex(InvalidSnapshot, "configuration boundary"):
                self.commit(changed)
        self.assertEqual(self.store.get("session-protected"), baseline)

    def test_current_policy_contract_and_approvals_do_not_rewrite_a_summary(self):
        changed = copy.deepcopy(self.snapshot)
        changed["state_version"] += 1
        changed["conversation"]["through_sequence"] += 1
        changed["metadata"]["policy_ref"]["version"] += 1
        changed["metadata"]["completion_contract_ref"]["version"] += 1
        changed["metadata"]["approval_refs"] = [{"id": "approval-new", "version": 1}]
        self.commit(changed)
        current = SessionStore(self.path).get("session-01")
        self.assertEqual(current["conversation"]["summary"], self.snapshot["conversation"]["summary"])
        changed["state_version"] += 1
        changed["conversation"]["through_sequence"] += 1
        changed["metadata"]["approval_refs"][0]["version"] = 2
        self.commit(changed, version=20, key="approval-revision")
        self.assertEqual(self.store.get("session-01")["conversation"]["summary"], current["conversation"]["summary"])

    def test_summary_replacement_requires_new_identity_and_validation(self):
        changed = copy.deepcopy(self.snapshot)
        changed["state_version"] += 1
        changed["conversation"]["summary"]["created_at"] = "2026-10-07T01:00:00Z"
        with self.assertRaisesRegex(InvalidSnapshot, "immutable"):
            self.commit(changed)
        changed["conversation"]["summary"]["summary_id"] = "summary-02"
        with self.assertRaisesRegex(InvalidSnapshot, "own validation record"):
            self.commit(changed)
        changed["conversation"]["summary"]["validation_ref"] = {"id": "summary-validation-02", "version": 1}
        self.commit(changed)
        self.assertEqual(self.store.get("session-01", version=19), self.snapshot)

    def test_fractional_timestamp_snapshots_round_trip_without_normalization(self):
        for width in range(10):
            timestamp = "2026-10-07T00:00:00" + ("." + "123456789"[:width] if width else "") + "Z"
            document = copy.deepcopy(self.snapshot)
            document.update(session_id="session-fraction-" + str(width), run_id="run-fraction-" + str(width))
            document["conversation"]["summary"]["created_at"] = timestamp
            self.store.create(document, artifacts=self.artifacts, idempotency_key="fraction-import")
            reopened = SessionStore(self.path).get(document["session_id"])
            self.assertEqual(reopened, document)

    def test_postcommit_failure_snapshot_is_durable_but_not_a_coordinator(self):
        document = copy.deepcopy(self.snapshot)
        document.update(session_id="session-failed-switch", run_id="run-failed-switch")
        document["metadata"]["swap"].update(status="failed_after_commit", reason_code="context_not_representable")
        self.store.create(document, artifacts=self.artifacts, idempotency_key="import-failed-switch")
        self.assertEqual(SessionStore(self.path).get(document["session_id"]), document)
        changed = copy.deepcopy(document)
        changed["state_version"] += 1
        changed["metadata"]["swap"].update(status="completed", reason_code=None)
        with self.assertRaisesRegex(InvalidSnapshot, "swap coordinator"):
            self.commit(changed)

    def test_replay_rechecks_unique_blobs_once_per_page_and_not_across_reads(self):
        current = copy.deepcopy(self.snapshot)
        for version in range(20, 24):
            current["state_version"] = version
            current["metadata"]["budget_ref"]["version"] += 1
            self.commit(current, version=version - 1, key="budget-" + str(version))
        with mock.patch.object(self.store, "_checked_bytes", wraps=self.store._checked_bytes) as check:
            events = self.store.events_after("session-01")
            self.assertEqual(len(events), 5)
            self.assertEqual(check.call_count, len(self.artifacts))
        self.sql("UPDATE artifacts SET data = ? WHERE artifact_id = ?", (b"corrupted", self.artifacts[0].artifact_id))
        with self.assertRaises(IntegrityError):
            self.store.events_after("session-01")

    def test_replay_cache_does_not_hide_conflicting_blob_references(self):
        following, artifacts = append_user(self.snapshot)
        self.commit(following, artifacts)
        following["instructions"][0]["content_ref"]["sha256"] = "0" * 64
        payload = canonical_json(following)
        self.sql("UPDATE snapshots SET payload = ?, sha256 = ? WHERE state_version = 20",
                 (payload, hashlib.sha256(payload.encode()).hexdigest()))
        with self.assertRaises(IntegrityError):
            self.store.events_after("session-01")

    def test_new_operation_cannot_arrive_from_an_old_epoch(self):
        changed = copy.deepcopy(self.snapshot)
        changed["state_version"] += 1
        new_operation = copy.deepcopy(changed["metadata"]["operations"][0])
        new_operation.update(operation_id="operation-late", state="proposed", dispatch_record_ref=None)
        changed["metadata"]["operations"].append(new_operation)
        with self.assertRaises(InvalidSnapshot):
            self.commit(changed)

    def test_a_terminal_operation_cannot_be_restarted_or_rewritten(self):
        changed = copy.deepcopy(self.snapshot)
        changed["state_version"] += 1
        result = Artifact("artifact-terminal-result", "text/plain", b"Done.")
        changed["metadata"]["operations"][0].update(state="succeeded", result_ref=result.reference)
        self.commit(changed, (result,))
        for state in ("running", "failed"):
            replay = copy.deepcopy(changed)
            replay["state_version"] += 1
            replay["metadata"]["operations"][0]["state"] = state
            if state == "running":
                replay["metadata"]["operations"][0]["result_ref"] = None
            with self.subTest(state=state), self.assertRaises(InvalidSnapshot):
                self.commit(replay, version=20, key="rewrite-terminal")

    def test_event_reconnection_uses_stable_bounded_pages(self):
        following, artifacts = append_user(self.snapshot)
        updated = self.commit(following, artifacts)
        first = self.store.events_after("session-01", limit=1)
        second = SessionStore(self.path).events_after("session-01", after=first[0]["sequence"], limit=1)
        self.assertEqual(second, [updated.event])
        self.assertEqual(self.store.events_after("session-01", after=2), [])
        self.assertEqual(self.store.events_after("session-01", after=1), second)
        for cursor in (-1, True, 2**53):
            with self.assertRaises(InvalidSnapshot):
                self.store.events_after("session-01", after=cursor)
        with self.assertRaises(Conflict):
            self.store.events_after("session-01", after=3)

    def test_concurrent_writers_cannot_lose_an_update(self):
        barrier = threading.Barrier(2)

        def writer(index):
            store = SessionStore(self.path)
            following, artifacts = append_user(self.snapshot, "artifact-writer-" + str(index))
            barrier.wait(timeout=5)
            try:
                receipt = store.commit(following, artifacts=artifacts, expected_version=19,
                                       expected_epoch=4, idempotency_key="writer-" + str(index))
                return receipt.snapshot
            except Conflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(writer, (1, 2)))
        winners = [result for result in results if result is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.store.get("session-01"), winners[0])
        self.assertEqual(len(self.store.events_after("session-01")), 2)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM artifacts")[0][0], 11)

    def test_concurrent_duplicate_requests_share_one_receipt(self):
        barrier = threading.Barrier(2)
        following, artifacts = append_user(self.snapshot)

        def writer(_):
            store = SessionStore(self.path)
            barrier.wait(timeout=5)
            return store.commit(following, artifacts=artifacts, expected_version=19,
                                expected_epoch=4, idempotency_key="same-request")

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(writer, (1, 2)))
        self.assertEqual(results[0].event, results[1].event)
        self.assertEqual(sorted(result.replayed for result in results), [False, True])
        self.assertEqual(len(self.store.events_after("session-01")), 2)

    def test_process_exit_before_and_after_commit(self):
        script = '''
import os, sys
from harness_state import Artifact, SessionStore
class CrashStore(SessionStore):
    def _write_revision(self, *args):
        sequence = super()._write_revision(*args)
        if sys.argv[2] == "before":
            os._exit(90)
        return sequence
store = CrashStore(sys.argv[1])
snapshot = store.get("session-01")
snapshot["state_version"] += 1
snapshot["metadata"]["budget_ref"]["version"] += 1
artifact = Artifact("artifact-crash-result", "text/plain", b"Result before crash.")
snapshot["metadata"]["operations"][0].update(state="succeeded", result_ref=artifact.reference)
store.commit(snapshot, artifacts=[artifact], expected_version=19, expected_epoch=4, idempotency_key="crash-write")
os._exit(91)
'''
        environment = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        for phase, code in (("before", 90), ("after", 91)):
            with self.subTest(phase=phase):
                process = subprocess.run([sys.executable, "-c", script, str(self.path), phase],
                                         # Allow Python bootstrap on a busy VM; this test
                                         # asserts crash ordering, not startup latency.
                                         env=environment, capture_output=True, text=True, timeout=60)
                self.assertEqual(process.returncode, code, process.stderr)
                reopened = SessionStore(self.path)
                if phase == "before":
                    self.assertEqual(reopened.get("session-01"), self.snapshot)
                    self.assertEqual(len(reopened.events_after("session-01")), 1)
                    self.assertEqual(self.sql("SELECT COUNT(*) FROM artifacts")[0][0], 10)
                else:
                    expected = copy.deepcopy(self.snapshot)
                    expected["state_version"] += 1
                    expected["metadata"]["budget_ref"]["version"] += 1
                    artifact = Artifact("artifact-crash-result", "text/plain", b"Result before crash.")
                    expected["metadata"]["operations"][0].update(state="succeeded", result_ref=artifact.reference)
                    replay = reopened.commit(expected, expected_version=19, expected_epoch=4,
                                             idempotency_key="crash-write", artifacts=[artifact])
                    self.assertTrue(replay.replayed)
                    self.assertEqual(replay.snapshot, expected)
                    self.assertEqual(len(reopened.events_after("session-01")), 2)
                    self.assertEqual(reopened.get_artifact("session-01", artifact.reference), artifact.data)

    def test_unsupported_database_version_is_not_migrated(self):
        self.sql("PRAGMA user_version = 99")
        with self.assertRaises(IncompatibleStore):
            SessionStore(self.path)
        self.assertEqual(self.sql("PRAGMA user_version")[0][0], 99)

    def test_unrelated_database_is_not_claimed(self):
        other = Path(self.directory.name) / "unrelated.sqlite3"
        with closing(sqlite3.connect(other)) as connection:
            connection.execute("CREATE TABLE unrelated (id TEXT)")
            connection.commit()
        with self.assertRaises(IncompatibleStore):
            SessionStore(other)
        with closing(sqlite3.connect(other)) as connection:
            self.assertEqual(connection.execute("PRAGMA application_id").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT name FROM sqlite_master").fetchall(), [("unrelated",)])


if __name__ == "__main__":
    unittest.main()
