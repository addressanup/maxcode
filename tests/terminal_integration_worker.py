"""Test-only commit death and finite supervisor gates in private runtime state."""

import base64
import json
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from harness_runtime.cli import main
from harness_runtime.control import Runtime
from harness_runtime.supervisor import supervise
from harness_runtime.terminal_broker import TerminalBroker
from harness_runtime.terminal_state import Terminals


spec = json.loads(sys.argv[1])
proof = Path(spec["proof"])

if spec["mode"] == "input_commit":
    submit = Terminals.submit_input

    def crash_submit(self, *args, **kwargs):
        connect = self.store.database._connection

        class Connection:
            def __init__(self, db):
                self.db = db

            def __getattr__(self, name):
                return getattr(self.db, name)

            def execute(self, sql, *parameters):
                if sql == "COMMIT":
                    receipt = self.db.execute("SELECT receipt FROM runtime_requests WHERE key = ?",
                                              (kwargs["idempotency_key"],)).fetchone()[0]
                    if spec["phase"] == "after":
                        self.db.execute(sql, *parameters)
                    proof.write_text(receipt)
                    os._exit(77)
                return self.db.execute(sql, *parameters)

        @contextmanager
        def connection():
            with connect() as db:
                yield Connection(db)

        self.store.database._connection = connection
        return submit(self, *args, **kwargs)

    Terminals.submit_input = crash_submit
    main(spec["arguments"])
    raise AssertionError("Input commit checkpoint was not reached")

runtime = Runtime(spec["directory"])
task = spec["task"]
gate = Path(spec["gate"])
held = False


def hold():
    global held
    if held:
        return
    held = True
    proof.write_text(json.dumps(runtime.store.get(task)))
    deadline = time.monotonic() + 30
    while not gate.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("Test supervisor gate was not released")
        time.sleep(.01)


if spec["mode"] == "workspace_ready":
    ready = runtime.store.workspace_ready

    def held_ready(*args, **kwargs):
        result = ready(*args, **kwargs)
        hold()
        return result

    runtime.store.workspace_ready = held_ready
elif spec["mode"] == "before_dispatch":
    begin = runtime.store.terminals.begin_input

    def held_begin(*args, **kwargs):
        if not held:
            if not any(r["state"] == "queued" for r in runtime.store.get(task)["terminal"]["inputs"]):
                # A request can arrive after this read. Skip this poll rather
                # than dispatching it through an unguarded second transaction.
                return None
            hold()
        return begin(*args, **kwargs)

    runtime.store.terminals.begin_input = held_begin
elif spec["mode"] == "after_dispatch":
    write = TerminalBroker._write_input

    def held_write(self, data):
        hold()
        return write(self, data)

    TerminalBroker._write_input = held_write
elif spec["mode"] == "observe_write":
    write = TerminalBroker._write_input
    writes = []

    def observed_write(self, data):
        count = write(self, data)
        writes.append({"data_base64": base64.b64encode(data).decode("ascii"), "count": count})
        proof.write_text(json.dumps(writes))
        return count

    TerminalBroker._write_input = observed_write
else:
    raise AssertionError("Unknown test gate")

supervise(runtime, task, dedicated_worker=True)
if not held and spec["mode"] != "observe_write":
    raise AssertionError("Supervisor checkpoint was not reached")
