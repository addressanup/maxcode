"""Finite native PTY feasibility fixture; never an application entry point.

The test owner has already exec'd this fresh interpreter with a new session and
the slave on 0/1/2. No Python preexec callback or forkpty runs in that owner.
"""

import argparse
import fcntl
import json
import os
import signal
import struct
import termios
import time
from pathlib import Path


def emit(kind, *, fd=1, **fields):
    os.write(fd, json.dumps({"kind": kind, **fields}).encode("ascii") + b"\n")


def size():
    return list(struct.unpack("HHHH", fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8))[:2])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("echo", "hold", "exit", "descendant"))
    parser.add_argument("--marker", type=Path, required=True)
    parser.add_argument("--foreign-fd", type=int, default=-1)
    parser.add_argument("--foreign-device", type=int, default=-1)
    parser.add_argument("--foreign-inode", type=int, default=-1)
    args = parser.parse_args()
    signal.alarm(15)
    if os.getsid(0) != os.getpid():
        raise RuntimeError("The probe requires a fresh session leader")
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    os.tcsetpgrp(0, os.getpgrp())

    def interrupted(signum, frame):
        emit("interrupt", signal=signum)
        os._exit(128 + signum)

    def resized(signum, frame):
        emit("resize", size=size())

    def hangup(signum, frame):
        args.marker.write_text("hangup", encoding="ascii")
        os._exit(128 + signum)

    signal.signal(signal.SIGINT, interrupted)
    signal.signal(signal.SIGWINCH, resized)
    signal.signal(signal.SIGHUP, hangup)
    with open("/dev/tty", "rb", buffering=0) as controlling:
        has_controlling_terminal = os.tcgetpgrp(controlling.fileno()) == os.getpgrp()
    try:
        info = os.fstat(args.foreign_fd)
        leaked = (info.st_dev, info.st_ino) == (args.foreign_device, args.foreign_inode)
    except OSError:
        leaked = False
    ready = {"pid": os.getpid(), "session": os.getsid(0), "group": os.getpgrp(),
             "foreground": os.tcgetpgrp(0), "stdio_tty": [os.isatty(fd) for fd in range(3)],
             "controlling_terminal": has_controlling_terminal, "size": size(),
             "foreign_descriptor_leaked": leaked}

    if args.mode == "descendant":
        # The root may exit while an actual child still has every slave fd.
        # Ignore the session-leader hangup before forking to avoid a setup race.
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        parent = os.getpid()
        reader, writer = os.pipe()
        descendant = os.fork()
        if descendant == 0:
            signal.alarm(15)
            os.close(reader)
            os.write(writer, b"1")
            os.close(writer)
            observed = False
            while not args.marker.exists():
                if not observed and os.getppid() != parent:
                    # Evidence from the still-running descendant itself, not a
                    # PID lookup by the test owner. The slave fd is still open
                    # even on platforms which revoke terminal I/O at root exit.
                    # fstat can fail for a revoked Darwin tty vnode even
                    # though its descriptor slot remains allocated.
                    fcntl.fcntl(0, fcntl.F_GETFD)
                    args.marker.with_name("descendant-observed.json").write_text(
                        json.dumps({"slave_open": True, "parent_exited": True}), encoding="ascii")
                    observed = True
                time.sleep(0.01)
            error = None
            try:
                emit("descendant_released")
            except OSError as exc:
                error = exc.errno
            args.marker.with_name("descendant-finished.json").write_text(
                json.dumps({"write_errno": error}), encoding="ascii")
            os._exit(0)
        os.close(writer)
        if os.read(reader, 1) != b"1":
            raise RuntimeError("The descendant did not acquire its slave handles")
        os.close(reader)
        emit("ready", **ready)
        os._exit(0)

    emit("ready", **ready)
    if args.mode == "exit":
        emit("stdout")
        emit("stderr", fd=2)
        return
    if args.mode == "hold":
        while True:
            signal.pause()
    pending = bytearray()
    while True:
        data = os.read(0, 4096)
        if not data:
            return
        pending.extend(data)
        if len(pending) > 8192:
            raise RuntimeError("Probe input exceeds its finite buffer")
        while b"\n" in pending:
            line, _, rest = pending.partition(b"\n")
            pending = bytearray(rest)
            emit("input", hex=bytes(line).hex())
            if line == b"quit":
                return


if __name__ == "__main__":
    main()
