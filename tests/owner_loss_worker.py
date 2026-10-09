"""Process-crash injection for F1 qualification, never an application entry point."""

import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path

from harness_runtime.broker import _ProcessBroker
from harness_runtime.control import Runtime
from harness_runtime.supervisor import supervise


directory, task, checkpoint, phase, proof_path = sys.argv[1:]
runtime = Runtime(directory)
store = runtime.store
purpose = "workspace_git" if store.get(task)["workspace"] else "fixture"
launched = []


def crash(before, candidate):
    Path(proof_path).write_text(json.dumps({"checkpoint": checkpoint, "phase": phase,
                                          "before": before, "candidate": candidate,
                                          "launched": launched}))
    # No finally blocks or graceful supervisor/child cleanup may run.
    os._exit(77)


connection = store.database._connection


class CrashConnection:
    def __init__(self, db):
        self.db = db
        self.before = None

    def __getattr__(self, name):
        return getattr(self.db, name)

    def matches(self, row):
        event_row = self.db.execute("SELECT body FROM runtime_events WHERE task_id = ? AND sequence = ?",
                                    (task, row["sequence"])).fetchone()
        event = json.loads(event_row[0])
        if event["type"] != checkpoint:
            return False
        resources = json.loads(row["process_resources"])
        if checkpoint.startswith("process."):
            resource = next(r for r in resources if r["resource_id"] == event["payload"]["resource_id"])
            return resource["purpose"] == purpose and resource["scope"] == "direct_child"
        # Skip the empty-scope observation made before any process admission.
        return checkpoint != "execution_scope.empty" or bool(resources)

    def execute(self, sql, *args):
        candidate = None
        if sql == "COMMIT" and self.before is not None:
            row = store._row(self.db, task)
            if self.matches(row):
                candidate = store._snapshot(row)
                if phase == "before":
                    crash(self.before, candidate)
        result = self.db.execute(sql, *args)
        if sql == "BEGIN IMMEDIATE":
            self.before = store._snapshot(store._row(self.db, task))
        if candidate is not None and phase == "after":
            crash(self.before, candidate)
        return result


@contextmanager
def crash_connection():
    with connection() as db:
        yield CrashConnection(db)


store.database._connection = crash_connection
spawn = _ProcessBroker.spawn
record = _ProcessBroker.record


def tracked_spawn(self, resource_id):
    process = spawn(self, resource_id)
    launched.append({"resource_id": resource_id, "pid": process.pid, "purpose": self._purpose})
    if checkpoint == "spawned" and self._purpose == purpose:
        snapshot = store.get(task)
        crash(snapshot, snapshot)
    return process


def failed_monitor(self, resource_id, state, **fields):
    result = record(self, resource_id, state, **fields)
    if checkpoint == "run.interrupted" and state == "running" and self._purpose == purpose:
        # Exercise the real emergency cleanup and owned interruption path, then
        # crash at the selected interruption commit boundary.
        raise RuntimeError("injected monitor failure")
    return result


_ProcessBroker.spawn = tracked_spawn
_ProcessBroker.record = failed_monitor
supervise(runtime, task, dedicated_worker=True)
raise AssertionError("The requested crash boundary was not reached")
