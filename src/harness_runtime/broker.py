"""Diagnostic process handles; no PID recovery or public command execution.

The trusted supervisor holds a RunLease for this broker's entire lifetime.
Records describe ownership; only this process's retained Popen authorizes control.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Optional

from harness_state import Conflict, StorageError
from .control import child_environment
from .linux_limits import SCOPE_TIMEOUT_SECONDS, LimitGate, LimitUnavailable
from .processes import ProcessStopped, run_process, signal_child
from .sandbox import SandboxUnavailable, policy_for, wrap
from .store import ACTIVE
from .systemd_units import SupervisorUnitsUnavailable
from .xcode import capability as xcode_capability


@dataclass(frozen=True)
class ProcessBinding:
    task_id: str
    run_id: str
    owner_token: str
    owner_generation: int
    resource_id: str
    execution_scope: str
    recovery_class: str = "retained_by_owner"
    owner_loss: str = "not_recoverable"


class _ProcessBroker:
    """Shared live-handle lifecycle for one trusted diagnostic command attempt."""

    _purpose: str

    def __init__(self, owner, lease):
        self._owner = owner
        self._lease = lease
        self._token = owner.owner
        snapshot = owner.store.get(owner.task_id)
        self._run_id = snapshot["run_id"]
        # A later command cannot refresh a stale owner's generation.
        self._generation = owner.generation
        self._scope = snapshot["execution_scope"]["mode"]
        self._limits = snapshot.get("resource_limits")
        self._sandbox = snapshot.get("sandbox")
        self._run_tmp: Optional[Path] = None
        self._gate: Optional[LimitGate] = None
        self._binding: Optional[ProcessBinding] = None
        self._process: Optional[subprocess.Popen[bytes]] = None
        self._argv: tuple[str, ...] = ()
        self._cwd: Optional[Path] = None
        self._environment: dict[str, str] = {}
        self._merge_stderr = False
        self._used = False
        self._closed = False
        self._require_owner()

    def _require_lease(self):
        if (self._closed or self._lease is None or not self._lease.active or
                self._lease.run_id != self._run_id or
                self._lease.directory != self._owner.store.database.path.parent):
            raise Conflict("The process broker requires its live run lock lease")

    def _require_owner(self):
        self._require_lease()
        snapshot = self._owner.store.get(self._owner.task_id)
        if (snapshot["run_id"] != self._run_id or snapshot["owner_token"] != self._token or
                snapshot["owner_generation"] != self._generation or
                snapshot["supervisor_pid"] != os.getpid() or snapshot["run_state"] not in ACTIVE):
            raise Conflict("The process broker no longer owns this run generation")
        return snapshot

    def _require_resource(self, resource_id):
        if self._binding is None or self._binding.resource_id != resource_id:
            raise Conflict("The process broker has no matching live resource")

    def _run(self, argv, *, cwd, env, timeout, output_limit=None, merge_stderr=False,
             on_start=None, on_output=None, on_stderr=None):
        self._require_owner()
        if self._used:
            raise Conflict("A process broker cannot repeat its execution attempt")
        self._used = True
        self._cwd = Path(cwd)
        self._argv = tuple(argv)
        self._environment = dict(env)
        self._merge_stderr = merge_stderr
        try:
            return run_process(self._argv, cwd=self._cwd, env=self._environment,
                               timeout=timeout, output_limit=output_limit, owner=self._owner,
                               purpose=self._purpose, merge_stderr=merge_stderr, broker=self,
                               on_start=on_start, on_output=on_output, on_stderr=on_stderr)
        finally:
            # Even a failed launch is not retried through the same broker.
            self._closed = True

    def _sandboxed(self, argv, environment, cwd, *, extra_writable=(),
                   network=False):
        """Wrap the fixture command in the OS sandbox, inside any limit scope.

        Raises ProcessStopped rather than launching unfenced. The private run
        folder is the only writable root when the run has no workspace, and the
        state directory and secrets are hidden.
        """
        directory = Path(self._owner.store.database.path.parent).resolve()
        run_tmp = Path(tempfile.mkdtemp(prefix="maxcode-run-", dir=tempfile.gettempdir())).resolve()
        try:
            own_workspace = Path(cwd).resolve() != directory
            workspaces = ([Path(cwd)] if own_workspace else []) + [
                Path(path).resolve() for path in extra_writable]
            policy = policy_for(workspaces, run_tmp, directory,
                                disk_bytes=(self._limits or {}).get("disk_bytes", 0))
            if network:
                policy = replace(policy, network=True)
            argv, environment = wrap(list(argv), policy, environment)
        except (SandboxUnavailable, OSError):
            shutil.rmtree(run_tmp, ignore_errors=True)
            raise ProcessStopped("sandbox_unavailable") from None
        self._run_tmp = run_tmp
        return argv, environment, Path(cwd) if own_workspace else run_tmp

    def admit(self, purpose, argv, cwd):
        self._require_owner()
        if (not self._used or self._binding is not None or purpose != self._purpose or
                tuple(argv) != self._argv or Path(cwd) != self._cwd):
            raise Conflict("The broker admits only its single configured command")
        resource_id = self._owner.admit(purpose, argv, cwd, expected_generation=self._generation)
        self._binding = ProcessBinding(self._owner.task_id, self._run_id, self._token,
                                       self._generation, resource_id, self._scope)
        return resource_id

    def spawn(self, resource_id):
        self._require_owner()
        self._require_resource(resource_id)
        if self._process is not None:
            raise Conflict("The broker already holds this process handle")
        gate_fd = self._gate.read_fd if self._gate else None
        # Retain immediately, before any launch-success write or callback.
        self._process = subprocess.Popen(self._argv, cwd=str(self._cwd), env=self._environment,
                                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT if self._merge_stderr else subprocess.PIPE,
                                         start_new_session=True, close_fds=True,
                                         pass_fds=() if gate_fd is None else (gate_fd,))
        if self._gate:
            self._gate.started()
        return self._process

    def record(self, resource_id, state, **fields):
        self._require_owner()
        self._require_resource(resource_id)
        self._owner.update(resource_id, state, **fields)

    def stop_reason(self):
        self._require_owner()
        return self._owner.stop_reason() or (self._gate.failure if self._gate else None)

    def poll_io(self):
        """Optional nonblocking owner I/O before each stop/admission decision."""
        if self._gate and self._process is not None:
            self._gate.poll(self._process.pid)

    def read_output(self, fd, size):
        return os.read(fd, size)

    def exit_reason(self):
        """Transport-specific failure evidence required before recording exit."""
        return self._gate.exit_reason() if self._gate else None

    def signal(self, resource_id, sig, *, emergency=False):
        self._require_resource(resource_id)
        if emergency:
            # A storage/ownership failure cannot authorize new work. The still
            # held lease permits best-effort teardown of this original child,
            # without recording completion or recovering any stored PID.
            if self._closed or self._lease is None or not self._lease.active:
                return
        else:
            snapshot = self._require_owner()
            resource = self._recorded_resource(snapshot)
            if resource["state"] not in ("running", "stopping"):
                raise Conflict("The recorded resource no longer authorizes normal control")
        if self._process is None:
            raise Conflict("No retained process handle authorizes this signal")
        signal_child(self._process, sig)

    def _started(self, pid):
        self._require_owner()
        self._owner.store.started(self._owner.task_id, self._token, pid,
                                  expected_generation=self._generation)

    def _output(self, data):
        self._require_owner()
        self._owner.store.append_output(self._owner.task_id, self._token, data,
                                        expected_generation=self._generation)

    def describe(self):
        snapshot = self._require_owner()
        resource = self._recorded_resource(snapshot)
        assert self._binding is not None  # Established by _recorded_resource.
        return {**asdict(self._binding), "state": resource["state"],
                "handle_retained": self._process is not None}

    def _recorded_resource(self, snapshot):
        if self._binding is None:
            raise Conflict("The broker has no admitted resource")
        resource = next((r for r in snapshot["process_resources"]
                         if r["resource_id"] == self._binding.resource_id), None)
        if (resource is None or resource["run_id"] != self._run_id or
                resource["owner_token"] != self._token or resource["owner_generation"] != self._generation):
            raise Conflict("The recorded resource no longer matches the live binding")
        return resource


class CounterBroker(_ProcessBroker):
    """Supervisor-local handle owner for one attempt of the configured counter."""

    _purpose = "fixture"

    def run_counter(self, cwd):
        config = self._require_owner()["config"]
        argv = (sys.executable, "-I", str(Path(__file__).with_name("fixture.py")),
                "--steps", str(config["steps"]), "--interval-ms", str(config["interval_ms"]))
        environment = child_environment()
        timeout = config["steps"] * config["interval_ms"] / 1000 + 5
        if (self._limits or {}).get("disk_bytes") and not self._sandbox:
            # Never run a disk-limited task outside the mount namespace.
            raise ProcessStopped("disk_limit_unavailable")
        if self._sandbox:
            argv, environment, cwd = self._sandboxed(argv, environment, cwd)
        scoped = {name: (self._limits or {})[name] for name in ("memory_bytes", "processes", "cpu_time_ms")
                  if self._limits and name in self._limits}
        if scoped:
            try:
                self._gate = LimitGate(self._owner.store.database.path.parent, self._run_id, scoped,
                                       argv, environment)
            except (SupervisorUnitsUnavailable, LimitUnavailable, StorageError):
                raise ProcessStopped("resource_limit_unavailable") from None
            argv, environment = tuple(self._gate.argv), self._gate.environment
            timeout += SCOPE_TIMEOUT_SECONDS
        try:
            return self._run(argv, cwd=cwd, env=environment, timeout=timeout,
                             merge_stderr=True, on_start=self._started, on_output=self._output)
        finally:
            if self._gate:
                self._gate.close()
            if self._run_tmp:
                shutil.rmtree(self._run_tmp, ignore_errors=True)

class XcodeBroker(_ProcessBroker):
    """Owned child running the native Xcode toolchain check (AT-13).

    The check needs real toolchain access — compiler caches, developer
    services — that the minimal command sandbox cannot express, so the
    fixture never runs sandboxed; its enforcement evidence is the owned
    process record, bounded output and the toolchain versions it prints.
    """

    _purpose = "fixture"

    def run_xcode(self, cwd):
        if self._sandbox:
            raise ProcessStopped("xcode_sandbox_unsupported")
        report = xcode_capability()
        if not report["available"]:
            raise ProcessStopped("xcode_unavailable")
        argv = (sys.executable, "-I",
                str(Path(__file__).with_name("xcode_fixture.py")),
                "--xcodebuild", report["xcodebuild"],
                "--xcode-select", report["xcode_select"],
                "--swiftc", report["swiftc"])
        return self._run(argv, cwd=cwd, env=child_environment(), timeout=360,
                         merge_stderr=True, on_start=self._started,
                         on_output=self._output)


class WorkspaceGitBroker(_ProcessBroker):
    """One command built by the trusted Git adapter, never a client command API.

    Git supplies its sanitized environment, bounded output and deadline. A fresh
    instance per command retains the same ProcessOwner generation and run lease.
    """

    _purpose = "workspace_git"

    def run_git(self, argv, *, cwd, env, timeout, output_limit):
        return self._run(argv, cwd=cwd, env=env, timeout=timeout, output_limit=output_limit)
