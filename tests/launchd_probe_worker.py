"""Finite foreground fixture for native manager probes, never runtime code."""

import argparse
import fcntl
import json
import os
import signal
import time
import uuid
from pathlib import Path


def write_record(path, record):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(record), encoding="ascii")
    temporary.replace(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    # A lost test client must not leave a worker running without a deadline.
    signal.alarm(45)
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    identity = {"instance_id": uuid.uuid4().hex, "pid": os.getpid()}
    with (args.directory / "starts.jsonl").open("a", encoding="ascii") as starts:
        starts.write(json.dumps(identity) + "\n")
        starts.flush()
    with (args.directory / "owner.lock").open("a") as lease:
        # A second launch is recorded above even when the fixture lock rejects it.
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        sequence = 0
        deadline = time.monotonic() + 40
        while not stopping and time.monotonic() < deadline:
            if (args.directory / "fail").exists():
                os._exit(23)
            if (args.directory / "stop").exists():
                break
            sequence += 1
            write_record(args.directory / "heartbeat.json", {**identity, "sequence": sequence})
            time.sleep(0.05)
        write_record(args.directory / "exit.json", {**identity, "reason": "fixture_stopped"})


if __name__ == "__main__":
    main()
