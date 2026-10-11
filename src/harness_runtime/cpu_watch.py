"""Per-run CPU-time watcher, run as its own systemd user service.

It enforces one fixture scope's cumulative CPU budget even if the run's
supervisor is lost: it reads the scope's cpu.stat and, at the budget, records
a verdict and kills every process in the scope through cgroup.kill. It keeps
no state, so systemd can restart it after a crash.
"""

import argparse
import os
import time

INTERVAL_SECONDS = 0.05


def usage_usec(directory):
    with open(os.path.join(directory, "cpu.stat"), encoding="ascii") as handle:
        for line in handle:
            key, _, value = line.partition(" ")
            if key == "usage_usec":
                return int(value)
    raise OSError("cpu.stat has no usage_usec")


def mark(path):
    """Create an empty private marker once; an existing marker is kept."""
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def enforce(directory, limit_usec, verdict):
    """Kill the group at its budget. Returns False once the group is gone."""
    try:
        used = usage_usec(directory)
    except FileNotFoundError:
        return False
    if used >= limit_usec:
        # Record the verdict before the kill, so the owner sees it after the exit.
        mark(verdict)
        try:
            with open(os.path.join(directory, "cgroup.kill"), "w", encoding="ascii") as handle:
                handle.write("1")
        except FileNotFoundError:
            return False
    return True


def watch(directory, limit_usec, ready, verdict, interval=INTERVAL_SECONDS, sleep=time.sleep):
    try:
        usage_usec(directory)
    except FileNotFoundError:
        return 0
    mark(ready)
    while enforce(directory, limit_usec, verdict):
        sleep(interval)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Enforce one maxcode fixture scope's CPU-time budget")
    parser.add_argument("--cgroup", required=True)
    parser.add_argument("--limit-usec", type=int, required=True)
    parser.add_argument("--ready", required=True)
    parser.add_argument("--verdict", required=True)
    args = parser.parse_args(argv)
    os.umask(0o077)
    return watch(args.cgroup, args.limit_usec, args.ready, args.verdict)


if __name__ == "__main__":
    raise SystemExit(main())
