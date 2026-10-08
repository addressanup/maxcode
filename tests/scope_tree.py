"""Finite synthetic descendants, executed only by Linux ownership tests."""

import json
import os
import signal
import sys
import time
from pathlib import Path


scenario, directory, lifetime = sys.argv[1], Path(sys.argv[2]), float(sys.argv[3])
signal.alarm(20)


def record_self(kind):
    start = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
    (directory / ("child-%s.json" % os.getpid())).write_text(
        json.dumps({"pid": os.getpid(), "start": start, "kind": kind}))


def graceful_root(signum, frame):
    time.sleep(0.45)
    os._exit(0)


def graceful_child(signum, frame):
    time.sleep(0.1)
    (directory / "graceful-child-exited").touch()
    os._exit(0)


read_fd, write_fd = os.pipe()
first = os.fork()
if first:
    os.close(write_fd)
    os.read(read_fd, 1)
    os.close(read_fd)
    if scenario == "double":
        os.waitpid(first, 0)
    if scenario in ("graceful", "chain_active"):
        signal.signal(signal.SIGTERM, graceful_root)
    (directory / "root-ready").write_text(str(os.getpid()))
    if scenario in ("active", "graceful", "chain_active"):
        time.sleep(lifetime)
    if scenario == "deadline":
        print("git version 2.40.0", flush=True)
    os._exit(0)

signal.alarm(20)  # Alarms are not inherited across fork.
os.setsid()
if scenario.startswith("chain"):
    for depth in range(29):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        record_self("generation-%s" % depth)
        if os.fork():
            os.close(1)
            os.close(2)
            time.sleep(lifetime)
            os._exit(0)
        signal.alarm(20)
        os.setsid()
if scenario in ("tree", "double", "graceful_leaf"):
    second = os.fork()
    if second:
        if scenario == "double":
            os._exit(0)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        record_self("middle")
        time.sleep(lifetime)
        os._exit(0)
    signal.alarm(20)
    os.setsid()

os.close(read_fd)
if scenario != "detached":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if scenario == "graceful_leaf":
    signal.signal(signal.SIGTERM, graceful_child)
if scenario == "pipe":
    print("detached descendant output", flush=True)
else:
    os.close(1)
    os.close(2)
record_self("leaf")
os.write(write_fd, b"1")
os.close(write_fd)
time.sleep(lifetime)
os._exit(0)
