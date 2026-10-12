"""Opt-in systemd user units for run supervisors (Linux).

Unit names derive from the state directory and the durable run ID, so the user
manager's unit table records every launch. The dispatcher reads it before any
relaunch and removes only exited, empty units attributed to its own runs.
"""

import hashlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from harness_state import StateError, StorageError
from .native_service import _user_manager_socket

SYSTEMD_RUN = "/usr/bin/systemd-run"
SYSTEMCTL = "/usr/bin/systemctl"
COMMAND_TIMEOUT_SECONDS = 5
PROBE_TIMEOUT_SECONDS = 2
REFRESH_SECONDS = 0.5
PROPERTIES = ("Id", "LoadState", "ActiveState", "SubState", "Result", "ExecMainStatus",
              "ControlGroup", "TasksCurrent")
# A watched unit that vanished: its exit status cannot be known.
UNKNOWN_EXIT = -1
_RUN_ID = re.compile(r"run-[0-9a-f]{32}")


class SupervisorUnitsUnavailable(StateError):
    code = "supervisor_units_unavailable"


class SupervisorUnitStateUnknown(StateError):
    code = "supervisor_unit_state_unknown"


def manager_environment():
    """The fixed environment that reaches this user's manager, or raise."""
    if sys.platform != "linux":
        raise SupervisorUnitsUnavailable("Supervisor units require Linux with a systemd user manager")
    uid = os.getuid()
    if uid == 0 or uid != os.geteuid():
        raise SupervisorUnitsUnavailable("Supervisor units require an unprivileged, unmixed user identity")
    for executable in (SYSTEMD_RUN, SYSTEMCTL):
        if not Path(executable).is_file() or not os.access(executable, os.X_OK):
            raise SupervisorUnitsUnavailable("Supervisor units require " + executable)
    directory, reason = _user_manager_socket(uid)
    if directory is None:
        raise SupervisorUnitsUnavailable("The systemd user manager socket is unavailable: " + reason)
    return {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C", "LC_ALL": "C",
            "XDG_RUNTIME_DIR": str(directory),
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=%s/systemd/private" % directory}


def require_available():
    """Reject before opening state unless the user manager answers."""
    environment = manager_environment()
    try:
        result = subprocess.run([SYSTEMCTL, "--user", "--no-pager", "show", "--property=Version"],
                                env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, close_fds=True, timeout=PROBE_TIMEOUT_SECONDS,
                                check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise SupervisorUnitsUnavailable("The systemd user manager did not answer") from exc
    if result.returncode != 0:
        raise SupervisorUnitsUnavailable("The systemd user manager is unreachable")


def unit_prefix(directory):
    return "maxcode-%s-" % hashlib.sha256(str(Path(directory)).encode("utf-8")).hexdigest()[:16]


def unit_name(directory, run_id):
    if type(run_id) is not str or _RUN_ID.fullmatch(run_id) is None:
        raise StorageError("Invalid run identity for a supervisor unit")
    return unit_prefix(directory) + run_id + ".service"


def exit_status(fields):
    """None while the main process runs; its exit status after exit."""
    if fields.get("LoadState") == "not-found":
        return UNKNOWN_EXIT
    active, status = fields.get("ActiveState"), fields.get("ExecMainStatus", "")
    if active == "failed":
        return int(status) if status.isdigit() and int(status) != 0 else 1
    if (active == "active" and fields.get("SubState") == "exited") or active == "inactive":
        return int(status) if status.isdigit() else UNKNOWN_EXIT
    return None


def empty(fields):
    # No control group means no process; otherwise require a measured zero.
    return fields.get("ControlGroup") == "" or fields.get("TasksCurrent") == "0"


class SystemdUnits:
    """User-manager access for one state directory's supervisor units."""

    exit_status = staticmethod(exit_status)

    def __init__(self, directory, *, environment=None, run=subprocess.run):
        self.directory = Path(directory)
        self.prefix = unit_prefix(self.directory)
        self._environment = manager_environment() if environment is None else dict(environment)
        self._run = run

    def _call(self, argv):
        try:
            return self._run(argv, env=self._environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, close_fds=True, timeout=COMMAND_TIMEOUT_SECONDS, check=False)
        except subprocess.TimeoutExpired as exc:
            raise SupervisorUnitStateUnknown("The user manager did not answer within %d seconds"
                                             % COMMAND_TIMEOUT_SECONDS) from exc
        except OSError as exc:
            raise SupervisorUnitStateUnknown("The user manager could not be reached: %s" % exc) from exc

    def run_id(self, name):
        if not name.startswith(self.prefix) or not name.endswith(".service"):
            return None
        stem = name[len(self.prefix):-len(".service")]
        return stem if _RUN_ID.fullmatch(stem) else None

    def states(self, names):
        """Each unit's properties from one manager query."""
        names = list(names)
        if not names:
            return {}
        result = self._call([SYSTEMCTL, "--user", "--no-pager", "show"] +
                            ["--property=" + key for key in PROPERTIES] + names)
        if result.returncode != 0:
            raise SupervisorUnitStateUnknown("systemctl show failed with exit %d" % result.returncode)
        states = {}
        for block in result.stdout.decode("utf-8", "replace").strip().split("\n\n"):
            fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            if fields.get("Id") in names:
                states[fields["Id"]] = fields
        if set(states) != set(names):
            raise SupervisorUnitStateUnknown("systemctl show did not report every requested unit")
        return states

    def listed(self):
        """Names of this state directory's units that the manager has loaded."""
        result = self._call([SYSTEMCTL, "--user", "--no-pager", "list-units", "--all", "--plain",
                             "--no-legend", "--full", self.prefix + "*.service"])
        if result.returncode != 0:
            raise SupervisorUnitStateUnknown("systemctl list-units failed with exit %d" % result.returncode)
        names = []
        for line in result.stdout.decode("utf-8", "replace").splitlines():
            parts = line.split()
            if parts and self.run_id(parts[0]) is not None:
                names.append(parts[0])
        return names

    def launch(self, task_id, run_id):
        """Start one supervisor unit; return its name, or raise OSError if none exists."""
        # The store imports this module through resource limits; control imports the store.
        from .control import child_environment
        name = unit_name(self.directory, run_id)
        argv = [SYSTEMD_RUN, "--user", "--no-ask-password", "--quiet", "--unit=" + name,
                "--description=maxcode supervisor " + run_id,
                "--property=Type=exec", "--property=RemainAfterExit=yes",
                "--property=StandardOutput=null", "--property=StandardError=null",
                "--working-directory=" + str(self.directory)]
        argv += ["--setenv=%s=%s" % item for item in sorted(child_environment().items())]
        argv += ["--", sys.executable, "-m", "harness_runtime.supervisor", "--state-dir", str(self.directory),
                 "--task-id", task_id]
        if self._call(argv).returncode != 0:
            # A refused or failed start can still leave a unit: watch it rather than guess.
            if self.states([name])[name].get("LoadState") == "not-found":
                raise OSError("systemd-run created no supervisor unit " + name)
        return name

    def prune(self, loaded):
        """Transient units leave no files behind."""

    def remove(self, name, fields):
        """Unload one exited unit, only when no process remains in it."""
        if fields.get("LoadState") == "not-found":
            return True
        if exit_status(fields) is None or not empty(fields):
            return False
        command = "reset-failed" if fields.get("ActiveState") == "failed" else "stop"
        return self._call([SYSTEMCTL, "--user", "--no-pager", command, name]).returncode == 0


class UnitHandle:
    """A pollable supervisor unit or job, refreshed in batches by its launcher."""

    def __init__(self, name, fields=None, status=exit_status):
        self.name = name
        self.fields = fields
        self._status = status

    def poll(self):
        return None if self.fields is None else self._status(self.fields)


class UnitLauncher:
    """Supervisors as manager-owned units: systemd by default, or launchd jobs."""

    def __init__(self, runtime, units=None, *, clock=time.monotonic):
        self.runtime = runtime
        self.units = units if units is not None else SystemdUnits(runtime.directory)
        self._clock = clock
        self._refreshed = None

    def refresh(self, handles):
        handles = list(handles)
        now = self._clock()
        if not handles or (self._refreshed is not None and now - self._refreshed < REFRESH_SECONDS):
            return
        states = self.units.states(handle.name for handle in handles)
        for handle in handles:
            handle.fields = states[handle.name]
        self._refreshed = now

    def launch(self, task_id):
        snapshot = self.runtime.status(task_id)
        if snapshot["run_state"] != "queued":
            return None
        return UnitHandle(self.units.launch(task_id, snapshot["run_id"]), status=self.units.exit_status)

    def release(self, handle):
        self.units.remove(handle.name, handle.fields)

    def reconcile(self):
        """Watch this directory's running units; remove its exited, empty ones."""
        names = self.units.listed()
        states = self.units.states(names)
        self.units.prune(names)
        watched = {}
        for name in names:
            task_id = self.runtime.store.task_for_run(self.units.run_id(name))
            if task_id is None:
                continue
            handle = UnitHandle(name, states[name], status=self.units.exit_status)
            if handle.poll() is None:
                watched[task_id] = handle
            else:
                self.units.remove(name, states[name])
        return watched
