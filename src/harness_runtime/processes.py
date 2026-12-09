"""Owned processes with durable launch intent and bounded cancellation.

Live Popen objects authorize root signals; the Linux scope uses retained pidfds
for adopted children. Records never reconstruct ownership. A root exit alone
does not prove that descendants stopped.
"""

import hashlib
import json
import os
import selectors
import signal
import subprocess
import time
from dataclasses import dataclass
from typing import IO, cast

from harness_state import Conflict, StateError
from .linux_scope import ScopeUncertain

POLL_SECONDS = 0.05
TERM_GRACE_SECONDS = 0.5
KILL_GRACE_SECONDS = 2.0


class ProcessStopped(StateError):
    code = "process_stopped"

    def __init__(self, reason, *, confirmed=True, returncode=None):
        super().__init__("Process execution stopped: " + reason)
        self.reason = reason
        self.confirmed = confirmed
        self.returncode = returncode


class ProcessLaunchFailed(StateError):
    code = "process_launch_failed"


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: bytes
    stderr: bytes


class ProcessOwner:
    """Supervisor-local binding, valid only while its run ownership lock is held."""

    def __init__(self, store, task_id, owner, shutdown_requested, *, lease=None, generation=None):
        self.store, self.task_id, self.owner = store, task_id, owner
        self.generation = generation if generation is not None else store.get(task_id)["owner_generation"]
        self.lease = lease
        self.shutdown_requested = shutdown_requested
        self.scope = None

    def stop_reason(self):
        if self.shutdown_requested():
            return "supervisor_shutdown"
        if self.store.get(self.task_id)["run_state"] == "stopping":
            return "cancellation_requested"
        return None

    def admit(self, purpose, argv, cwd, *, expected_generation=None):
        reason = self.stop_reason()
        if reason:
            raise ProcessStopped(reason)
        if self.scope:
            self.scope.begin()
        digest = hashlib.sha256(json.dumps({"argv": argv, "cwd": str(cwd)},
                                          sort_keys=True, ensure_ascii=True).encode("utf-8")).hexdigest()
        try:
            resource_id = self.store.process_admit(
                self.task_id, self.owner, purpose, digest,
                expected_generation=self.generation if expected_generation is None else expected_generation)
            if self.scope:
                self.scope.bind(resource_id)
            return resource_id
        except Conflict:
            # Cancellation and admission compete in the same store transaction.
            reason = self.stop_reason()
            if reason:
                raise ProcessStopped(reason)
            raise

    def update(self, resource_id, state, **fields):
        self.store.process_update(self.task_id, self.owner, resource_id, state,
                                  expected_generation=self.generation, **fields)


def signal_child(process, sig):
    # Poll/reap first: an already exited child no longer authorizes a group signal.
    if process.poll() is None:
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):
            # The wait/poll outcome decides confirmation, not successful signalling.
            pass


