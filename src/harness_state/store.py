"""SQLite snapshots, immutable artifact bytes, mutation receipts, and events.

Every public method uses its own bounded connection. Writers serialize with
BEGIN IMMEDIATE and compare the caller's state version inside that transaction.
All successful mutation receipts are returned only after COMMIT completes.
"""

import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from .errors import (Conflict, IdempotencyConflict, IncompatibleStore,
                     IntegrityError, InvalidSnapshot, NotFound, StorageError)
from .validation import (MAX_COUNTER, artifact_references, canonical_json,
                         validate_reference, validate_snapshot, validate_transition)

APPLICATION_ID = 0x48524E53
DATABASE_VERSION = 2

WRITER_COLUMN = "writer TEXT NOT NULL DEFAULT 'standalone' CHECK (writer IN ('standalone', 'diagnostic_runtime'))"
TASK_INDEX = "CREATE INDEX sessions_task_identity ON sessions (task_id)"

DDL = (
    """CREATE TABLE sessions (
        session_id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        run_id TEXT NOT NULL UNIQUE,
        latest_version INTEGER NOT NULL,
        %s
    )""" % WRITER_COLUMN,
    TASK_INDEX,
    """CREATE TABLE snapshots (
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        state_version INTEGER NOT NULL,
        payload TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        PRIMARY KEY (session_id, state_version)
    )""",
    """CREATE TABLE artifacts (
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        artifact_id TEXT NOT NULL,
        media_type TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        byte_length INTEGER NOT NULL,
        data BLOB NOT NULL,
        PRIMARY KEY (session_id, artifact_id)
    )""",
    """CREATE TABLE events (
        session_id TEXT NOT NULL,
        sequence INTEGER NOT NULL,
        event_id TEXT NOT NULL UNIQUE,
        state_version INTEGER NOT NULL,
        kind TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (session_id, sequence),
        FOREIGN KEY (session_id, state_version)
            REFERENCES snapshots(session_id, state_version)
    )""",
    """CREATE TABLE requests (
        session_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        digest TEXT NOT NULL,
        state_version INTEGER NOT NULL,
        event_sequence INTEGER NOT NULL,
        PRIMARY KEY (session_id, idempotency_key),
        FOREIGN KEY (session_id, state_version)
            REFERENCES snapshots(session_id, state_version),
        FOREIGN KEY (session_id, event_sequence)
            REFERENCES events(session_id, sequence)
    )""",
)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _counter(value, label):
    if type(value) is not int or not 0 <= value <= MAX_COUNTER:
        raise InvalidSnapshot(label + " must be a nonnegative safe JSON integer")


@dataclass(frozen=True)
class Artifact:
    """Legacy API name for an immutable content blob, not a task-output manifest."""

    artifact_id: str
    media_type: str
    data: bytes

    def __post_init__(self):
        if type(self.data) is not bytes:
            raise InvalidSnapshot("Artifact data must be immutable bytes")
        validate_reference(self.reference)

    @property
    def reference(self):
        return {"id": self.artifact_id, "sha256": _digest(self.data),
                "media_type": self.media_type, "byte_length": len(self.data)}


@dataclass(frozen=True)
class CommitResult:
    snapshot: Dict[str, Any]
    event: Dict[str, Any]
    replayed: bool = False


