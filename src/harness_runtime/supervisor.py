"""Detached owner for fixed fixture and workspace-preparation processes."""

import argparse
import os
import signal
import uuid
from pathlib import Path

from harness_state import StateError
from .broker import CounterBroker, XcodeBroker
from .control import Runtime, owner_lock
from .git_workspace import GitInterrupted, Workspaces
from .linux_scope import LinuxScope, ScopeUnavailable
from .processes import ProcessLaunchFailed, ProcessOwner, ProcessStopped
from .terminal_broker import TerminalBroker


def supervise(runtime, task_id, *, dedicated_worker=False, base_url=None,
              credential_root=None):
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

        process_owner = ProcessOwner(runtime.store, task_id, owner, lambda: stopping,
                                     lease=acquired, generation=record["owner_generation"])
        old_handlers = {sig: signal.signal(sig, shutdown) for sig in (signal.SIGTERM, signal.SIGINT)}
        workspace = record["workspace"]
        try:
            # Workspace preparation also spawns owned Git processes. Establish
            # the requested descendant scope before admitting the first child.
            if record["execution_scope"]["mode"] == "linux_subreaper":
                try:
                    process_owner.scope = LinuxScope(process_owner, dedicated_worker=dedicated_worker)
                except ScopeUnavailable:
                    runtime.store.scope_unavailable(task_id, owner, expected_generation=record["owner_generation"])
                    return
                process_owner.scope.confirm_empty()
            working_directory = runtime.directory
            if workspace is not None:
                if workspace["state"] == "ready":
                    # A resumed attempt reuses the bound checkout; preparing
                    # again would collide with the occupied destination.
                    working_directory = Path(workspace["plan"]["path"])
                else:
                    try:
                        working_directory = Workspaces(runtime, process_owner).prepare(task_id, owner)
                    except ProcessStopped:
                        raise
                    except (StateError, OSError) as exc:
                        current = runtime.store.get(task_id)
                        if current["run_state"] == "stopping" and current["workspace"]["state"] == "requested":
                            runtime.store.cancel_preparation(task_id, owner, expected_generation=record["owner_generation"])
                        else:
                            runtime.store.workspace_failed(task_id, owner, getattr(exc, "code", "workspace_filesystem_failure"),
                                                           str(exc), uncertain=isinstance(exc, GitInterrupted),
                                                           expected_generation=record["owner_generation"])
                        return
            if record["config"]["fixture"] == "agent":
                # Agent runs own a canonical session, not a child process:
                # no scope or fixture broker applies. A bound workspace pins
                # the session's declared roots inside the prepared checkout.
                from .agent_run import run_agent
                run_agent(runtime, record, owner, record["owner_generation"],
                          lambda: stopping, base_url=base_url,
                          credential_root=credential_root,
                          workspace=working_directory if workspace is not None else None)
                return
            # Admission checks the durable cancellation decision before every
            # child, including the transition from ready workspace to fixture.
            if record["config"]["fixture"] == "terminal":
                result = TerminalBroker(process_owner, acquired).run_terminal(working_directory)
            elif record["config"]["fixture"] in ("claude", "codex"):
                from .claude_adapter import ClaudeBroker
                from .codex_adapter import CodexBroker
                if record["config"]["fixture"] == "codex":
                    result, verdict = CodexBroker(process_owner, acquired).run_codex(working_directory)
                else:
                    result, verdict = ClaudeBroker(process_owner, acquired).run_claude(working_directory)
                failure = None
                if verdict.get("parse") != "ok":
                    failure = "external_result_unreadable"
                elif verdict.get("is_error") or result.returncode != 0:
                    failure = "external_agent_error"
                runtime.store.finish(task_id, owner, result.returncode,
                                     failure=failure,
                                     success_reason="external_agent_completed",
                                     expected_generation=record["owner_generation"])
                return
            elif record["config"]["fixture"] == "xcode":
                result = XcodeBroker(process_owner, acquired).run_xcode(working_directory)
            else:
                result = CounterBroker(process_owner, acquired).run_counter(working_directory)
            runtime.store.finish(task_id, owner, result.returncode, expected_generation=record["owner_generation"])
        except ProcessStopped as exc:
            if not exc.confirmed:
                runtime.store.interrupt_owned(task_id, owner, exc.reason,
                                              expected_generation=record["owner_generation"])
            elif exc.reason == "supervisor_shutdown":
                runtime.store.interrupt_owned(task_id, owner, "supervisor_shutdown_child_stopped",
                                              expected_generation=record["owner_generation"])
            elif exc.reason == "cancellation_requested":
                if workspace is not None and runtime.store.get(task_id)["process_pid"] is None:
                    runtime.store.cancel_preparation(task_id, owner, expected_generation=record["owner_generation"])
                else:
                    runtime.store.finish(task_id, owner, exc.returncode, expected_generation=record["owner_generation"])
            else:
                runtime.store.finish(task_id, owner, exc.returncode, failure=exc.reason,
                                     expected_generation=record["owner_generation"])
        except ProcessLaunchFailed:
            runtime.store.finish(task_id, owner, None, failure="fixture_launch_failed",
                                 expected_generation=record["owner_generation"])
        except Exception:
            # run_process cleans up its live child before propagating failures.
            try:
                runtime.store.interrupt_owned(task_id, owner, "supervisor_failure",
                                              expected_generation=record["owner_generation"])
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
