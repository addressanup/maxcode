"""Detached owner for fixed fixture and workspace-preparation processes."""

import argparse
import os
import signal
import sys
import uuid
from pathlib import Path

from harness_state import StateError
from .control import Runtime, child_environment, owner_lock
from .git_workspace import GitInterrupted, Workspaces
from .linux_scope import LinuxScope, ScopeUnavailable
from .processes import ProcessLaunchFailed, ProcessOwner, ProcessStopped, run_process


def supervise(runtime, task_id, *, dedicated_worker=False):
    record = runtime.store.get(task_id)
    with owner_lock(runtime.directory, record["run_id"]) as acquired:
        if not acquired:
            return
        runtime.store.interrupt(task_id)
        owner = "owner-" + uuid.uuid4().hex
        record = runtime.store.claim(task_id, owner, os.getpid())
        if record is None:
            return
        stopping = False

        def shutdown(signum, frame):
            nonlocal stopping
            stopping = True

        process_owner = ProcessOwner(runtime.store, task_id, owner, lambda: stopping)
        old_handlers = {sig: signal.signal(sig, shutdown) for sig in (signal.SIGTERM, signal.SIGINT)}
        preparing = record["workspace"] is not None
        try:
            if record["execution_scope"]["mode"] == "linux_subreaper":
                try:
                    process_owner.scope = LinuxScope(process_owner, dedicated_worker=dedicated_worker)
                except ScopeUnavailable:
                    runtime.store.scope_unavailable(task_id, owner)
                    return
                runtime.store.scope_empty(task_id, owner)
            working_directory = runtime.directory
            if preparing:
                try:
                    working_directory = Workspaces(runtime, process_owner).prepare(task_id, owner)
                except ProcessStopped:
                    raise
                except (StateError, OSError) as exc:
                    current = runtime.store.get(task_id)
                    if current["run_state"] == "stopping" and current["workspace"]["state"] == "requested":
                        runtime.store.cancel_preparation(task_id, owner)
                    else:
                        runtime.store.workspace_failed(task_id, owner, getattr(exc, "code", "workspace_filesystem_failure"),
                                                       str(exc), uncertain=isinstance(exc, GitInterrupted))
                    return
            # Admission checks the durable cancellation decision before every
            # child, including the transition from ready workspace to fixture.
            config = record["config"]
            result = run_process(
                [sys.executable, "-I", str(Path(__file__).with_name("fixture.py")), "--steps", str(config["steps"]),
                 "--interval-ms", str(config["interval_ms"])],
                cwd=working_directory, env=child_environment(),
                timeout=config["steps"] * config["interval_ms"] / 1000 + 5,
                owner=process_owner, purpose="fixture", merge_stderr=True,
                on_start=lambda pid: runtime.store.started(task_id, owner, pid),
                on_output=lambda data: runtime.store.append_output(task_id, owner, data))
            runtime.store.finish(task_id, owner, result.returncode)
        except ProcessStopped as exc:
            if not exc.confirmed:
                runtime.store.interrupt(task_id, exc.reason)
            elif exc.reason == "supervisor_shutdown":
                runtime.store.interrupt(task_id, "supervisor_shutdown_child_stopped")
            elif exc.reason == "cancellation_requested":
                if preparing and runtime.store.get(task_id)["process_pid"] is None:
                    runtime.store.cancel_preparation(task_id, owner)
                else:
                    runtime.store.finish(task_id, owner, exc.returncode)
            else:
                runtime.store.finish(task_id, owner, exc.returncode, failure=exc.reason)
        except ProcessLaunchFailed:
            runtime.store.finish(task_id, owner, None, failure="fixture_launch_failed")
        except Exception:
            # run_process cleans up its live child before propagating failures.
            try:
                runtime.store.interrupt(task_id, "supervisor_failure")
            except Exception:
                pass
            raise
        finally:
            try:
                if process_owner.scope:
                    process_owner.scope.close()
            finally:
                for sig, handler in old_handlers.items():
                    signal.signal(sig, handler)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--task-id", required=True)
    args = parser.parse_args()
    supervise(Runtime(args.state_dir), args.task_id, dedicated_worker=True)


if __name__ == "__main__":
    main()
