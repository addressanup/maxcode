"""Finite test-only gates around real cleanup CLI and Git child execution."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from harness_runtime import git_workspace
from harness_runtime.cli import main
from harness_runtime.workspace_apply import CleanupApply


def publish(path, value):
    temporary = Path(str(path) + ".tmp")
    temporary.write_text(json.dumps(value))
    temporary.replace(path)


def hold(spec, value):
    publish(spec["proof"], value)
    deadline = time.monotonic() + 30
    while not Path(spec["gate"]).exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("Cleanup integration gate was not released")
        time.sleep(.01)


spec = json.loads(sys.argv[1])
if spec["mode"] == "git_child":
    # The ordinary bounded runner launches this finite forwarding child with
    # close_fds. It owns no SQLite transaction or run-lock descriptor. Its real
    # Git command can finish after the cleanup CLI has died; no PID is signaled.
    result = {"returncode": None}
    try:
        hold(spec, {"parent_pid": os.getppid(), "command": sys.argv[2:]})
        completed = subprocess.run(sys.argv[2:], stdin=subprocess.DEVNULL,
                                   capture_output=True, timeout=30)
        result = {"returncode": completed.returncode,
                  "stdout": completed.stdout.decode("utf-8", "replace"),
                  "stderr": completed.stderr.decode("utf-8", "replace")}
    finally:
        publish(spec["done"], result)
    raise SystemExit(completed.returncode)

effect = CleanupApply._effect


def observed_effect(self, preview, lease, snapshot, *arguments):
    with Path(spec["effects"]).open("a") as stream:
        stream.write(" ".join(arguments[:2]) + "\n")
    return effect(self, preview, lease, snapshot, *arguments)


CleanupApply._effect = observed_effect
if spec["mode"] == "inflight_remove":
    run = git_workspace.run_process

    def delayed_remove(command, **kwargs):
        if command[-3:-1] == ["worktree", "remove"]:
            child_spec = dict(spec, mode="git_child")
            command = [sys.executable, str(Path(__file__).resolve()), json.dumps(child_spec), *command]
        return run(command, **kwargs)

    git_workspace.run_process = delayed_remove
elif spec["mode"] == "intent":
    execute = CleanupApply._execute

    def held_execute(self, preview, lease, admitted, report):
        hold(spec, admitted)
        return execute(self, preview, lease, admitted, report)

    CleanupApply._execute = held_execute
elif spec["mode"] == "ack":
    apply = CleanupApply.apply

    def held_ack(self, *args):
        result = apply(self, *args)
        hold(spec, result)
        return result

    CleanupApply.apply = held_ack
else:
    raise AssertionError("Unknown cleanup integration mode")

raise SystemExit(main(["--state-dir", spec["directory"], "workspace", "cleanup",
                       spec["task"], "--apply", spec["plan"]]))
