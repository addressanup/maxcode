"""Abrupt PTY owner death at real commit/dispatch boundaries in disposable state."""

import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path

from harness_runtime.control import Runtime
from harness_runtime.supervisor import supervise
from harness_runtime.terminal_broker import TerminalBroker


directory, task, checkpoint, phase, proof_file = sys.argv[1:6]
if sys.argv[6:] == ["tree"]:
    TerminalBroker._fixture_path = Path(__file__).with_name("terminal_tree.py")
runtime = Runtime(directory)
store = runtime.store
writes = []


def crash(before, candidate):
    Path(proof_file).write_text(json.dumps({"before": before, "candidate": candidate, "writes": writes}))
    os._exit(77)


connect = store.database._connection


class Connection:
    def __init__(self, db):
        self.db = db
        self.before = None

    def __getattr__(self, key):
        return getattr(self.db, key)

    def execute(self, sql, *args):
        candidate = None
        if sql == "COMMIT" and self.before is not None:
            row = store._row(self.db, task)
            event = self.db.execute("SELECT body FROM runtime_events WHERE task_id = ? AND sequence = ?",
                                    (task, row["sequence"])).fetchone()
            if event is not None and json.loads(event[0])["type"] == checkpoint:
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
def connection():
    with connect() as db:
        yield Connection(db)


store.database._connection = connection
spawn = TerminalBroker.spawn
write = TerminalBroker._write_input


def tracked_spawn(self, resource):
    child = spawn(self, resource)
    if checkpoint == "spawned":
        state = store.get(task)
        crash(state, state)
    return child


def tracked_write(self, data):
    if checkpoint == "write" and phase == "before":
        state = store.get(task)
        crash(state, state)
    count = write(self, data)
    writes.append(count)
    if checkpoint == "write" and phase == "after":
        state = store.get(task)
        crash(state, state)
    return count


TerminalBroker.spawn = tracked_spawn
TerminalBroker._write_input = tracked_write
supervise(runtime, task, dedicated_worker=True)
if checkpoint != "none":
    raise AssertionError("The terminal crash checkpoint was not reached")
