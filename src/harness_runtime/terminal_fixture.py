"""Fixed, finite diagnostic terminal helper. No command execution or imports from cwd."""

import argparse
import fcntl
import os
import selectors
import signal
import termios
import time


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ready-fd", type=int, required=True)
    parser.add_argument("--lifetime-seconds", type=int, required=True)
    args = parser.parse_args()
    if os.getsid(0) != os.getpid():
        # A sandbox wrapper such as bwrap --new-session may set the session on
        # its own init process instead; claim the session here.
        os.setsid()
    if not 1 <= args.lifetime_seconds <= 60 or os.getsid(0) != os.getpid():
        raise RuntimeError("Invalid fixed terminal launch")
    signal.alarm(args.lifetime_seconds + 5)
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    os.tcsetpgrp(0, os.getpgrp())
    if not all(os.isatty(fd) for fd in range(3)) or os.tcgetpgrp(0) != os.getpid():
        raise RuntimeError("Terminal setup did not establish foreground ownership")

    def interrupt(signum, frame):
        os.write(1, b"interrupt\n")
        os._exit(128 + signum)

    signal.signal(signal.SIGINT, interrupt)
    os.write(args.ready_fd, b"ready\n")
    os.close(args.ready_fd)
    os.write(1, b"terminal ready\n")
    pending = bytearray()
    deadline = time.monotonic() + args.lifetime_seconds
    with selectors.DefaultSelector() as selector:
        selector.register(0, selectors.EVENT_READ)
        while time.monotonic() < deadline:
            if not selector.select(min(0.05, max(0, deadline - time.monotonic()))):
                continue
            data = os.read(0, 4096)
            if not data:
                return
            pending.extend(data)
            if len(pending) > 8192:
                os.write(1, b"input buffer exceeded\n")
                raise SystemExit(2)
            while b"\n" in pending:
                line, _, rest = pending.partition(b"\n")
                pending = bytearray(rest)
                os.write(1, b"input " + bytes(line).hex().encode("ascii") + b"\n")
                if line == b"quit":
                    return
    os.write(1, b"deadline\n")


if __name__ == "__main__":
    main()