def run_process(argv, *, cwd, env, timeout, output_limit=None, owner=None,
                purpose="workspace_git", on_start=None, on_output=None, on_stderr=None,
                merge_stderr=False, broker=None):
    """Internal fixed-command runner; never exposed as an arbitrary-command CLI.

    A finite read cap applies to collected output. Streaming output goes to its
    caller's bounded spool. Stops keep draining output during TERM/KILL cleanup.
    """
    resource_id = (broker.admit(purpose, argv, cwd) if broker else
                   owner.admit(purpose, argv, cwd) if owner else None)
    process = None
    pipes: dict[IO[bytes], bytearray] = {}
    settled = False

    def record(state, **fields):
        if broker:
            broker.record(resource_id, state, **fields)
        elif owner:
            owner.update(resource_id, state, **fields)

    def current_stop_reason():
        return broker.stop_reason() if broker else owner.stop_reason() if owner else None

    def stop_child(sig, *, emergency=False):
        if broker:
            broker.signal(resource_id, sig, emergency=emergency)
        else:
            signal_child(process, sig)

    scope = owner.scope if owner else None

    def record_empty_scope():
        if scope:
            scope.confirm_empty()

    try:
        reason = current_stop_reason()
        if reason:
            record("not_started", reason=reason)
            record_empty_scope()
            settled = True
            raise ProcessStopped(reason)
        try:
            if broker:
                process = broker.spawn(resource_id)
            else:
                process = subprocess.Popen(argv, cwd=str(cwd), env=env,
                                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                           stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
                                           start_new_session=True, close_fds=True)
        except OSError as exc:
            record("not_started", reason="process_launch_failed")
            record_empty_scope()
            settled = True
            raise ProcessLaunchFailed("Unable to start the owned process") from exc
        # stdout is always PIPE for this runner.
        stdout = cast(IO[bytes], process.stdout)
        pipes = {stdout: bytearray()}
        if process.stderr is not None:
            pipes[process.stderr] = bytearray()
        record("running", pid=process.pid)
        if on_start:
            on_start(process.pid)
        deadline = time.monotonic() + timeout
        stop_reason = None
        term_at = kill_at = None
        reaped_at = None
        collected = 0
        scope_drained = scope is None
        with selectors.DefaultSelector() as selector:
            for pipe in pipes:
                os.set_blocking(pipe.fileno(), False)
                selector.register(pipe, selectors.EVENT_READ)
            while True:
                now = time.monotonic()
                code = process.poll()
                if code is not None and reaped_at is None:
                    reaped_at = now
                if broker:
                    broker.poll_io()
                if stop_reason is None:
                    stop_reason = current_stop_reason()
                    if stop_reason is None and code is None and now >= deadline:
                        stop_reason = "process_deadline_exceeded"
                if stop_reason and term_at is None:
                    record("stopping", reason=stop_reason)
                    stop_child(signal.SIGTERM)
                    # Persistence time before the signal is not TERM grace.
                    term_at = time.monotonic()
                if term_at is not None and kill_at is None and now - term_at >= TERM_GRACE_SECONDS:
                    stop_child(signal.SIGKILL)
                    kill_at = time.monotonic()
                for key, _ in selector.select(POLL_SECONDS):
                    data = broker.read_output(key.fd, 65536) if broker else os.read(key.fd, 65536)
                    if not data:
                        selector.unregister(key.fileobj)
                    elif key.fileobj is process.stderr and on_stderr:
                        on_stderr(data)
                    elif on_output:
                        on_output(data)
                    else:
                        remaining = len(data) if output_limit is None else max(0, output_limit - collected)
                        kept = data[:remaining]
                        pipes[cast(IO[bytes], key.fileobj)].extend(kept)
                        collected += len(kept)
                        if len(kept) < len(data) and stop_reason is None:
                            stop_reason = "process_output_limit_exceeded"
                code = process.poll()
                if code is not None and reaped_at is None:
                    reaped_at = time.monotonic()
                if code is not None and broker:
                    stop_reason = stop_reason or broker.exit_reason()
                if code is not None and scope is not None and not scope_drained:
                    try:
                        scope_drained = scope.step(resource_id)
                    except (OSError, ScopeUncertain) as exc:
                        raise ProcessStopped("descendant_cleanup_unconfirmed", confirmed=False,
                                             returncode=code) from exc
                if code is not None and scope_drained and not selector.get_map():
                    record("exited", pid=process.pid, exit_code=code, reason=stop_reason)
                    record_empty_scope()
                    settled = True
                    if stop_reason:
                        raise ProcessStopped(stop_reason, returncode=code)
                    return ProcessResult(code, bytes(pipes[stdout]),
                                         bytes(pipes[process.stderr]) if process.stderr is not None else b"")
                if code is None and kill_at is not None and now - kill_at >= KILL_GRACE_SECONDS:
                    record("unknown", reason="process_termination_unconfirmed")
                    raise ProcessStopped("process_termination_unconfirmed", confirmed=False)
                if (code is not None and reaped_at is not None and scope_drained and selector.get_map() and
                        time.monotonic() - reaped_at >= TERM_GRACE_SECONDS + KILL_GRACE_SECONDS):
                    # Child exit and pipe closure are separate evidence. An open
                    # pipe after exit may belong to an untracked descendant.
                    record("exited", pid=process.pid, exit_code=code, reason=stop_reason)
                    record_empty_scope()
                    settled = True
                    raise ProcessStopped("process_termination_unconfirmed", confirmed=False, returncode=code)
    except BaseException as exc:
        if process is not None and (not settled or (scope and scope.children)):
            # Storage/consumer failures still require best-effort owned cleanup.
            stop_child(signal.SIGKILL, emergency=True)
            try:
                code = process.wait(timeout=KILL_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                code = None
            if scope and (code is not None or scope.children):
                scope.emergency_cleanup(resource_id)
            try:
                if code is None:
                    record("unknown", reason="process_termination_unconfirmed")
                else:
                    reason = (exc.reason if isinstance(exc, ProcessStopped) else "process_monitor_failure")
                    record("exited", pid=process.pid, exit_code=code, reason=reason)
            except Exception:
                # Durable launch intent remains for conservative reconciliation.
                pass
        raise
    finally:
        for pipe in pipes:
            pipe.close()
