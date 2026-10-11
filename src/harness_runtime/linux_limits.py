"""Linux memory, process and CPU-time limits through a gated systemd user scope.

The fixture starts under `systemd-run --user --scope` behind a shell gate that
waits on a pipe. Before releasing it, the supervisor confirms that the child
joined its scope, that the kernel files hold the requested values and, for a
CPU budget, that the scope's watcher service is ready. An unreleased child
never runs the fixture, and an owner lost before release closes the pipe, so
the gate exits.
"""

import os
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Optional

from harness_state import StateError, StorageError
from . import cpu_watch
from .systemd_units import (COMMAND_TIMEOUT_SECONDS, PROBE_TIMEOUT_SECONDS, SYSTEMCTL, SYSTEMD_RUN,
                            SupervisorUnitsUnavailable, manager_environment, unit_prefix)

PID_MAX_LIMIT = 4194304
SCOPE_TIMEOUT_SECONDS = 10
CGROUP_ROOT = Path("/sys/fs/cgroup")
SHELL, ENV = "/bin/sh", "/usr/bin/env"
# Built-ins only: a small process limit must not refuse the gate itself.
GATE = 'eval "read -r go <&$1" && [ "$go" = go ] || exit 125; eval "exec $1<&-"; shift; exec "$@"'
LINUX_CONTROLS = ("memory_bytes", "processes", "cpu_time_ms")


class LimitUnavailable(StateError):
    code = "resource_limit_unavailable"


def _cgroup_directory(path):
    parts = PurePosixPath(path).parts
    if not path.startswith("/") or ".." in parts:
        raise StorageError("Unexpected control group path")
    return CGROUP_ROOT.joinpath(*parts[1:])


def enforceable(run=subprocess.run):
    """Each Linux control mapped to None when this host enforces it, else a reason."""
    def unavailable(reason):
        return dict.fromkeys(LINUX_CONTROLS, reason)
    try:
        environment = manager_environment()
    except SupervisorUnitsUnavailable:
        return unavailable("systemd_user_manager_unavailable")
    if not all(os.access(path, os.X_OK) for path in (SHELL, ENV)):
        return unavailable("resource_limit_backend_unavailable")
    try:
        result = run([SYSTEMCTL, "--user", "--no-pager", "show", "--property=ControlGroup", "--value"],
                     env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                     close_fds=True, timeout=PROBE_TIMEOUT_SECONDS, check=False)
    except (subprocess.TimeoutExpired, OSError):
        return unavailable("systemd_user_manager_unavailable")
    path = result.stdout.decode("utf-8", "replace").strip()
    if result.returncode != 0 or not path:
        return unavailable("systemd_user_manager_unavailable")
    try:
        directory = _cgroup_directory(path)
        controllers = (directory / "cgroup.controllers").read_text().split()
    except (OSError, StorageError):
        return unavailable("cgroup_controllers_unavailable")
    if not {"memory", "pids"} <= set(controllers):
        return unavailable("cgroup_controllers_unavailable")
    # cgroup.kill (Linux 5.14) lets a watcher end the whole group at once.
    return {"memory_bytes": None, "processes": None,
            "cpu_time_ms": None if (directory / "cgroup.kill").exists() else "cgroup_kill_unavailable"}


def expected_values(limits):
    """Kernel file values that prove each limit is in force; None means the file must exist."""
    values: dict[str, Optional[str]] = {}
    if "memory_bytes" in limits:
        page = os.sysconf("SC_PAGE_SIZE")
        values["memory.max"] = str(limits["memory_bytes"] - limits["memory_bytes"] % page)
        values["memory.swap.max"] = "0"
    if "processes" in limits:
        values["pids.max"] = str(min(limits["processes"], PID_MAX_LIMIT))
    if "cpu_time_ms" in limits:
        values["cpu.stat"] = values["cgroup.kill"] = None
    return values


def scope_command(directory, run_id, limits, argv, environment, gate_fd):
    """Return (scope name, argv) for one gated fixture attempt."""
    name = "%s%s-%s.scope" % (unit_prefix(directory), run_id, uuid.uuid4().hex[:12])
    properties = ["--property=OOMPolicy=stop"]
    if "memory_bytes" in limits:
        properties += ["--property=MemoryMax=%d" % limits["memory_bytes"], "--property=MemorySwapMax=0"]
    if "processes" in limits:
        properties.append("--property=TasksMax=%d" % min(limits["processes"], PID_MAX_LIMIT))
    command = ([SYSTEMD_RUN, "--user", "--scope", "--quiet", "--unit=" + name,
                "--description=maxcode fixture " + run_id] + properties +
               ["--", SHELL, "-c", GATE, "maxcode-limit-gate", str(gate_fd), ENV, "-i"] +
               ["%s=%s" % item for item in sorted(environment.items())] + list(argv))
    return name, command


def watcher_command(scope, cgroup, limit_usec, ready, verdict, environment):
    """Return (unit name, argv) for the CPU watcher service of one scope."""
    name = scope[:-len(".scope")] + "-cpu.service"
    command = ([SYSTEMD_RUN, "--user", "--no-ask-password", "--quiet", "--collect", "--unit=" + name,
                "--description=maxcode CPU watcher for " + scope,
                "--property=Type=exec", "--property=Restart=on-failure", "--property=RestartSec=100ms",
                "--property=StandardOutput=null", "--property=StandardError=null"] +
               ["--setenv=%s=%s" % item for item in sorted(environment.items())] +
               ["--", sys.executable, "-m", "harness_runtime.cpu_watch", "--cgroup", str(cgroup),
                "--limit-usec", str(limit_usec), "--ready", str(ready), "--verdict", str(verdict)])
    return name, command


