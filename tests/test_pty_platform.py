"""F3 mechanism probes, not evidence of durable/runtime PTY integration.

All launches use a fixed test fixture in disposable state. In particular, this
helper must not be imported by the runtime as a process or input broker.
"""

import errno
import fcntl
import json
import os
import selectors
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import tty
import unittest
from pathlib import Path


class PtyProbe:
    def __init__(self, directory, mode, *, foreign_fd=None):
        self.directory = Path(directory)
        self.mode = mode
        self.marker = self.directory / "marker"
        self.records = []
        self.pending = bytearray()
        self.eof = None
        self.master, slave = os.openpty()
        try:
            os.set_blocking(self.master, False)
            tty.setraw(slave, termios.TCSANOW)
            attributes = termios.tcgetattr(slave)
            attributes[3] |= termios.ISIG
            attributes[6][termios.VINTR] = b"\x03"
            disabled = bytes([os.fpathconf(slave, "PC_VDISABLE")])
            attributes[6][termios.VQUIT] = disabled
            attributes[6][termios.VSUSP] = disabled
            termios.tcsetattr(slave, termios.TCSANOW, attributes)
            self.resize(24, 80)
            command = [sys.executable, "-I", str(Path(__file__).with_name("pty_platform_worker.py")),
                       mode, "--marker", str(self.marker)]
            if foreign_fd is not None:
                info = os.fstat(foreign_fd)
                command.extend(["--foreign-fd", str(foreign_fd), "--foreign-device", str(info.st_dev),
                                "--foreign-inode", str(info.st_ino)])
            self.child = subprocess.Popen(
                command, stdin=slave, stdout=slave, stderr=slave, cwd=directory,
                env={"PATH": os.defpath, "LANG": "C.UTF-8"},
                start_new_session=True, close_fds=True)
        except BaseException:
            self.close_master()
            raise
        finally:
            os.close(slave)

    def resize(self, rows, columns):
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))

    def close_master(self):
        if self.master is not None:
            os.close(self.master)
            self.master = None

    def close(self):
        # Release the finite descendant fixture without targeting a saved PID.
        self.marker.touch(exist_ok=True)
        try:
            if self.child.poll() is None:
                self.child.kill()
            self.child.wait(timeout=5)
            if self.mode == "descendant" and any(item["kind"] == "ready" for item in self.records):
                self.file_record("descendant-finished.json")
        finally:
            self.close_master()

    def file_record(self, name):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                return json.loads((self.directory / name).read_text(encoding="ascii"))
            except (FileNotFoundError, json.JSONDecodeError):
                time.sleep(0.01)
        raise AssertionError("Missing descendant observation: " + name)

    def read_once(self, seconds=0.05):
        if self.eof is not None:
            return
        with selectors.DefaultSelector() as selector:
            selector.register(self.master, selectors.EVENT_READ)
            if not selector.select(seconds):
                return
        try:
            data = os.read(self.master, 4096)
        except BlockingIOError:
            return
        except OSError as exc:
            if exc.errno != errno.EIO:
                raise
            self.eof = "EIO"
            return
        if not data:
            self.eof = "zero_read"
            return
        self.pending.extend(data)
        if len(self.pending) > 16384:
            raise AssertionError("Probe output exceeds the finite record buffer")
        while b"\n" in self.pending:
            line, _, rest = self.pending.partition(b"\n")
            self.pending = bytearray(rest)
            self.records.append(json.loads(line))

    def record(self, kind, *, seconds=5):
        deadline = time.monotonic() + seconds
        while True:
            found = next((item for item in self.records if item["kind"] == kind), None)
            if found is not None:
                return found
            if self.eof is not None or time.monotonic() >= deadline:
                raise AssertionError("Missing PTY record %s: %r" % (kind, self.records))
            self.read_once()

    def write(self, data):
        if not 1 <= len(data) <= 4096:
            raise AssertionError("The probe writes at most 4096 bytes at a time")
        offset = 0
        deadline = time.monotonic() + 2
        while offset < len(data):
            if time.monotonic() >= deadline:
                raise AssertionError("PTY probe input deadline expired after %s bytes" % offset)
            try:
                offset += os.write(self.master, data[offset:])
            except BlockingIOError:
                self.read_once()

    def drain(self):
        deadline = time.monotonic() + 5
        while self.eof is None and time.monotonic() < deadline:
            self.read_once()
        if self.eof is None or self.pending:
            raise AssertionError("PTY output did not reach a complete EOF")
        return self.child.wait(timeout=5)


