"""Dedicated fault-injection worker; not an application command surface."""

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from contextlib import contextmanager

from harness_state import StateError, StorageError
from harness_runtime import broker, git_workspace, linux_scope, processes
from harness_runtime.control import Runtime
from harness_runtime.supervisor import supervise


directory, task, scenario, fault = sys.argv[1:]
runtime = Runtime(directory)
directory = Path(directory) / task
popen = subprocess.Popen
inventory = linux_scope._children
lifetime = "0.8" if fault in ("deny_signal", "empty_inventory", "crash", "crash_before_adopt",
                            "adoption_limit", "lease_after_adopt") else "15"
if fault == "deny_graceful":
    lifetime = "8"
if scenario.startswith("git_") and fault == "deny_signal":
    lifetime = "2"
signals = []
descriptors = []
emergencies = []
drain_started = None
scope_signal = linux_scope.LinuxScope._signal
emergency = linux_scope.LinuxScope.emergency_cleanup
close = linux_scope.LinuxScope.close


def traced_signal(self, child, sig, **kwargs):
    result = scope_signal(self, child, sig, **kwargs)
    signals.append([child.pid, int(sig), time.monotonic()])
    if not kwargs.get("emergency", False):
        descriptors.append(self.describe(child.resource_id))
    return result


def traced_emergency(self, origin):
    emergencies.append(time.monotonic())
    return emergency(self, origin)


def traced_close(self):
    global drain_started
    drain_started = self.drain_started
    return close(self)


linux_scope.LinuxScope._signal = traced_signal
linux_scope.LinuxScope.emergency_cleanup = traced_emergency
linux_scope.LinuxScope.close = traced_close


def launch(argv, **kwargs):
    if ((len(argv) > 2 and argv[2].endswith("fixture.py")) or
            (scenario.startswith("git_") and "--version" in argv)):
        argv = [sys.executable, "-I", str(Path(__file__).with_name("scope_tree.py")),
                scenario.removeprefix("git_"), str(directory), lifetime]
    return popen(argv, **kwargs)


processes.subprocess.Popen = launch
adopt = runtime.store.process_adopt


def adopted(*args, **kwargs):
    global fault
    if fault == "crash_before_adopt":
        os._exit(74)
    if fault in ("persist", "persist_once"):
        if fault == "persist_once":
            fault = "none"
        raise StorageError("Injected descendant persistence failure")
    result = adopt(*args, **kwargs)
    if fault == "generation_after_adopt":
        advance_generation()
    elif fault == "owner_after_adopt":
        runtime.store.interrupt(task)
    if fault == "crash":
        os._exit(74)
    if fault == "hold_after_adopt":
        deadline = time.monotonic() + 10
        while not (directory / "continue").exists() and time.monotonic() < deadline:
            time.sleep(0.005)
    return result


runtime.store.process_adopt = adopted


def advance_generation():
    with runtime.store.database._transaction(write=True) as db:
        db.execute("UPDATE runtime_tasks SET owner_generation = owner_generation + 1 WHERE task_id = ?", (task,))


if fault == "lease_after_adopt":
    scope_adopt = linux_scope.LinuxScope._adopt

    def expire_after_adopt(self, *args):
        result = scope_adopt(self, *args)
        self._lease._active = False
        return result

    linux_scope.LinuxScope._adopt = expire_after_adopt
elif fault in ("initial_scope_generation", "empty_scope_generation"):
    scope_empty = runtime.store.scope_empty

    def change_before_empty(*args, **kwargs):
        if fault == "initial_scope_generation" or runtime.store.get(task)["process_resources"]:
            advance_generation()
        return scope_empty(*args, **kwargs)

    runtime.store.scope_empty = change_before_empty

if fault in ("deny_signal", "deny_graceful"):
    send = signal.pidfd_send_signal

    def denied(fd, sig):
        if sig:
            raise PermissionError("Injected signal denial")
        return send(fd, sig)

    signal.pidfd_send_signal = denied
    if fault == "deny_signal":
        linux_scope.TERM_SECONDS = 0.01
        linux_scope.DRAIN_SECONDS = 0.05
