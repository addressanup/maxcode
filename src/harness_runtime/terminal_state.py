"""Bounded diagnostic terminal records in the task owner's transaction domain.

Records never authorize I/O by themselves. The live broker must also hold the
original run lease, owner generation, process and master terminal handles.
"""

import base64
import binascii
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

from harness_state import Conflict, InvalidSnapshot, StateError
from harness_state.validation import canonical_json


class TerminalUnavailable(StateError):
    code = "terminal_unavailable"


def capability():
    if sys.platform not in ("linux", "darwin") or not hasattr(os, "openpty"):
        return {"available": False, "reason_code": "terminal_unavailable",
                "message": "Diagnostic PTYs require native Linux or macOS"}
    try:
        master, slave = os.openpty()
    except OSError:
        return {"available": False, "reason_code": "terminal_unavailable",
                "message": "Native PTY allocation is unavailable"}
    os.close(slave)
    os.close(master)
    return {"available": True, "reason_code": None,
            "message": "Native PTY allocation available; controlling-terminal setup is checked at launch"}


def require_available():
    report = capability()
    if not report["available"]:
        raise TerminalUnavailable(report["message"])


def terminal_config(lifetime_seconds=30, output_limit=65536):
    if type(lifetime_seconds) is not int or not 1 <= lifetime_seconds <= 60:
        raise InvalidSnapshot("Terminal lifetime must be an integer from 1 to 60 seconds")
    if type(output_limit) is not int or not 1 <= output_limit <= 1048576:
        raise InvalidSnapshot("Output limit must be an integer from 1 to 1048576 bytes")
    return {"fixture": "terminal", "lifetime_seconds": lifetime_seconds, "output_limit": output_limit}


def decode_input(encoded):
    if type(encoded) is not str or len(encoded) > 5464:
        raise InvalidSnapshot("Terminal input requires canonical base64 for 1–4096 bytes")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise InvalidSnapshot("Invalid terminal input base64") from exc
    if not 1 <= len(data) <= 4096 or base64.b64encode(data).decode("ascii") != encoded:
        raise InvalidSnapshot("Terminal input requires canonical base64 for 1–4096 bytes")
    return data


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def new_terminal():
    return {"terminal_id": "terminal-" + uuid.uuid4().hex, "state": "pending",
            "process_resource_id": None, "eof": False, "reason_code": None, "inputs": []}


def settle_terminal(terminal, state, reason):
    """Called in the same transaction as cancellation/termination/reconciliation."""
    for request in terminal["inputs"]:
        if request["state"] == "queued":
            request.update(state="rejected", accepted_bytes=0, reason_code=reason, updated_at=_now())
        elif request["state"] == "dispatching" and state != "stopping":
            request.update(state="unknown", accepted_bytes=None, reason_code=reason, updated_at=_now())
    if state != "stopping":
        terminal.update(state="unknown" if state == "interrupted" else "closed", reason_code=reason)
    return canonical_json(terminal)