@unittest.skipUnless(sys.platform in ("linux", "darwin"), "Native Linux/macOS PTY probe")
class PtyPlatformTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-pty-probe-")
        self.addCleanup(self.temp.cleanup)

    def launch(self, mode="echo", **kwargs):
        probe = PtyProbe(self.temp.name, mode, **kwargs)
        self.addCleanup(probe.close)
        return probe

    def test_fresh_helper_has_controlling_terminal_and_owns_foreground_group(self):
        probe = self.launch()
        ready = probe.record("ready")
        self.assertEqual([ready[key] for key in ("pid", "session", "group", "foreground")],
                         [probe.child.pid] * 4)
        self.assertNotEqual(ready["session"], os.getsid(0))
        self.assertEqual(ready["stdio_tty"], [True, True, True])
        self.assertTrue(ready["controlling_terminal"])
        self.assertEqual(ready["size"], [24, 80])
        probe.write(b"quit\n")
        self.assertEqual(probe.drain(), 0)

    def test_binary_input_is_exact_without_echo_or_newline_conversion(self):
        probe = self.launch()
        probe.record("ready")
        payload = b"\x00\xff\x04\x1b[31m\rpayload"
        probe.write(payload + b"\n")
        self.assertEqual(probe.record("input")["hex"], payload.hex())
        probe.write(b"quit\n")
        self.assertEqual(probe.drain(), 0)
        self.assertEqual([item["kind"] for item in probe.records], ["ready", "input", "input"])

    def test_explicit_interrupt_byte_reaches_fixture_foreground_group(self):
        probe = self.launch()
        probe.record("ready")
        probe.write(b"\x03")
        self.assertEqual(probe.record("interrupt")["signal"], signal.SIGINT)
        self.assertEqual(probe.drain(), 128 + signal.SIGINT)
        self.assertNotIn("input", [item["kind"] for item in probe.records])

    def test_window_change_reaches_child_as_sigwinch(self):
        probe = self.launch()
        probe.record("ready")
        probe.resize(37, 103)
        self.assertEqual(probe.record("resize")["size"], [37, 103])
        probe.write(b"quit\n")
        self.assertEqual(probe.drain(), 0)

    def test_nonreading_child_produces_nonblocking_input_backpressure(self):
        probe = self.launch("hold")
        probe.record("ready")
        written = 0
        blocked = False
        deadline = time.monotonic() + 2
        while written < 2 * 1024 * 1024 and time.monotonic() < deadline:
            try:
                written += os.write(probe.master, b"x" * 4096)
            except BlockingIOError:
                blocked = True
                break
        self.assertGreater(written, 0)
        self.assertTrue(blocked, "The selected platform must expose a finite nonblocking queue")
        self.assertIsNone(probe.child.poll())

    def test_merged_stdout_stderr_are_drained_before_native_eof(self):
        probe = self.launch("exit")
        self.assertEqual(probe.drain(), 0)
        self.assertEqual([item["kind"] for item in probe.records], ["ready", "stdout", "stderr"])
        self.assertIn(probe.eof, ("EIO", "zero_read"))

    def test_closing_the_owned_master_hangs_up_the_fixture(self):
        probe = self.launch()
        probe.record("ready")
        probe.close_master()
        self.assertEqual(probe.child.wait(timeout=5), 128 + signal.SIGHUP)
        self.assertEqual(probe.marker.read_text(encoding="ascii"), "hangup")

    def test_root_exit_and_terminal_eof_do_not_prove_descendant_completion(self):
        probe = self.launch("descendant")
        probe.record("ready")
        self.assertEqual(probe.child.wait(timeout=5), 0)
        self.assertEqual(probe.file_record("descendant-observed.json"),
                         {"slave_open": True, "parent_exited": True})
        probe.read_once(seconds=0.05)
        if sys.platform == "darwin":
            # Darwin revokes terminal I/O at session-leader exit even though
            # the ignoring descendant still runs and retains the slave fd.
            self.assertEqual(probe.eof, "zero_read")
        else:
            self.assertIsNone(probe.eof)
        probe.marker.touch()
        descendant = probe.file_record("descendant-finished.json")
        self.assertEqual(probe.drain(), 0)
        if sys.platform == "darwin":
            self.assertEqual(descendant["write_errno"], errno.EIO)
        else:
            self.assertIsNone(descendant["write_errno"])
            self.assertEqual(probe.record("descendant_released")["kind"], "descendant_released")

    def test_inheritable_parent_control_descriptor_does_not_reach_fixture(self):
        descriptor = os.open(Path(self.temp.name) / "private-control.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, descriptor)
        os.set_inheritable(descriptor, True)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        probe = self.launch(foreign_fd=descriptor)
        self.assertFalse(probe.record("ready")["foreign_descriptor_leaked"])
        probe.write(b"quit\n")
        self.assertEqual(probe.drain(), 0)
        # Child exit cannot release the original parent's lock.
        contender = os.open(Path(self.temp.name) / "private-control.lock", os.O_RDWR)
        try:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(contender)


if __name__ == "__main__":
    unittest.main()