elif fault == "discovery":
    failed = False

    def broken_inventory():
        global failed
        if not failed and (directory / "root-ready").exists():
            failed = True
            raise OSError("Injected inventory failure")
        return inventory()

    linux_scope._children = broken_inventory
elif fault == "empty_inventory":
    linux_scope._children = lambda: set()
    linux_scope.DRAIN_SECONDS = 0.05
elif fault == "unavailable":
    def unavailable(*args):
        raise OSError("Injected missing prctl")

    linux_scope._prctl = unavailable
elif fault == "adoption_limit":
    linux_scope.MAX_DESCENDANTS = 1
elif fault == "exit_record":
    update = runtime.store.process_update

    def failed_exit(task, owner, resource_id, state, **fields):
        resource = next(r for r in runtime.store.get(task)["process_resources"] if r["resource_id"] == resource_id)
        if state == "exited" and resource["scope"] == "adopted_child":
            raise StorageError("Injected descendant exit recording failure")
        return update(task, owner, resource_id, state, **fields)

    runtime.store.process_update = failed_exit
elif fault == "ignore_sigchld":
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
elif fault == "deadline":
    run = broker.run_process

    def short_deadline(*args, **kwargs):
        kwargs["timeout"] = 0.3
        return run(*args, **kwargs)

    broker.run_process = short_deadline
    git_workspace.GIT_TIMEOUT = 0.3
    if scenario.startswith("git_"):
        def prepare(self, task, owner):
            # Workspaces.__init__ already ran Git's version probe with the scope.
            return directory

        git_workspace.Workspaces.prepare = prepare
elif fault in ("scope_empty_commit", "finish_commit"):
    connection = runtime.store.database._connection
    failed_commit = False

    class CommitFault:
        def __init__(self, db):
            self.db = db

        def __getattr__(self, name):
            return getattr(self.db, name)

        def execute(self, sql, *args):
            global failed_commit
            if sql == "COMMIT" and not failed_commit:
                row = self.db.execute("SELECT state, execution_scope, process_resources FROM runtime_tasks WHERE task_id = ?",
                                      (task,)).fetchone()
                ready = (row[0] == "finished" if fault == "finish_commit" else
                         json.loads(row[1])["state"] == "empty" and bool(json.loads(row[2])))
                if ready:
                    failed_commit = True
                    raise sqlite3.OperationalError("Injected commit failure")
            return self.db.execute(sql, *args)

    @contextmanager
    def faulty_connection():
        with connection() as db:
            yield CommitFault(db)

    runtime.store.database._connection = faulty_connection


def live_members():
    members = [json.loads(path.read_text()) for path in directory.glob("child-*.json")]
    live = []
    for member in members:
        try:
            fields = Path("/proc/%s/stat" % member["pid"]).read_text().rsplit(")", 1)[1].split()
        except FileNotFoundError:
            continue
        if fields[19] == member["start"] and fields[0] != "Z":
            live.append(member["pid"])
    return len(members), live

failure = None
try:
    supervise(runtime, task, dedicated_worker=True)
except StateError as exc:
    failure = exc.code
finally:
    # Observe before test-only cleanup; an empty set is real child-lifetime
    # evidence, not just a parent-exit assertion or a list of stored PIDs.
    member_count, alive = live_members()
    (directory / "worker-proof.json").write_text(json.dumps({"children_after_supervise": sorted(inventory()),
                                                            "kernel_has_no_children": linux_scope._no_children(),
                                                            "member_count": member_count, "live_members": alive,
                                                            "signals": signals, "emergencies": emergencies,
                                                            "descriptors": descriptors,
                                                            "drain_started": drain_started,
                                                            "snapshot_after_supervise": runtime.store.get(task),
                                                            "failure": failure}))
    # Fault cases can deliberately leave uncertain finite children. The test
    # worker still owns these actual children and waits, without PID signalling.
    while True:
        try:
            os.waitpid(-1, 0)
        except ChildProcessError:
            break
