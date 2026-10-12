"""Opt-in launchd jobs for run supervisors (macOS).

Job labels derive from the state directory and the durable run ID, so the
user's gui/<uid> job table records every launch. The dispatcher reads it before
any relaunch and removes only exited jobs attributed to its own runs.
"""

import hashlib
import os
import plistlib
import re
import stat
import subprocess
import sys
from pathlib import Path

from harness_state import StorageError
from .systemd_units import UNKNOWN_EXIT, SupervisorUnitStateUnknown, SupervisorUnitsUnavailable

LAUNCHCTL = "/bin/launchctl"
COMMAND_TIMEOUT_SECONDS = 5
PROBE_TIMEOUT_SECONDS = 2
NOT_FOUND = 113  # Observed missing-service exit status on macOS 27.
ENVIRONMENT = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C", "LC_ALL": "C"}
# Background jobs need a privacy grant to read these.
PROTECTED = ("Desktop", "Documents", "Downloads", "Library/Mobile Documents")
_RUN_ID = re.compile(r"run-[0-9a-f]{32}")


def protected_location(path):
    """The protected folder that contains `path`, or None."""
    path = Path(path).expanduser().absolute()
    home = Path.home()
    for name in PROTECTED:
        folder = home / name
        if path == folder or folder in path.parents:
            return str(folder)
    if path.parts[:2] == ("/", "Volumes"):
        return "/Volumes"
    return None


