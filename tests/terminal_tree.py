"""Finite escaped descendant retaining a real PTY, only for Linux scope tests."""

import argparse
import fcntl
import os
import signal
import termios
import time


parser = argparse.ArgumentParser()
parser.add_argument("--ready-fd", type=int, required=True)
parser.add_argument("--lifetime-seconds", type=int, required=True)
args = parser.parse_args()
signal.alarm(10)
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
os.tcsetpgrp(0, os.getpgrp())
signal.signal(signal.SIGHUP, signal.SIG_IGN)
reader, writer = os.pipe()
if os.fork() == 0:
    signal.alarm(3)
    os.setsid()
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.close(args.ready_fd)
    os.close(reader)
    os.write(writer, b"1")
    os.close(writer)
    while True:
        time.sleep(.05)
os.close(writer)
assert os.read(reader, 1) == b"1"
os.close(reader)
os.write(args.ready_fd, b"ready\n")
os.close(args.ready_fd)
os.write(1, b"root exiting with a descendant\n")
os._exit(0)