class Terminals:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def _terminal(row):
        if row["terminal"] is None:
            raise Conflict("This run has no terminal")
        return json.loads(row["terminal"])

    def _write(self, db, task_id, terminal, kind, input_id=None):
        db.execute("UPDATE runtime_tasks SET terminal = ?, version = version + 1 WHERE task_id = ?",
                   (canonical_json(terminal), task_id))
        self.store._event(db, task_id, kind, terminal_id=terminal["terminal_id"], input_id=input_id)

    def submit_input(self, task_id, encoded, *, run_id, terminal_id, expected_generation, idempotency_key):
        data = decode_input(encoded)
        if type(expected_generation) is not int or not 1 <= expected_generation <= 2**53 - 1:
            raise InvalidSnapshot("Input requires a positive owner generation")
        request = {"operation": "terminal_input", "task_id": task_id, "run_id": run_id,
                   "terminal_id": terminal_id, "owner_generation": expected_generation,
                   "origin": "user", "data_base64": encoded}
        with self.store.database._transaction(write=True) as db:
            digest, old = self.store._request(db, idempotency_key, request)
            if old is not None:
                return old
            row = self.store._row(db, task_id)
            terminal = self._terminal(row)
            if (row["run_id"] != run_id or terminal["terminal_id"] != terminal_id or
                    row["owner_generation"] != expected_generation or row["state"] != "running" or
                    terminal["state"] != "open" or terminal["eof"]):
                raise Conflict("Input requires the matching live terminal generation")
            history = terminal["inputs"]
            pending = [item for item in history if item["state"] in ("queued", "dispatching")]
            if (len(history) >= 64 or sum(item["byte_length"] for item in history) + len(data) > 65536 or
                    len(pending) >= 16 or sum(item["byte_length"] for item in pending) + len(data) > 32768):
                raise Conflict("Terminal input capacity is exhausted")
            now = _now()
            operation = "control-" + uuid.uuid4().hex
            history.append({"operation_id": operation, "origin": "user", "data_base64": encoded,
                            "byte_length": len(data), "owner_generation": expected_generation,
                            "state": "queued", "accepted_bytes": 0, "reason_code": None,
                            "created_at": now, "updated_at": now,
                            "expires_at": (datetime.fromisoformat(now.replace("Z", "+00:00")) +
                                           timedelta(seconds=5)).isoformat(timespec="microseconds").replace("+00:00", "Z")})
            self._write(db, task_id, terminal, "terminal.input_queued", operation)
            receipt = {"operation_id": operation, "snapshot": self.store._snapshot(self.store._row(db, task_id))}
            db.execute("INSERT INTO runtime_requests VALUES (?, ?, ?)",
                       (idempotency_key, digest, canonical_json(receipt)))
            return receipt

    def begin_input(self, task_id, owner, *, expected_generation):
        with self.store.database._transaction(write=True) as db:
            row = self.store._owned(db, task_id, owner, expected_generation=expected_generation)
            terminal = self._terminal(row)
            if row["state"] != "running" or terminal["state"] != "open" or terminal["eof"]:
                return None
            if any(item["state"] == "dispatching" for item in terminal["inputs"]):
                raise Conflict("An earlier input write has no recorded outcome; replay is forbidden")
            request = next((item for item in terminal["inputs"] if item["state"] == "queued"), None)
            if request is None:
                return None
            if request["owner_generation"] != expected_generation:
                raise Conflict("Queued input belongs to another generation")
            now = _now()
            expired = request["expires_at"] <= now
            request.update(state="rejected" if expired else "dispatching", updated_at=now,
                           accepted_bytes=0 if expired else None,
                           reason_code="input_deadline_exceeded" if expired else None)
            self._write(db, task_id, terminal, "terminal.input_" + request["state"], request["operation_id"])
            return None if expired else request

    def finish_input(self, task_id, owner, operation_id, accepted_bytes, *, reason=None, expected_generation):
        with self.store.database._transaction(write=True) as db:
            row = self.store._owned(db, task_id, owner, expected_generation=expected_generation)
            terminal = self._terminal(row)
            request = next((item for item in terminal["inputs"] if item["operation_id"] == operation_id), None)
            if request is None or request["state"] != "dispatching":
                raise Conflict("No matching admitted input write")
            if accepted_bytes is not None and (type(accepted_bytes) is not int or
                                              not 0 <= accepted_bytes <= request["byte_length"]):
                raise InvalidSnapshot("Input write count is outside the request")
            state = ("unknown" if accepted_bytes is None else "rejected" if accepted_bytes == 0 else
                     "written" if accepted_bytes == request["byte_length"] else "partial")
            request.update(state=state, accepted_bytes=accepted_bytes, reason_code=reason, updated_at=_now())
            self._write(db, task_id, terminal, "terminal.input_" + state, operation_id)

    def eof(self, task_id, owner, *, expected_generation):
        with self.store.database._transaction(write=True) as db:
            row = self.store._owned(db, task_id, owner, expected_generation=expected_generation)
            terminal = self._terminal(row)
            if not terminal["eof"]:
                terminal["eof"] = True
                self._write(db, task_id, terminal, "terminal.eof")

    def output_after(self, task_id, cursor, limit=65536):
        if type(limit) is not int or not 1 <= limit <= 65536:
            raise InvalidSnapshot("Output page size must be from 1 to 65536")
        with self.store.database._transaction() as db:
            row = self.store._row(db, task_id)
            terminal = self._terminal(row)
            if (type(cursor) is not dict or set(cursor) != {"stream", "task_id", "terminal_id", "offset"} or
                    cursor["stream"] != "terminal_output" or cursor["task_id"] != task_id or
                    cursor["terminal_id"] != terminal["terminal_id"] or type(cursor["offset"]) is not int or
                    not 0 <= cursor["offset"] <= 2**53 - 1):
                raise InvalidSnapshot("Cursor namespace or terminal identity does not match")
            offset = cursor["offset"]
            retained, observed = len(row["output"]), row["output_total"]
            if offset > observed:
                raise Conflict("Terminal cursor is ahead of observed output")
            data = row["output"][offset:offset + limit]
            end = offset + len(data)
            gaps = []
            if end >= retained and end < observed:
                gaps.append({"start": end, "end": observed})
                end = observed
            return {"encoding": "base64", "data": base64.b64encode(data).decode("ascii"),
                    "cursor": dict(cursor, offset=end), "has_more": end < observed,
                    "retained_bytes": retained, "observed_bytes": observed,
                    "truncated": observed > retained, "gaps": gaps}
