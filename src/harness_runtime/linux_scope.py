"""Opt-in descendant lifetime tracking in a dedicated Linux supervisor.

This is cleanup machinery for trusted commands, not a security boundary. Only
unreaped children of this single-threaded worker authorize pidfd acquisition.
No PID read from durable storage is ever adopted or signalled here.
"""

import ctypes
import os
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from harness_state import StateError

TERM_SECONDS = 0.5
DRAIN_SECONDS = 2.5
MAX_DESCENDANTS = 128
PR_SET_CHILD_SUBREAPER = 36
PR_GET_CHILD_SUBREAPER = 37
WAIT_ALL = 0x40000000  # Linux __WALL includes clone children with other exit signals.


class ScopeUnavailable(StateError):
    code = "linux_scope_unavailable"


class ScopeUncertain(StateError):
    code = "descendant_cleanup_unconfirmed"


def _prctl(option, value):
    libc = ctypes.CDLL(None, use_errno=True)
    call = libc.prctl
    call.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
    call.restype = ctypes.c_int
    if call(option, value, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _subreaper():
    value = ctypes.c_int()
    _prctl(PR_GET_CHILD_SUBREAPER, ctypes.addressof(value))
    return value.value


def _children():
    # A bounded read of this worker's own children, never a system PID scan.
    with open("/proc/self/task/%s/children" % os.getpid(), "r", encoding="ascii") as stream:
        content = stream.read(131073)
    if len(content) > 131072:
        raise ScopeUncertain("The child inventory exceeds the supported bound")
    return {int(pid) for pid in content.split()}


def _no_children():
    # procfs enumeration can omit children during concurrent exits. Only ECHILD
    # from a non-reaping kernel wait over ALL children proves an empty scope.
    try:
        os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT | WAIT_ALL)
    except ChildProcessError:
        return True
    return False


def require_available():
    """Read-only primitive probe; worker setup independently checks ownership."""
    if sys.platform != "linux" or any(not hasattr(os, name) for name in
                                      ("pidfd_open", "waitid", "WNOWAIT", "P_PID", "P_ALL")) or not hasattr(signal, "pidfd_send_signal"):
        raise ScopeUnavailable("Linux subreaper mode requires Linux, pidfds, waitid, and procfs")
    try:
        _subreaper()
        _children()
        _no_children()
        fd = os.pidfd_open(os.getpid(), 0)
        try:
            signal.pidfd_send_signal(fd, 0)
        finally:
            os.close(fd)
    except (OSError, AttributeError, ValueError, ScopeUncertain) as exc:
        raise ScopeUnavailable("Linux descendant tracking primitives are unavailable: " + str(exc)) from exc


def capability():
    try:
        require_available()
    except ScopeUnavailable as exc:
        return {"available": False, "reason_code": exc.code, "message": str(exc)}
    return {"available": True, "reason_code": None,
            "message": "Primitives available; each dedicated worker rechecks before execution"}


@dataclass
class Child:
    pid: int
    fd: int
    resource_id: Optional[str] = None
    term_at: Optional[float] = None
    kill_sent: bool = False


