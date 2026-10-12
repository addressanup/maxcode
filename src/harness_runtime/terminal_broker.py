"""Supervisor-local PTY handles for one fixed diagnostic fixture attempt."""

import errno
import fcntl
import shutil
import os
import struct
import subprocess
import sys
import termios
import time
import tty
from pathlib import Path

from harness_state import Conflict
from .broker import _ProcessBroker
from .control import child_environment
from .processes import ProcessStopped
from .terminal_state import decode_input


class TerminalBroker(_ProcessBroker):
    _purpose = "terminal_fixture"
    _fixture_path = Path(__file__).with_name("terminal_fixture.py")

    def __init__(self, owner, lease):
        super().__init__(owner, lease)
        self._master = self._slave = self._ready_reader = self._ready_writer = None
        self._stream = None
        self._ready = False
        self._ready_bytes = b""
        self._setup_deadline = 0.0
        self._failure = None
        terminal = self._require_owner().get("terminal")
        if terminal is None:
            raise Conflict("This run has no admitted terminal profile")
        self._terminal_id = terminal["terminal_id"]

    def _terminal_owner(self):
        snapshot = self._require_owner()
        terminal = snapshot.get("terminal")
        if (terminal is None or terminal["terminal_id"] != self._terminal_id or
                (self._binding is not None and terminal["process_resource_id"] != self._binding.resource_id)):
            raise Conflict("The terminal no longer matches the retained owner binding")
        return snapshot

    def run_terminal(self, cwd):
        config = self._terminal_owner()["config"]
        if config["fixture"] != "terminal" or self._used:
            raise Conflict("The terminal broker accepts one fixed terminal attempt")
        if self._limits:
            # Admission rejects these; never run a limited request without its limits.
            raise ProcessStopped("resource_limit_unavailable")
        try:
            self._master, self._slave = os.openpty()
            os.set_blocking(self._master, False)
            tty.setraw(self._slave, termios.TCSANOW)
            attributes = termios.tcgetattr(self._slave)
            attributes[3] |= termios.ISIG
            attributes[6][termios.VINTR] = b"\x03"
            disabled = bytes([os.fpathconf(self._slave, "PC_VDISABLE")])
            attributes[6][termios.VQUIT] = disabled
            attributes[6][termios.VSUSP] = disabled
            termios.tcsetattr(self._slave, termios.TCSANOW, attributes)
            fcntl.ioctl(self._slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
            self._stream = os.fdopen(self._master, "rb", buffering=0)
            self._ready_reader, self._ready_writer = os.pipe()
            os.set_blocking(self._ready_reader, False)
            argv = (sys.executable, "-I", str(self._fixture_path),
                    "--lifetime-seconds", str(config["lifetime_seconds"]), "--ready-fd", str(self._ready_writer))
            environment = child_environment()
            if self._sandbox:
                argv, environment, cwd = self._sandboxed(argv, environment, cwd)
            try:
                return self._run(argv, cwd=cwd, env=environment, timeout=config["lifetime_seconds"] + 5,
                                 merge_stderr=True, on_start=self._started, on_output=self._output)
            finally:
                if self._run_tmp:
                    shutil.rmtree(self._run_tmp, ignore_errors=True)
        finally:
            if self._stream is not None:
                self._stream.close()
                self._master = None
            self._close_fds()
            self._closed = True

    def _close_fds(self):
        for name in ("_master", "_slave", "_ready_reader", "_ready_writer"):
            fd = getattr(self, name)
            if fd is not None:
                setattr(self, name, None)
                os.close(fd)

    def spawn(self, resource_id):
        self._terminal_owner()
        self._require_resource(resource_id)
        if self._process is not None or self._ready_writer is None or self._slave is None:
            raise Conflict("The terminal broker already holds this process")
        self._process = subprocess.Popen(
            self._argv, cwd=str(self._cwd), env=self._environment,
            stdin=self._slave, stdout=self._slave, stderr=self._slave,
            start_new_session=True, close_fds=True, pass_fds=(self._ready_writer,))
        # The shared monitor owns/drains this stream exactly like its pipe
        # streams. PTY-specific reads and input remain behind this broker.
        self._process.stdout = self._stream
        return self._process

    def _started(self, pid):
        # These closes happen after the runner has retained the child, so any
        # failure still crosses its emergency-cleanup path.
        for name in ("_slave", "_ready_writer"):
            fd = getattr(self, name)
            setattr(self, name, None)
            os.close(fd)
        self._setup_deadline = time.monotonic() + 5

    def poll_io(self):
        self._terminal_owner()
        if self._process is None:
            raise Conflict("No retained child permits terminal I/O")
        if not self._ready and self._failure is None:
            if self._ready_reader is None:
                raise Conflict("No retained readiness channel")
            try:
                data = os.read(self._ready_reader, 16)
            except BlockingIOError:
                data = None
            if data is not None:
                self._ready_bytes += data
                if self._ready_bytes == b"ready\n":
                    self._owner.store.started(self._owner.task_id, self._token, self._process.pid,
                                              expected_generation=self._generation)
                    self._ready = True
                    os.close(self._ready_reader)
                    self._ready_reader = None
                elif not data or len(self._ready_bytes) >= 6:
                    self._failure = "terminal_setup_failed"
            if not self._ready and time.monotonic() >= self._setup_deadline:
                self._failure = "terminal_setup_timeout"
        if not self._ready or self._failure is not None or self._process.poll() is not None:
            return
        request = self._owner.store.terminals.begin_input(
            self._owner.task_id, self._token, expected_generation=self._generation)
        if request is None:
            return
        # The durable dispatch decision wins or loses against cancellation
        # before the single OS write. A lost result must never retry this write.
        self._require_owner()
        reason = None
        try:
            count = self._write_input(decode_input(request["data_base64"]))
        except BlockingIOError:
            count, reason = 0, "terminal_backpressure"
        except OSError:
            count, reason = None, "terminal_write_unknown"
            self._failure = reason
        self._owner.store.terminals.finish_input(
            self._owner.task_id, self._token, request["operation_id"], count,
            reason=reason, expected_generation=self._generation)

    def _write_input(self, data):
        self._terminal_owner()
        if self._master is None or not self._ready:
            raise Conflict("No ready retained master authorizes input")
        return os.write(self._master, data)

    def read_output(self, fd, size):
        self._terminal_owner()
        if fd != self._master:
            raise Conflict("No retained master authorizes this read")
        try:
            data = os.read(fd, size)
        except OSError as exc:
            if exc.errno != errno.EIO:
                raise
            data = b""
        if not data:
            self._owner.store.terminals.eof(self._owner.task_id, self._token,
                                            expected_generation=self._generation)
        return data

    def stop_reason(self):
        return super().stop_reason() or self._failure

    def exit_reason(self):
        # The child may exit during select(), after the first readiness poll.
        # EOF plus a zero exit code cannot replace a successful setup handshake.
        self.poll_io()
        return self._failure or (None if self._ready else "terminal_setup_unconfirmed")

    def _output(self, data):
        self._require_owner()
        self._owner.store.append_output(self._owner.task_id, self._token, data,
                                        expected_generation=self._generation)