def require_available(state_dir):
    """Reject before opening state unless launchd jobs can run this runtime."""
    if sys.platform != "darwin":
        raise SupervisorUnitsUnavailable("Supervisor jobs require macOS launchd")
    uid = os.getuid()
    if uid == 0 or uid != os.geteuid():
        raise SupervisorUnitsUnavailable("Supervisor jobs require an unprivileged, unmixed user identity")
    if not Path(LAUNCHCTL).is_file() or not os.access(LAUNCHCTL, os.X_OK):
        raise SupervisorUnitsUnavailable("Supervisor jobs require " + LAUNCHCTL)
    package = Path(__file__).resolve().parent.parent
    for name, path in (("interpreter", sys.executable), ("interpreter prefix", sys.prefix),
                       ("installed package", package), ("state directory", state_dir)):
        folder = protected_location(path)
        if folder is not None:
            raise SupervisorUnitsUnavailable(
                "The %s is inside %s, which macOS keeps from background jobs without a privacy grant; "
                "install maxcode and keep its state elsewhere to use launchd supervisor jobs" % (name, folder))
    try:
        result = subprocess.run([LAUNCHCTL, "print", "gui/%d" % uid], env=dict(ENVIRONMENT),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                close_fds=True, timeout=PROBE_TIMEOUT_SECONDS, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise SupervisorUnitsUnavailable("The launchd GUI domain did not answer") from exc
    if result.returncode != 0:
        raise SupervisorUnitsUnavailable("The launchd GUI domain for this user is unavailable")


def job_prefix(directory):
    return "org.maxcode.%s." % hashlib.sha256(str(Path(directory)).encode("utf-8")).hexdigest()[:16]


def job_label(directory, run_id):
    if type(run_id) is not str or _RUN_ID.fullmatch(run_id) is None:
        raise StorageError("Invalid run identity for a supervisor job")
    return job_prefix(directory) + run_id


def exit_status(entry):
    """None while the job's process runs; its exit status after exit."""
    if not entry.get("loaded"):
        return UNKNOWN_EXIT
    if entry.get("pid") is not None:
        return None
    return entry.get("status", UNKNOWN_EXIT)


class LaunchdJobs:
    """GUI-domain access for one state directory's supervisor jobs."""

    exit_status = staticmethod(exit_status)

    def __init__(self, directory, *, run=subprocess.run, uid=None):
        self.directory = Path(directory)
        self.prefix = job_prefix(self.directory)
        self.domain = "gui/%d" % (os.getuid() if uid is None else uid)
        self.plists = self.directory / "launchd"
        self._run = run

    def _call(self, *arguments):
        try:
            return self._run([LAUNCHCTL, *arguments], env=dict(ENVIRONMENT), stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True,
                             timeout=COMMAND_TIMEOUT_SECONDS, check=False)
        except subprocess.TimeoutExpired as exc:
            raise SupervisorUnitStateUnknown("launchctl did not answer within %d seconds"
                                             % COMMAND_TIMEOUT_SECONDS) from exc
        except OSError as exc:
            raise SupervisorUnitStateUnknown("launchctl could not be run: %s" % exc) from exc

    def run_id(self, label):
        if not label.startswith(self.prefix):
            return None
        stem = label[len(self.prefix):]
        return stem if _RUN_ID.fullmatch(stem) else None

    def _table(self):
        result = self._call("list")
        if result.returncode != 0:
            raise SupervisorUnitStateUnknown("launchctl list failed with exit %d" % result.returncode)
        rows = {}
        for line in result.stdout.decode("utf-8", "replace").splitlines()[1:]:
            parts = line.split("\t")
            if len(parts) != 3 or not parts[2].startswith(self.prefix):
                continue
            pid, status, label = parts
            try:
                rows[label] = {"loaded": True, "pid": None if pid == "-" else int(pid),
                               "status": UNKNOWN_EXIT if status == "-" else int(status)}
            except ValueError as exc:
                raise SupervisorUnitStateUnknown("launchctl list returned an unreadable row") from exc
        return rows

    def states(self, labels):
        labels = list(labels)
        if not labels:
            return {}
        rows = self._table()
        states = {}
        for label in labels:
            if label in rows:
                states[label] = rows[label]
                continue
            # list reads the caller's domain; confirm absence in the GUI domain.
            code = self._call("print", "%s/%s" % (self.domain, label)).returncode
            if code != NOT_FOUND:
                raise SupervisorUnitStateUnknown("launchctl views disagree about " + label)
            states[label] = {"loaded": False, "pid": None, "status": UNKNOWN_EXIT}
        return states

    def listed(self):
        return [label for label in self._table() if self.run_id(label) is not None]

    def _plist_directory(self):
        self.plists.mkdir(mode=0o700, exist_ok=True)
        info = self.plists.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise StorageError("The launchd job directory must be private to this user (mode 0700)")
        return self.plists

    def launch(self, task_id, run_id):
        """Start one supervisor job; return its label, or raise OSError if none exists."""
        # The store imports systemd units through resource limits; control imports the store.
        from .control import child_environment
        label = job_label(self.directory, run_id)
        path = self._plist_directory() / (label + ".plist")
        configuration = {
            "Label": label,
            "ProgramArguments": [sys.executable, "-m", "harness_runtime.supervisor", "--state-dir",
                                 str(self.directory), "--task-id", task_id],
            "EnvironmentVariables": child_environment(), "WorkingDirectory": str(self.directory),
            "RunAtLoad": True, "KeepAlive": False, "AbandonProcessGroup": False, "Umask": 0o077,
            "StandardInPath": "/dev/null", "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null",
        }
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            plistlib.dump(configuration, output)
        if self._call("bootstrap", self.domain, str(path)).returncode != 0:
            # A refused bootstrap can mean the label is already loaded: watch it rather than guess.
            if not self.states([label])[label]["loaded"]:
                path.unlink(missing_ok=True)
                raise OSError("launchctl bootstrap created no supervisor job " + label)
        return label

    def remove(self, label, entry):
        """Unload one exited job and delete its plist."""
        if entry.get("loaded"):
            if entry.get("pid") is not None:
                return False
            if self._call("bootout", "%s/%s" % (self.domain, label)).returncode != 0:
                return False
        (self.plists / (label + ".plist")).unlink(missing_ok=True)
        return True

    def prune(self, loaded):
        """Delete plists whose jobs are not loaded, such as after a crash before bootstrap."""
        if not self.plists.is_dir():
            return
        for path in self.plists.glob(self.prefix + "*.plist"):
            if self.run_id(path.stem) is not None and path.stem not in loaded:
                path.unlink(missing_ok=True)
