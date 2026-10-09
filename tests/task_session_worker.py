"""Exit without cleanup at a task/session SQL boundary in a private fixture."""

import os
import sys
from contextlib import contextmanager
from pathlib import Path

from harness_runtime.control import Runtime, owner_lock
from harness_runtime.store import fixture_config


directory, operation, task, statement, phase, proof_path = sys.argv[1:]
runtime = Runtime(directory)
connection = runtime.store.database._connection


class CrashConnection:
    def __init__(self, db):
        self.db = db
        self.writing = False

    def __getattr__(self, name):
        return getattr(self.db, name)

    def execute(self, sql, *args):
        if sql == "BEGIN IMMEDIATE":
            self.writing = True
        matched = self.writing and sql.startswith(statement)
        if matched and phase == "before":
            self.crash()
        result = self.db.execute(sql, *args)
        if matched and phase == "after":
            self.crash()
        return result

    @staticmethod
    def crash():
        Path(proof_path).write_text(statement + ":" + phase)
        os._exit(77)


@contextmanager
def crash_connection():
    with connection() as db:
        yield CrashConnection(db)


runtime.store.database._connection = crash_connection
if operation == "submit":
    runtime.store.submit(fixture_config(steps=1), idempotency_key="original")
elif operation == "claim":
    snapshot = runtime.store.get(task)
    with owner_lock(runtime.directory, snapshot["run_id"]) as lease:
        assert lease
        runtime.store.claim(task, "crashed-owner", os.getpid())
elif operation == "bind":
    runtime.store.bind_session(task, expected_version=runtime.store.get(task)["state_version"],
                               idempotency_key="bind")
else:
    raise AssertionError("Unknown test operation")
raise AssertionError("Requested crash checkpoint was not reached")
