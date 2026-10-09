"""One fixed counter's live resource; no PID recovery or arbitrary execution.

The trusted supervisor holds a RunLease for this broker's entire lifetime.
Records describe ownership; only this process's retained Popen authorizes control.
"""

import os
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

from harness_state import Conflict
from .control import child_environment
from .processes import run_process, signal_child
from .store import ACTIVE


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


class CounterBroker:
    """Supervisor-local handle owner for one attempt of the configured counter."""

    def __init__(self, owner, lease):
        self._owner = owner
        self._lease = lease
        self._token = owner.owner
        snapshot = owner.store.get(owner.task_id)
        self._run_id = snapshot["run_id"]
        self._generation = snapshot["owner_generation"]
        self._scope = snapshot["execution_scope"]["mode"]
        self._binding: Optional[ProcessBinding] = None
        self._process: Optional[subprocess.Popen[bytes]] = None
        self._argv: tuple[str, ...] = ()
        self._cwd: Optional[Path] = None
        self._used = False
        self._closed = False
        self._require_owner()

    def _require_lease(self):
        if (self._closed or self._lease is None or not self._lease.active or
                self._lease.run_id != self._run_id or
                self._lease.directory != self._owner.store.database.path.parent):
            raise Conflict("The counter broker requires its live run lock lease")

    def _require_owner(self):
        self._require_lease()
        snapshot = self._owner.store.get(self._owner.task_id)
        if (snapshot["run_id"] != self._run_id or snapshot["owner_token"] != self._token or
                snapshot["owner_generation"] != self._generation or
                snapshot["supervisor_pid"] != os.getpid() or snapshot["run_state"] not in ACTIVE):
            raise Conflict("The counter broker no longer owns this run generation")
        return snapshot

    def _require_resource(self, resource_id):
        if self._binding is None or self._binding.resource_id != resource_id:
            raise Conflict("The counter broker has no matching live resource")

    def run_counter(self, cwd):
        snapshot = self._require_owner()
        if self._used:
            raise Conflict("A counter broker cannot repeat its execution attempt")
        self._used = True
        config = snapshot["config"]
        self._cwd = Path(cwd)
        self._argv = (sys.executable, "-I", str(Path(__file__).with_name("fixture.py")),
                      "--steps", str(config["steps"]), "--interval-ms", str(config["interval_ms"]))
        try:
            return run_process(self._argv, cwd=self._cwd, env=child_environment(),
                               timeout=config["steps"] * config["interval_ms"] / 1000 + 5,
                               owner=self._owner, purpose="fixture", merge_stderr=True, broker=self,
                               on_start=self._started, on_output=self._output)
        finally:
            # Even a failed launch is not retried through the same broker.
            self._closed = True

    def admit(self, purpose, argv, cwd):
        self._require_owner()
        if (not self._used or self._binding is not None or purpose != "fixture" or
                tuple(argv) != self._argv or Path(cwd) != self._cwd):
            raise Conflict("The broker admits only its single configured counter")
        resource_id = self._owner.admit(purpose, argv, cwd, expected_generation=self._generation)
        self._binding = ProcessBinding(self._owner.task_id, self._run_id, self._token,
                                       self._generation, resource_id, self._scope)
        return resource_id

    def spawn(self, resource_id):
        self._require_owner()
        self._require_resource(resource_id)
        if self._process is not None:
            raise Conflict("The broker already holds this process handle")
        # Retain immediately, before any launch-success write or callback.
        self._process = subprocess.Popen(self._argv, cwd=str(self._cwd), env=child_environment(),
                                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
        return self._process

    def record(self, resource_id, state, **fields):
        self._require_owner()
        self._require_resource(resource_id)
        self._owner.update(resource_id, state, **fields)

    def stop_reason(self):
        self._require_owner()
        return self._owner.stop_reason()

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

    def describe(self):
        snapshot = self._require_owner()
        resource = self._recorded_resource(snapshot)
        assert self._binding is not None  # Established by _recorded_resource.
        return {**asdict(self._binding), "state": resource["state"],
                "handle_retained": self._process is not None}

    def _recorded_resource(self, snapshot):
        if self._binding is None:
            raise Conflict("The counter has no admitted resource")
        resource = next((r for r in snapshot["process_resources"]
                         if r["resource_id"] == self._binding.resource_id), None)
        if (resource is None or resource["run_id"] != self._run_id or
                resource["owner_token"] != self._token or resource["owner_generation"] != self._generation):
            raise Conflict("The recorded resource no longer matches the live binding")
        return resource

    def _started(self, pid):
        self._require_owner()
        self._owner.store.started(self._owner.task_id, self._token, pid,
                                  expected_generation=self._generation)

    def _output(self, data):
        self._require_owner()
        self._owner.store.append_output(self._owner.task_id, self._token, data,
                                        expected_generation=self._generation)