class LinuxScope:
    def __init__(self, owner, *, dedicated_worker=False):
        require_available()
        if not dedicated_worker:
            raise ScopeUnavailable("Subreaper mode requires a dedicated one-run supervisor process")
        try:
            if (signal.getsignal(signal.SIGCHLD) not in (signal.SIG_DFL, signal.SIG_IGN) or
                    len(list(Path("/proc/self/task").iterdir())) != 1 or _children() or not _no_children()):
                raise ScopeUnavailable("The supervisor must have one thread, no children, and no SIGCHLD handler")
            # Resetting the disposition also clears inherited SA_NOCLDWAIT.
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
            self.previous = _subreaper()
            _prctl(PR_SET_CHILD_SUBREAPER, 1)
        except OSError as exc:
            raise ScopeUnavailable("Unable to establish Linux descendant ownership") from exc
        self.owner = owner
        self.children = {}
        self.drain_started = None
        self.adopted = 0

    def begin(self):
        if self.children or _children() or not _no_children():
            raise ScopeUncertain("The previous command's execution scope is not empty")
        self.drain_started = None
        self.adopted = 0

    @staticmethod
    def _write(persist, action, *args, **kwargs):
        try:
            return action(*args, **kwargs)
        except Exception:
            if persist:
                raise
            # Emergency cleanup attempts records, but storage cannot block it.

    def _service(self, origin_resource_id, *, persist, force_kill=False):
        for pid, child in list(self.children.items()):
            if child.resource_id is None:
                child.resource_id = self._write(persist, self.owner.store.process_adopt,
                                               self.owner.task_id, self.owner.owner, origin_resource_id, pid)
            reaped, status = os.waitpid(pid, os.WNOHANG | WAIT_ALL)
            if reaped:
                os.close(child.fd)
                del self.children[pid]
                if child.resource_id:
                    self._write(persist, self.owner.update, child.resource_id, "exited", pid=pid,
                                exit_code=os.waitstatus_to_exitcode(status))
                continue
            if force_kill:
                if child.resource_id:
                    self._write(False, self.owner.update, child.resource_id, "stopping",
                                reason="descendant_cleanup_unconfirmed")
                self._signal(child, signal.SIGKILL)
                child.kill_sent = True
                continue
            if child.term_at is None:
                if child.resource_id:
                    self.owner.update(child.resource_id, "stopping", reason="descendant_cleanup")
                self._signal(child, signal.SIGTERM)
                child.term_at = time.monotonic()
            if not child.kill_sent and time.monotonic() - child.term_at >= TERM_SECONDS:
                self._signal(child, signal.SIGKILL)
                child.kill_sent = True

    def step(self, origin_resource_id, *, persist=True):
        """Nonblocking drain step, called only after the Popen root was reaped.

        TERM then KILL all adopted descendants, including further generations
        orphaned by cleanup. One deadline and adoption cap apply to this command.
        Output collection and cancellation polling continue between steps.
        Emergency callers use persist=False for best-effort writes and immediate
        KILL; the emergency loop owns its separate deadline.
        """
        now = time.monotonic()
        if self.drain_started is None:
            self.drain_started = now
        for pid in sorted(_children()):
            if pid in self.children:
                continue
            if self.adopted >= MAX_DESCENDANTS:
                raise ScopeUncertain("The descendant adoption limit was reached")
            # WNOWAIT retains a zombie, preventing PID reuse until we acquire its
            # pidfd. Dedicated single-threaded ownership excludes another reaper.
            os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT | WAIT_ALL)
            child = Child(pid, os.pidfd_open(pid, 0))
            self.children[pid] = child  # Retain authority even if persistence fails.
            self.adopted += 1
        self._service(origin_resource_id, persist=persist, force_kill=not persist)
        if not self.children and not _children() and _no_children():
            return True
        if time.monotonic() - self.drain_started >= DRAIN_SECONDS:
            raise ScopeUncertain("Descendant termination was not confirmed before the cleanup deadline")
        return False

    @staticmethod
    def _signal(child, sig):
        try:
            signal.pidfd_send_signal(child.fd, sig)
        except (ProcessLookupError, PermissionError):
            # Only waitpid plus an empty inventory establishes completion.
            pass

    def close(self):
        for child in self.children.values():
            os.close(child.fd)
        self.children.clear()
        _prctl(PR_SET_CHILD_SUBREAPER, self.previous)

    def emergency_cleanup(self, origin_resource_id):
        """Best effort after a monitor/storage fault; never asserts durable empty."""
        # A separate bounded KILL-only pass must still run when the normal drain
        # exhausted its deadline. New generations can become ours during it.
        deadline = time.monotonic() + DRAIN_SECONDS
        while True:
            # Even if discovery or persistence failed, already-acquired handles
            # still authorize cleanup. Reap before another inventory attempt.
            try:
                self._service(origin_resource_id, persist=False, force_kill=True)
            except OSError:
                pass
            try:
                if self.step(origin_resource_id, persist=False):
                    return
            except (OSError, ScopeUncertain):
                pass
            if time.monotonic() >= deadline:
                return
            time.sleep(0.02)
