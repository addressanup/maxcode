"""Trusted local control. No remote listener, arbitrary commands, or agent input."""

import os
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from harness_state import IncompatibleStore, StorageError
from .store import ACTIVE, TaskStore


def require_platform():
    if sys.platform not in ("linux", "darwin"):
        raise IncompatibleStore("Diagnostic supervision requires Linux or macOS")


def private_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise StorageError("Runtime files must be regular, owned by this user, and mode 0600")


def default_state_directory():
    base = os.environ.get("XDG_STATE_HOME") or "~/.local/state"
    return Path(base).expanduser().absolute() / "maxcode"


def state_directory(path=None, *, create=True):
    require_platform()
    directory = default_state_directory() if path is None else Path(path).expanduser().absolute()
    if create:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise StorageError("State directory must be a private directory owned by this user (mode 0700)")
    directory = directory.resolve()
    for name in ("state.sqlite3", "state.sqlite3-wal", "state.sqlite3-shm"):
        path = directory / name
        if path.exists() or path.is_symlink():
            try:
                private_file(path)
            except FileNotFoundError:
                # SQLite can remove a sidecar when another connection closes.
                if name == "state.sqlite3":
                    raise
    return directory


class RunLease:
    """In-memory evidence of a held run lock, never a portable credential."""

    def __init__(self, directory, run_id):
        self.directory = directory
        self.run_id = run_id
        self.pid = os.getpid()
        self._active = True

    @property
    def active(self):
        # A fork inherits memory/descriptors, not this broker's control authority.
        return self._active and self.pid == os.getpid()

    def __bool__(self):
        return self.active


@contextmanager
def owner_lock(directory, run_id):
    # IDs come from the database, but validate before constructing a filename.
    if not run_id.startswith("run-") or len(run_id) != 36 or any(c not in "0123456789abcdef" for c in run_id[4:]):
        raise StorageError("Invalid run identity for supervisor lock")
    with _file_lock(directory / (run_id + ".lock")) as acquired:
        if not acquired:
            yield None
            return
        lease = RunLease(directory, run_id)
        try:
            yield lease
        finally:
            # Invalidate in-memory authority before releasing the OS lock.
            lease._active = False


@contextmanager
def service_lock(directory, *, wait_seconds=0):
    with _file_lock(directory / "queue-service.lock", wait_seconds=wait_seconds) as acquired:
        yield acquired


@contextmanager
def _file_lock(path, *, wait_seconds=0):
    import fcntl
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        private_file(path)
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(min(0.01, max(0, deadline - time.monotonic())))
        acquiring_pid = os.getpid()
        try:
            yield True
        finally:
            # Forked descriptors share the lock. A child's context unwind may
            # close its copy, but must not unlock the live parent's ownership.
            if os.getpid() == acquiring_pid:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
    # Never unlink a lock file: replacing its inode would allow two owners.


def child_environment():
    # The fixed fixture needs no provider credentials or project environment.
    return {"PATH": os.defpath, "LANG": "C.UTF-8", "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": str(Path(__file__).resolve().parent.parent)}


class Runtime:
    def __init__(self, directory=None, *, read_only=False):
        self.directory = state_directory(directory, create=not read_only)
        self.store = TaskStore(self.directory / "state.sqlite3", read_only=read_only)

    def status(self, task_id):
        snapshot = self.store.get(task_id)
        if self.store.database.read_only:
            return snapshot
        if snapshot["run_state"] in ACTIVE:
            with owner_lock(self.directory, snapshot["run_id"]) as acquired:
                if acquired:
                    snapshot = self.store.interrupt(task_id)
                else:
                    snapshot = self.store.get(task_id)
        return snapshot

    def launch(self, task_id):
        if self.store.database.read_only:
            raise StorageError("Read-only runtime access cannot launch execution")
        snapshot = self.status(task_id)
        if snapshot["run_state"] != "queued":
            return None
        # Losing the client before this call leaves a queued task. A later attach
        # may dispatch it. Losing the owner after claim never repeats execution.
        return subprocess.Popen(
            [sys.executable, "-m", "harness_runtime.supervisor", "--state-dir", str(self.directory),
             "--task-id", task_id], cwd=str(self.directory), env=child_environment(),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, close_fds=True)

    def reconcile_active(self):
        for task_id in self.store.active_task_ids():
            self.status(task_id)