def scope_directory(pid, name):
    """The scope's control group once process `pid` has joined it, else None."""
    try:
        text = Path("/proc/%d/cgroup" % pid).read_text()
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("0::") and line.endswith("/" + name):
            return _cgroup_directory(line[3:])
    return None


def verify(directory, expected):
    for file, value in expected.items():
        path = directory / file
        if value is None:
            if not os.access(path, os.R_OK if file == "cpu.stat" else os.W_OK):
                return False
            continue
        try:
            actual = path.read_text().strip()
        except FileNotFoundError:
            # Without swap accounting there is no swap to limit.
            if file == "memory.swap.max":
                continue
            return False
        except OSError:
            return False
        if actual != value:
            return False
    return True


def scope_result(name, environment, run=subprocess.run):
    """A finished scope's result, such as 'oom-kill'; resets a failed scope."""
    try:
        result = run([SYSTEMCTL, "--user", "--no-pager", "show", "--property=ActiveState",
                      "--property=Result", name],
                     env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                     close_fds=True, timeout=PROBE_TIMEOUT_SECONDS, check=False)
    except (subprocess.TimeoutExpired, OSError):
        return None
    fields = dict(line.split("=", 1) for line in result.stdout.decode("utf-8", "replace").splitlines() if "=" in line)
    if fields.get("ActiveState") == "failed":
        try:
            run([SYSTEMCTL, "--user", "--no-pager", "reset-failed", name], env=environment,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                timeout=PROBE_TIMEOUT_SECONDS, check=False)
        except (subprocess.TimeoutExpired, OSError):
            pass
    return fields.get("Result")


def _private_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise StorageError("The limits directory must be private to this user (mode 0700)")
    return path


class LimitGate:
    """Supervisor side of one gated fixture launch.

    Raises SupervisorUnitsUnavailable if the manager is unreachable and
    LimitUnavailable for a stored control this code does not enforce.
    """

    def __init__(self, directory, run_id, limits, argv, environment, *, run=subprocess.run):
        unknown = sorted(set(limits) - set(LINUX_CONTROLS))
        if unknown:
            raise LimitUnavailable("This runtime cannot enforce: " + ", ".join(unknown))
        self.environment = manager_environment()
        self.expected = expected_values(limits)
        self.memory = "memory_bytes" in limits
        self.cpu_usec = limits["cpu_time_ms"] * 1000 if "cpu_time_ms" in limits else None
        self._child_environment = dict(environment)
        self._run = run
        read_fd, write_fd = os.pipe()
        self.read_fd: Optional[int] = read_fd
        self.write_fd: Optional[int] = write_fd
        self.name, self.argv = scope_command(directory, run_id, limits, argv, environment, read_fd)
        self.ready: Optional[Path] = None
        self.verdict: Optional[Path] = None
        if self.cpu_usec is not None:
            limits_directory = _private_directory(Path(directory) / "limits")
            self.ready = limits_directory / (self.name + ".ready")
            self.verdict = limits_directory / (self.name + ".cpu")
        self.watcher: Optional[str] = None
        self.cgroup: Optional[Path] = None
        self.deadline: Optional[float] = None
        self.released = False
        self.failure: Optional[str] = None
        self._outcome: Optional[tuple[Optional[str]]] = None

    def started(self):
        if self.read_fd is not None:
            os.close(self.read_fd)
            self.read_fd = None
        self.deadline = time.monotonic() + SCOPE_TIMEOUT_SECONDS

    def poll(self, pid):
        if self.released:
            # Backup for the watcher while this owner lives.
            if self.cpu_usec is not None and self.cgroup is not None:
                if not cpu_watch.enforce(str(self.cgroup), self.cpu_usec, str(self.verdict)):
                    self.cgroup = None
            return
        if self.failure or self.deadline is None:
            return
        late = time.monotonic() >= self.deadline
        directory = scope_directory(pid, self.name)
        if directory is None:
            if late:
                self.failure = "resource_limit_unavailable"
            return
        if not verify(directory, self.expected):
            self.failure = "resource_limit_unavailable"
            return
        if self.cpu_usec is not None:
            if self.watcher is None and not self._start_watcher(directory):
                self.failure = "resource_limit_unavailable"
                return
            if self.ready is None or not self.ready.exists():
                if late:
                    self.failure = "resource_limit_unavailable"
                return
        try:
            if self.write_fd is None:
                return
            os.write(self.write_fd, b"go\n")
        except OSError:
            # The gate already exited; its exit is reported as unavailable.
            return
        self.cgroup = directory
        self.released = True
        self.close()

    def _start_watcher(self, cgroup):
        name, command = watcher_command(self.name, cgroup, self.cpu_usec, self.ready, self.verdict,
                                        self._child_environment)
        try:
            result = self._run(command, env=self.environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, close_fds=True, timeout=COMMAND_TIMEOUT_SECONDS,
                               check=False)
        except (subprocess.TimeoutExpired, OSError):
            return False
        if result.returncode != 0:
            return False
        self.watcher = name
        return True

    def exit_reason(self):
        if not self.released:
            return "resource_limit_unavailable"
        # The runner asks again until output closes; decide once.
        if self._outcome is None:
            if self.verdict is not None and self.verdict.exists():
                reason: Optional[str] = "cpu_time_limit_exceeded"
            else:
                result = scope_result(self.name, self.environment, run=self._run)
                reason = "memory_limit_exceeded" if self.memory and result == "oom-kill" else None
            self._outcome = (reason,)
            for path in (self.ready, self.verdict):
                if path is not None:
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        pass
        return self._outcome[0]

    def close(self):
        for name in ("read_fd", "write_fd"):
            fd = getattr(self, name)
            if fd is not None:
                setattr(self, name, None)
                os.close(fd)