class SessionStore:
    """Trusted, in-process persistence API; no tools or model calls are executed.

    Use a local filesystem path. The containing directory must already exist.
    New database files use mode 0600. Existing file permissions are preserved.
    SQLite WAL + synchronous=FULL is configured; tested recovery covers process
    exit, not host power loss or broken/network filesystem semantics.
    read_only=True requires an existing current-format store and uses mode=ro;
    it never initializes, migrates or permits a write transaction.
    """

    def __init__(self, path, *, read_only=False):
        self.path = Path(path).expanduser().absolute()
        self.read_only = read_only
        if str(path) == ":memory:":
            raise InvalidSnapshot("A persistent database path is required")
        if read_only:
            with self._transaction() as connection:
                if (connection.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID or
                        connection.execute("PRAGMA user_version").fetchone()[0] != DATABASE_VERSION):
                    raise IncompatibleStore("Read-only access requires the current session database format")
            return
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        except OSError as exc:
            raise StorageError("Cannot create the session database") from exc
        else:
            os.close(descriptor)
        self._initialize()

    @contextmanager
    def _connection(self):
        connection = None
        try:
            connection = sqlite3.connect(self.path.as_uri() + "?mode=ro" if self.read_only else str(self.path),
                                         uri=self.read_only, timeout=5.0, isolation_level=None)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA synchronous = FULL")
            yield connection
        except sqlite3.Error as exc:
            raise StorageError("Session database operation failed") from exc
        finally:
            if connection is not None:
                connection.close()

    @contextmanager
    def _transaction(self, write=False):
        if write and self.read_only:
            raise StorageError("Read-only session access cannot write or migrate state")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    def _initialize(self):
        with self._transaction(write=True) as connection:
            app = connection.execute("PRAGMA application_id").fetchone()[0]
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
            ).fetchall()
            if app == APPLICATION_ID:
                if version == 1:
                    connection.execute("ALTER TABLE sessions ADD COLUMN " + WRITER_COLUMN)
                    connection.execute(TASK_INDEX)
                    connection.execute("PRAGMA user_version = " + str(DATABASE_VERSION))
                elif version != DATABASE_VERSION:
                    raise IncompatibleStore("Unsupported database version; no migration was attempted")
            elif app == 0 and version == 0 and not tables:
                for statement in DDL:
                    connection.execute(statement)
                connection.execute("PRAGMA application_id = " + str(APPLICATION_ID))
                connection.execute("PRAGMA user_version = " + str(DATABASE_VERSION))
            else:
                raise IncompatibleStore("Path contains another application's database")
        with self._connection() as connection:
            mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if mode != "wal":
                raise StorageError("WAL journaling is unavailable for this database")

    def create(self, snapshot, *, artifacts=(), idempotency_key):
        """Import a trusted checkpoint and its bytes atomically.

        A checkpoint may start at a nonzero version. Import preserves recorded
        resource states; it does not resume or establish ownership of a resource.
        """
        return self._save(snapshot, artifacts, idempotency_key, None, None)

    @staticmethod
    def _cleanup_workspaces(connection):
        # The shared database can contain diagnostic runtime state. Older or
        # standalone databases have no workspace column and no cleanup effects.
        if not any(row[1] == "workspace" for row in connection.execute("PRAGMA table_info(runtime_tasks)")):
            return
        for row in connection.execute("""SELECT workspace FROM runtime_tasks
                WHERE workspace LIKE '%"cleanup":%'"""):
            workspace = json.loads(row[0])
            if workspace.get("cleanup") is not None:
                yield workspace

    def commit(self, snapshot, *, expected_version, expected_epoch,
               idempotency_key, artifacts=()):
        """Commit an ordinary runtime mutation, excluding model/resource rebinding."""
        _counter(expected_version, "Expected state version")
        _counter(expected_epoch, "Expected model epoch")
        return self._save(snapshot, artifacts, idempotency_key,
                          expected_version, expected_epoch)

    def commit_swap(self, snapshot, *, expected_version, expected_epoch,
                    idempotency_key, artifacts=()):
        """Commit a swap-coordinator mutation: epoch/profile rebinds allowed.

        Same compare-and-set fences as commit; the caller is the switch
        coordinator implementing the durable handover, so the transition
        validator permits model-epoch, profile and swap changes. Nothing
        else about the transition rules relaxes.
        """
        _counter(expected_version, "Expected state version")
        _counter(expected_epoch, "Expected model epoch")
        return self._save(snapshot, artifacts, idempotency_key,
                          expected_version, expected_epoch, coordinator=True)

    def _save(self, snapshot, artifacts, key, expected_version, expected_epoch,
              *, coordinator=False):
        document = validate_snapshot(snapshot)
        if document["schema_version"] == 2:
            raise Conflict("Diagnostic checkpoints are written only through task control")
        if type(key) is not str or not 1 <= len(key) <= 256:
            raise InvalidSnapshot("An idempotency key of 1–256 characters is required")
        bundle = tuple(artifacts)
        if any(not isinstance(artifact, Artifact) for artifact in bundle):
            raise InvalidSnapshot("Expected Artifact instances")
        if len({a.artifact_id for a in bundle}) != len(bundle):
            raise InvalidSnapshot("Duplicate artifact in mutation")
        references = list(artifact_references(document))
        if not {a.artifact_id for a in bundle} <= {ref["id"] for ref in references}:
            raise InvalidSnapshot("Mutation includes unreferenced artifact bytes")
        request = {"snapshot": document, "expected_version": expected_version,
                   "expected_epoch": expected_epoch,
                   "artifacts": sorted((a.reference for a in bundle), key=lambda ref: ref["id"])}
        digest = _digest(canonical_json(request).encode("utf-8"))
        session_id = document["session_id"]

        with self._transaction(write=True) as connection:
            if connection.execute("""SELECT 1 FROM sessions WHERE writer = 'diagnostic_runtime'
                AND (session_id = ? OR task_id = ? OR run_id = ?)""",
                                  (session_id, document["task_id"], document["run_id"])).fetchone():
                raise Conflict("Task/run session is owned by diagnostic task control")
            recorded = connection.execute(
                "SELECT * FROM requests WHERE session_id = ? AND idempotency_key = ?",
                (session_id, key)).fetchone()
            if recorded is not None:
                if recorded["digest"] != digest:
                    raise IdempotencyConflict("Idempotency key was used for different request content")
                # Return the original receipt, even if the session has advanced.
                result = self._result(connection, session_id, recorded["state_version"],
                                      recorded["event_sequence"], replayed=True)
            else:
                head = connection.execute("SELECT * FROM sessions WHERE session_id = ?",
                                          (session_id,)).fetchone()
                if expected_version is None:
                    if head is not None:
                        raise Conflict("Session already exists")
                    if connection.execute("SELECT 1 FROM sessions WHERE run_id = ?",
                                          (document["run_id"],)).fetchone():
                        raise Conflict("Run already belongs to a session")
                    if any(w["cleanup"]["state"] != "removed" for w in self._cleanup_workspaces(connection)):
                        raise Conflict("Opaque session import is blocked while cleanup effects remain uncertain")
                    connection.execute("""INSERT INTO sessions
                        (session_id, task_id, run_id, latest_version) VALUES (?, ?, ?, ?)""",
                                       (session_id, document["task_id"], document["run_id"],
                                        document["state_version"]))
                    kind = "session.created"
                else:
                    if head is None:
                        raise NotFound("Session does not exist")
                    previous = self._load_snapshot(connection, session_id)
                    if previous["state_version"] != expected_version:
                        raise Conflict("State version changed; reload before committing")
                    if previous["model_epoch"] != expected_epoch:
                        raise Conflict("Model epoch changed; obsolete writer rejected")
                    validate_transition(previous, document, coordinator=coordinator)
                    kind = "session.updated"

                for artifact in bundle:
                    self._insert_artifact(connection, session_id, artifact)
                self._verify_artifacts(connection, document)
                event_sequence = self._write_revision(connection, document, kind, key, digest)
                result = self._result(connection, session_id, document["state_version"], event_sequence)
        return result

    def _save_diagnostic_checkpoint(self, connection, snapshot, artifact, *, legacy_binding=False):
        """Internal task-control write using its already-fenced SQLite transaction.

        No independent connection/commit and no public import or owner takeover.
        TaskStore writes the matching task event and FK correspondence before
        the surrounding transaction can commit. Only its explicit legacy bind
        may start a session after task submission; earlier history stays absent.
        """
        document = validate_snapshot(snapshot)
        if document["schema_version"] != 2 or artifact.reference != document["metadata"]["runtime_state_ref"]:
            raise InvalidSnapshot("Expected a diagnostic checkpoint and its state blob")
        session_id = document["session_id"]
        head = connection.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if head is None:
            version = document["state_version"]
            sequence = document["metadata"]["task_control_cursor"]["sequence"]
            if legacy_binding and (version < 2 or sequence < 2):
                raise Conflict("Legacy binding must follow existing task history")
            if not legacy_binding and (version != 1 or sequence != 1):
                raise Conflict("Diagnostic binding must begin with task submission")
            if connection.execute("SELECT 1 FROM sessions WHERE task_id = ? OR run_id = ?",
                                  (document["task_id"], document["run_id"])).fetchone():
                raise Conflict("Diagnostic task/run already has a canonical session")
            connection.execute("""INSERT INTO sessions
                (session_id, task_id, run_id, latest_version, writer)
                VALUES (?, ?, ?, ?, 'diagnostic_runtime')""",
                               (session_id, document["task_id"], document["run_id"], document["state_version"]))
            kind = "session.created"
        else:
            if legacy_binding:
                raise Conflict("Legacy binding cannot replace an existing session")
            if head["writer"] != "diagnostic_runtime":
                raise Conflict("Diagnostic task cannot take over a standalone session")
            previous = self._load_snapshot(connection, session_id)
            validate_transition(previous, document)
            kind = "session.updated"
        self._insert_artifact(connection, session_id, artifact)
        # V2 has exactly one state blob. Its identity check includes byte/hash
        # verification; do not read and hash it again through the v1 walker.
        self._check_diagnostic_state(connection, document)
        key = document["metadata"]["task_event_id"]
        digest = _digest(canonical_json(document).encode("utf-8"))
        self._write_revision(connection, document, kind, key, digest)

    def _check_diagnostic_state(self, connection, document):
        if document["schema_version"] != 2:
            return
        metadata = document["metadata"]
        reference = metadata["runtime_state_ref"]
        row = connection.execute("SELECT * FROM artifacts WHERE session_id = ? AND artifact_id = ?",
                                 (document["session_id"], reference["id"])).fetchone()
        try:
            state = json.loads(self._checked_bytes(row, reference))
            if (state["task_id"] != document["task_id"] or state["run_id"] != document["run_id"]
                    or state["state_version"] != document["state_version"]
                    or state["session"] != {"session_id": document["session_id"],
                                            "state_version": document["state_version"]}
                    or state["cursor"] != metadata["task_control_cursor"]):
                raise IntegrityError("Diagnostic state and canonical checkpoint identity differ")
        except (ValueError, KeyError, TypeError) as exc:
            raise IntegrityError("Diagnostic state blob is invalid") from exc

    def _insert_artifact(self, connection, session_id, artifact):
        existing = connection.execute(
            "SELECT * FROM artifacts WHERE session_id = ? AND artifact_id = ?",
            (session_id, artifact.artifact_id)).fetchone()
        if existing is not None:
            self._checked_bytes(existing, artifact.reference)
            if bytes(existing["data"]) != artifact.data:
                raise IntegrityError("An immutable artifact cannot be replaced")
            return
        reference = artifact.reference
        connection.execute("INSERT INTO artifacts VALUES (?, ?, ?, ?, ?, ?)",
                           (session_id, artifact.artifact_id, artifact.media_type,
                            reference["sha256"], reference["byte_length"], artifact.data))

    @staticmethod
    def _checked_bytes(row, reference):
        if row is None:
            raise IntegrityError("A referenced artifact is missing")
        actual = {"id": row["artifact_id"], "sha256": row["sha256"],
                  "media_type": row["media_type"], "byte_length": row["byte_length"]}
        data = bytes(row["data"])
        if actual != reference or _digest(data) != reference["sha256"] or len(data) != reference["byte_length"]:
            raise IntegrityError("Artifact bytes or metadata fail integrity validation")
        return data

    def _verify_artifacts(self, connection, document, verified=None):
        # The caller can reuse successful checks only within one read
        # transaction. Never retain this cache across transactions or writes.
        if verified is None:
            verified = set()
        seen: dict[str, dict] = {}
        for reference in artifact_references(document):
            artifact_id = reference["id"]
            if artifact_id in seen:
                if seen[artifact_id] != reference:
                    raise IntegrityError("Snapshot contains conflicting references to an artifact")
                continue
            seen[artifact_id] = reference
            cache_key = (document["session_id"], artifact_id, reference["sha256"],
                         reference["media_type"], reference["byte_length"])
            if cache_key in verified:
                continue
            row = connection.execute(
                "SELECT * FROM artifacts WHERE session_id = ? AND artifact_id = ?",
                (document["session_id"], artifact_id)).fetchone()
            self._checked_bytes(row, reference)
            verified.add(cache_key)

    def _write_revision(self, connection, document, kind, key, digest):
        session_id, version = document["session_id"], document["state_version"]
        encoded = canonical_json(document)
        connection.execute("INSERT INTO snapshots VALUES (?, ?, ?, ?)",
                           (session_id, version, encoded, _digest(encoded.encode("utf-8"))))
        connection.execute("UPDATE sessions SET latest_version = ? WHERE session_id = ?",
                           (version, session_id))
        sequence = connection.execute(
            "SELECT COALESCE(MAX(sequence), 0) + 1 FROM events WHERE session_id = ?",
            (session_id,)).fetchone()[0]
        _counter(sequence, "Event sequence")
        timestamp = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        connection.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?)",
                           (session_id, sequence, "event-" + uuid.uuid4().hex, version, kind, timestamp))
        connection.execute("INSERT INTO requests VALUES (?, ?, ?, ?, ?)",
                           (session_id, key, digest, version, sequence))
        return sequence

    def _load_snapshot(self, connection, session_id, version=None, verified=None):
        head = connection.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if head is None:
            raise NotFound("Session does not exist")
        target = head["latest_version"] if version is None else version
        row = connection.execute("SELECT * FROM snapshots WHERE session_id = ? AND state_version = ?",
                                 (session_id, target)).fetchone()
        if row is None:
            if target == head["latest_version"]:
                raise IntegrityError("Current snapshot is missing")
            raise NotFound("Snapshot version does not exist")
        try:
            if _digest(row["payload"].encode("utf-8")) != row["sha256"]:
                raise IntegrityError("Snapshot digest does not match stored content")
            document = validate_snapshot(json.loads(row["payload"]))
        except (InvalidSnapshot, ValueError, UnicodeError) as exc:
            raise IntegrityError("Stored snapshot is invalid") from exc
        if (document["session_id"], document["task_id"], document["run_id"], document["state_version"]) != (
                session_id, head["task_id"], head["run_id"], target):
            raise IntegrityError("Snapshot ownership or version differs from its index")
        if document["schema_version"] == 2:
            self._check_diagnostic_state(connection, document)
        else:
            self._verify_artifacts(connection, document, verified)
        return document

    def _event(self, connection, row, document=None, verified=None):
        if document is None:
            document = self._load_snapshot(connection, row["session_id"], row["state_version"], verified)
        return {"schema_version": 1, "stream": "session_store", "event_id": row["event_id"], "session_id": row["session_id"],
                "task_id": document["task_id"], "run_id": document["run_id"],
                "sequence": row["sequence"], "type": row["kind"], "timestamp": row["created_at"],
                "payload": {"state_version": document["state_version"], "model_epoch": document["model_epoch"]}}

    def _result(self, connection, session_id, version, sequence, replayed=False):
        row = connection.execute("SELECT * FROM events WHERE session_id = ? AND sequence = ?",
                                 (session_id, sequence)).fetchone()
        if row is None or row["state_version"] != version:
            raise IntegrityError("Mutation receipt has no matching event")
        document = self._load_snapshot(connection, session_id, version)
        return CommitResult(document, self._event(connection, row, document), replayed)

    def get(self, session_id, *, version=None):
        if version is not None:
            _counter(version, "State version")
        with self._transaction() as connection:
            return self._load_snapshot(connection, session_id, version)

    def get_artifact(self, session_id, reference):
        validate_reference(reference)
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM artifacts WHERE session_id = ? AND artifact_id = ?",
                (session_id, reference["id"])).fetchone()
            return self._checked_bytes(row, reference)

    def artifacts_by_media(self, session_id, media_type):
        """Stored artifact bytes of one media type, in insertion order.

        Side records that outlive their referencing field (a replaced
        summary's distillation evidence, say) stay reachable for accounting
        without widening the document schema.
        """
        with self._transaction() as connection:
            rows = connection.execute(
                "SELECT data FROM artifacts WHERE session_id = ? AND media_type = ?"
                " ORDER BY rowid", (session_id, media_type)).fetchall()
        return [row[0] for row in rows]

    def artifact_index(self, session_id):
        """Every stored blob's identity without its bytes: id, media type,
        digest and length, in insertion order — enough for manifests and
        retention accounting that must not copy content."""
        with self._transaction() as connection:
            rows = connection.execute(
                "SELECT artifact_id, media_type, sha256, byte_length FROM artifacts"
                " WHERE session_id = ? ORDER BY rowid", (session_id,)).fetchall()
        return [{"id": row[0], "media_type": row[1], "sha256": row[2],
                 "byte_length": row[3]} for row in rows]

    def events_after(self, session_id, *, after=0, limit=100):
        """Read a bounded page using this store's per-session event cursor.

        Conversation source sequences are a different namespace. This slice
        retains all events and does not implement retention or task-wide replay.
        """
        _counter(after, "Event cursor")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise InvalidSnapshot("Event page limit must be between 1 and 1000")
        with self._transaction() as connection:
            if not connection.execute("SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)).fetchone():
                raise NotFound("Session does not exist")
            latest = connection.execute("SELECT MAX(sequence) FROM events WHERE session_id = ?",
                                        (session_id,)).fetchone()[0]
            if latest is None:
                raise IntegrityError("Session has no creation event")
            if after > latest:
                raise Conflict("Event cursor is ahead of this session")
            rows = connection.execute(
                "SELECT * FROM events WHERE session_id = ? AND sequence > ? ORDER BY sequence LIMIT ?",
                (session_id, after, limit)).fetchall()
            verified: set[tuple[str, str, str, str, int]] = set()
            return [self._event(connection, row, verified=verified) for row in rows]
