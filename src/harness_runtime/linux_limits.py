"""Linux memory and process limits through a gated systemd user scope.

The fixture starts under `systemd-run --user --scope` behind a shell gate that
waits on a pipe. Before releasing it, the supervisor confirms that the child
joined its scope and that the kernel files hold the requested values. An
unreleased child never runs the fixture, and an owner lost before release
closes the pipe, so the gate exits.
"""

import os
import subprocess
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Optional

from harness_state import StorageError
from .systemd_units import (PROBE_TIMEOUT_SECONDS, SYSTEMCTL, SYSTEMD_RUN, SupervisorUnitsUnavailable,
                            manager_environment, unit_prefix)

PID_MAX_LIMIT = 4194304
SCOPE_TIMEOUT_SECONDS = 10
CGROUP_ROOT = Path("/sys/fs/cgroup")
SHELL, ENV = "/bin/sh", "/usr/bin/env"
# Built-ins only: a small process limit must not refuse the gate itself.
GATE = 'eval "read -r go <&$1" && [ "$go" = go ] || exit 125; eval "exec $1<&-"; shift; exec "$@"'
ENFORCED = ("memory_bytes", "processes")


def _cgroup_directory(path):
    parts = PurePosixPath(path).parts
    if not path.startswith("/") or ".." in parts:
        raise StorageError("Unexpected control group path")
    return CGROUP_ROOT.joinpath(*parts[1:])


def backend_status(run=subprocess.run):
    """(True, None) when this host can enforce memory and process limits."""
    try:
        environment = manager_environment()
    except SupervisorUnitsUnavailable:
        return False, "systemd_user_manager_unavailable"
    if not all(os.access(path, os.X_OK) for path in (SHELL, ENV)):
        return False, "resource_limit_backend_unavailable"
    try:
        result = run([SYSTEMCTL, "--user", "--no-pager", "show", "--property=ControlGroup", "--value"],
                     env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                     close_fds=True, timeout=PROBE_TIMEOUT_SECONDS, check=False)
    except (subprocess.TimeoutExpired, OSError):
        return False, "systemd_user_manager_unavailable"
    path = result.stdout.decode("utf-8", "replace").strip()
    if result.returncode != 0 or not path:
        return False, "systemd_user_manager_unavailable"
    try:
        controllers = (_cgroup_directory(path) / "cgroup.controllers").read_text().split()
    except (OSError, StorageError):
        return False, "cgroup_controllers_unavailable"
    if not {"memory", "pids"} <= set(controllers):
        return False, "cgroup_controllers_unavailable"
    return True, None


def expected_values(limits):
    """The kernel file values that prove each requested limit is in force."""
    values = {}
    if "memory_bytes" in limits:
        page = os.sysconf("SC_PAGE_SIZE")
        values["memory.max"] = str(limits["memory_bytes"] - limits["memory_bytes"] % page)
        values["memory.swap.max"] = "0"
    if "processes" in limits:
        values["pids.max"] = str(min(limits["processes"], PID_MAX_LIMIT))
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
        try:
            actual = (directory / file).read_text().strip()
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


class LimitGate:
    """Supervisor side of one gated fixture launch; raises if the manager is unreachable."""

    def __init__(self, directory, run_id, limits, argv, environment):
        self.environment = manager_environment()
        self.expected = expected_values(limits)
        self.memory = "memory_bytes" in limits
        read_fd, write_fd = os.pipe()
        self.read_fd: Optional[int] = read_fd
        self.write_fd: Optional[int] = write_fd
        self.name, self.argv = scope_command(directory, run_id, limits, argv, environment, read_fd)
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
        if self.released or self.failure or self.deadline is None:
            return
        directory = scope_directory(pid, self.name)
        if directory is None:
            if time.monotonic() >= self.deadline:
                self.failure = "resource_limit_unavailable"
            return
        if not verify(directory, self.expected):
            self.failure = "resource_limit_unavailable"
            return
        try:
            if self.write_fd is None:
                return
            os.write(self.write_fd, b"go\n")
        except OSError:
            # The gate already exited; its exit is reported as unavailable.
            return
        self.released = True
        self.close()

    def exit_reason(self):
        if not self.released:
            return "resource_limit_unavailable"
        # The runner asks again until output closes; query the manager once.
        if self._outcome is None:
            result = scope_result(self.name, self.environment)
            self._outcome = ("memory_limit_exceeded" if self.memory and result == "oom-kill" else None,)
        return self._outcome[0]

    def close(self):
        for name in ("read_fd", "write_fd"):
            fd = getattr(self, name)
            if fd is not None:
                setattr(self, name, None)
                os.close(fd)
