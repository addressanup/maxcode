"""Install the queue service as a per-user service: a systemd user unit or a launchd agent.

The installed dispatcher always starts supervisors as manager-owned units or
jobs, so restarting or removing it leaves running work alone.
"""

import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path

from harness_state import StateError
from .control import child_environment, service_lock
from .launchd_jobs import LAUNCHCTL, NOT_FOUND, ENVIRONMENT as LAUNCHD_ENVIRONMENT, job_prefix
from .service import ServiceBusy, service_status
from .store import validate_max_active
from .systemd_units import SYSTEMCTL, SupervisorUnitStateUnknown, SupervisorUnitsUnavailable, manager_environment, \
    unit_prefix

DISPATCHER_TIMEOUT_SECONDS = 15
COMMAND_TIMEOUT_SECONDS = 10


class ServiceInstallFailed(StateError):
    code = "service_installation_failed"


def dispatcher_command(directory, max_active, units):
    return [sys.executable, "-m", "harness_runtime", "--state-dir", str(directory), "service", "run",
            "--max-active", str(max_active), "--supervisor-units", units]


def _systemd_quote(value, *, expands_variables=True):
    if any(ord(character) < 32 or character == "\x7f" for character in value):
        raise StateError("Service arguments cannot contain control characters")
    quoted = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    # ExecStart= expands $VARIABLES; Environment= does not.
    return '"%s"' % (quoted.replace("$", "$$") if expands_variables else quoted)


def _write_private(path, data):
    temporary = path.with_name("." + path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)


class _Installer:
    manager = units = ""
    name: str
    path: Path

    def __init__(self, directory, run):
        self.directory = Path(directory)
        self._run = run

    def state(self):
        raise NotImplementedError

    def _call(self, argv, environment):
        try:
            return self._run(argv, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, close_fds=True, timeout=COMMAND_TIMEOUT_SECONDS, check=False)
        except subprocess.TimeoutExpired as exc:
            raise SupervisorUnitStateUnknown("The service manager did not answer") from exc
        except OSError as exc:
            raise SupervisorUnitStateUnknown("The service manager could not be reached: %s" % exc) from exc

    def report(self):
        state = self.state()
        return {"manager": self.manager, "name": self.name, "definition_path": str(self.path),
                "installed": self.path.exists(), "active": state["active"]}


class SystemdInstaller(_Installer):
    manager, units = "systemd", "systemd"

    def __init__(self, directory, *, run=subprocess.run, environment=None, unit_directory=None):
        super().__init__(directory, run)
        self.environment = manager_environment() if environment is None else dict(environment)
        self.name = unit_prefix(self.directory) + "dispatcher.service"
        self.unit_directory = Path(unit_directory) if unit_directory else self._unit_directory()
        self.path = self.unit_directory / self.name

    def _systemctl(self, *arguments):
        return self._call([SYSTEMCTL, "--user", "--no-pager", "--no-ask-password", *arguments], self.environment)

    def _unit_directory(self):
        result = self._systemctl("show", "--property=UnitPath", "--value")
        home = Path.home()
        for entry in result.stdout.decode("utf-8", "replace").split():
            path = Path(entry)
            if path.name == "user" and path.parent.name == "systemd" and home in path.parents:
                return path
        raise SupervisorUnitsUnavailable("The systemd user manager has no unit directory in this home")

    def definition(self, max_active):
        environment = " ".join(_systemd_quote("%s=%s" % item, expands_variables=False)
                               for item in sorted(child_environment().items()))
        command = " ".join(_systemd_quote(part) for part in dispatcher_command(self.directory, max_active, self.units))
        return ("[Unit]\nDescription=maxcode queue service for %s\nStartLimitIntervalSec=300\nStartLimitBurst=5\n\n"
                "[Service]\nType=exec\nEnvironment=%s\nExecStart=%s\nRestart=on-failure\nRestartSec=5\n\n"
                "[Install]\nWantedBy=default.target\n" % (
                    str(self.directory).replace("%", "%%").replace("\n", " "), environment, command)).encode("utf-8")

    def state(self):
        result = self._systemctl("show", "--property=ActiveState", self.name)
        fields = dict(line.split("=", 1) for line in result.stdout.decode("utf-8", "replace").splitlines() if "=" in line)
        return {"active": fields.get("ActiveState") in ("active", "activating", "reloading")}

    def prepare(self):
        self.unit_directory.mkdir(parents=True, exist_ok=True)

    def activate(self, was_active):
        for arguments in (("daemon-reload",), ("restart", self.name) if was_active else ("enable", "--now", self.name)):
            if self._systemctl(*arguments).returncode != 0:
                raise ServiceInstallFailed("systemctl %s failed" % arguments[0])
        if was_active and self._systemctl("enable", self.name).returncode != 0:
            raise ServiceInstallFailed("systemctl enable failed")

    def remove(self):
        if self.path.exists() or self.state()["active"]:
            self._systemctl("disable", "--now", self.name)
        self.path.unlink(missing_ok=True)
        self._systemctl("daemon-reload")


class LaunchdInstaller(_Installer):
    manager, units = "launchd", "launchd"

    def __init__(self, directory, *, run=subprocess.run, uid=None, agents=None):
        super().__init__(directory, run)
        self.name = job_prefix(self.directory) + "dispatcher"
        self.domain = "gui/%d" % (os.getuid() if uid is None else uid)
        self.agents = Path(agents) if agents else Path.home() / "Library" / "LaunchAgents"
        self.path = self.agents / (self.name + ".plist")

    def _launchctl(self, *arguments):
        return self._call([LAUNCHCTL, *arguments], dict(LAUNCHD_ENVIRONMENT))

    def definition(self, max_active):
        return plistlib.dumps({
            "Label": self.name, "ProgramArguments": dispatcher_command(self.directory, max_active, self.units),
            "EnvironmentVariables": child_environment(), "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 5, "Umask": 0o077,
            "StandardInPath": "/dev/null", "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null",
        })

    def _loaded(self):
        code = self._launchctl("print", "%s/%s" % (self.domain, self.name)).returncode
        if code not in (0, NOT_FOUND):
            raise SupervisorUnitStateUnknown("launchctl print failed with exit %d" % code)
        return code == 0

    def state(self):
        return {"active": self._loaded()}

    def _bootout(self):
        if self._loaded():
            self._launchctl("bootout", "%s/%s" % (self.domain, self.name))
            deadline = time.monotonic() + COMMAND_TIMEOUT_SECONDS
            while self._loaded():
                if time.monotonic() >= deadline:
                    raise ServiceInstallFailed("launchd did not unload " + self.name)
                time.sleep(0.05)

    def prepare(self):
        self.agents.mkdir(parents=True, exist_ok=True)

    def activate(self, was_active):
        self._bootout()
        if self._launchctl("bootstrap", self.domain, str(self.path)).returncode != 0:
            raise ServiceInstallFailed("launchctl bootstrap failed for " + self.name)
        self._launchctl("enable", "%s/%s" % (self.domain, self.name))

    def remove(self):
        self._bootout()
        self.path.unlink(missing_ok=True)


def installer_for(directory):
    if sys.platform == "linux":
        return SystemdInstaller(directory)
    if sys.platform == "darwin":
        return LaunchdInstaller(directory)
    raise SupervisorUnitsUnavailable("Service installation requires Linux systemd or macOS launchd")


def _ready(runtime, max_active):
    status = service_status(runtime)
    return status["lock_held"] and status["queue"]["max_active"] == max_active


def install(runtime, max_active, *, installer=None, timeout=DISPATCHER_TIMEOUT_SECONDS):
    validate_max_active(max_active)
    installer = installer if installer is not None else installer_for(runtime.directory)
    definition = installer.definition(max_active)
    installed = installer.path.exists()
    with service_lock(runtime.directory) as acquired:
        foreground = not acquired and not installed
    if foreground:
        raise ServiceBusy("A foreground queue service holds this state directory; stop it before installing")
    was_active = installer.state()["active"]
    current = installer.path.read_bytes() if installed else None
    if current == definition and was_active and _ready(runtime, max_active):
        return dict(installer.report(), max_active=max_active)
    installer.prepare()
    _write_private(installer.path, definition)
    try:
        installer.activate(was_active)
        deadline = time.monotonic() + timeout
        while not _ready(runtime, max_active):
            if time.monotonic() >= deadline:
                raise ServiceInstallFailed("The installed queue service did not start within %d seconds" % timeout)
            time.sleep(0.1)
    except (ServiceInstallFailed, SupervisorUnitStateUnknown):
        installer.remove()
        raise
    return dict(installer.report(), max_active=max_active)


def uninstall(runtime, *, installer=None):
    installer = installer if installer is not None else installer_for(runtime.directory)
    installer.remove()
    return dict(installer.report(), max_active=runtime.store.queue_status()["max_active"])


def installation(runtime):
    """The installation report for `service status`, or None where unsupported."""
    try:
        installer = installer_for(runtime.directory)
        return installer.report()
    except (SupervisorUnitsUnavailable, SupervisorUnitStateUnknown):
        return None
