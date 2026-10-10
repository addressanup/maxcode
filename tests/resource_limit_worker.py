"""Finite POSIX limit probes; never imported or launched by the runtime.

Only this fresh interpreter and its fixed child fixtures lower their limits.
There is no arbitrary command, resource amount, PID or destination argument.
"""

import argparse
import errno
import json
import os
import resource
import signal
import subprocess
import sys
import time
from pathlib import Path


MIB = 1024 * 1024
WORKER = str(Path(__file__).resolve())


def emit(kind, **fields):
    print(json.dumps({"kind": kind, **fields}, sort_keys=True), flush=True)


def lower_limit(which, soft, hard):
    original = resource.getrlimit(which)
    if any(old != resource.RLIM_INFINITY and new > old
           for old, new in zip(original, (soft, hard))):
        raise RuntimeError("Probe would relax an inherited limit")
    resource.setrlimit(which, (soft, hard))
    effective = resource.getrlimit(which)
    if effective != (soft, hard):
        raise RuntimeError("Probe limit did not match its request")
    return effective


def burn(seconds):
    start = time.process_time()
    while time.process_time() - start < seconds:
        # Finite CPU work, with the elapsed CPU clock independent of wall load.
        sum(range(1000))
    return time.process_time() - start


def child(mode):
    process = subprocess.Popen(
        [sys.executable, "-I", WORKER, mode], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True,
        env={"PATH": os.defpath, "LANG": "C", "PYTHONDONTWRITEBYTECODE": "1"})
    try:
        output, error = process.communicate(timeout=10)
        if process.returncode or error or len(output) > 4096:
            raise RuntimeError("Fixed child failed: %r, %r" % (process.returncode, error))
        return json.loads(output)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


def cpu_tree():
    effective = lower_limit(resource.RLIMIT_CPU, 2, 2)
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    children = [child("cpu-child") for _ in range(3)]
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    emit("cpu-tree", effective=effective, children=children,
         reaped_child_cpu_seconds=(after.ru_utime + after.ru_stime -
                                   before.ru_utime - before.ru_stime))


def peak_rss_bytes():
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return value if sys.platform == "darwin" else value * 1024


def resident_bytes():
    if sys.platform != "linux":
        return None
    for line in Path("/proc/self/smaps_rollup").read_text(encoding="ascii").splitlines():
        fields = line.split()
        if fields and fields[0] == "Rss:" and len(fields) == 3 and fields[2] == "kB":
            return int(fields[1]) * 1024
    raise RuntimeError("Linux probe requires the smaps_rollup resident-byte observation")


def memory():
    peak_before = peak_rss_bytes()
    resident_before = resident_bytes()
    # The high-water mark may exceed current residency, including after exec.
    # Linux's proc observation supplies the baseline for new resident growth.
    before = peak_before if resident_before is None else resident_before
    limit = before + 8 * MIB
    original = resource.getrlimit(resource.RLIMIT_RSS)
    try:
        effective = lower_limit(resource.RLIMIT_RSS, limit, limit)
    except (ValueError, OSError) as exc:
        emit("rss-rejected", requested=[limit, limit], original=original,
             after=resource.getrlimit(resource.RLIMIT_RSS),
             peak_before_bytes=peak_before, error_type=type(exc).__name__,
             rss_aliases_as=resource.RLIMIT_RSS == resource.RLIMIT_AS)
        return
    data = bytearray(32 * MIB)
    # Touch each page and retain the buffer through the observation. Peak RSS
    # is a high-water mark, not a claim of current aggregate resident bytes.
    page = resource.getpagesize()
    for offset in range(0, len(data), page):
        data[offset] = 17
    emit("rss", effective=effective, peak_before_bytes=peak_before,
         resident_before_bytes=resident_before, resident_after_bytes=resident_bytes(),
         peak_after_bytes=peak_rss_bytes(), allocation_bytes=len(data),
         touched_pages=len(data[::page]), checksum=sum(data[::page]))


def disk():
    limit = 32 * 1024
    effective = lower_limit(resource.RLIMIT_FSIZE, limit, limit)
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    payload = os.urandom(limit)
    sizes = []
    allocated = []
    for name in ("first.bin", "second.bin"):
        # Exclusive creation inside the owner's private temporary directory.
        with open(name, "xb", buffering=0) as stream:
            if stream.write(payload) != limit:
                raise RuntimeError("Probe file write was incomplete")
            os.fsync(stream.fileno())
            info = os.fstat(stream.fileno())
            sizes.append(info.st_size)
            allocated.append(info.st_blocks * 512)
    overflow_errno = None
    try:
        with open("first.bin", "ab", buffering=0) as stream:
            stream.write(b"x")
    except OSError as exc:
        overflow_errno = exc.errno
    emit("fsize", effective=effective, sizes=sizes, allocated_bytes=allocated,
         overflow_errno=overflow_errno,
         contents_preserved=all(Path(name).read_bytes() == payload
                                for name in ("first.bin", "second.bin")))


def processes():
    # A working spawn before lowering the limit is the positive control.
    baseline = child("noop")
    effective = lower_limit(resource.RLIMIT_NPROC, 2, 2)
    denied_errno = None
    created = None
    try:
        created = child("noop")
    except OSError as exc:
        if exc.errno != errno.EAGAIN:
            raise
        denied_errno = exc.errno
    emit("nproc", effective=effective, baseline=baseline, created=created,
         denied_errno=denied_errno, real_uid=os.getuid())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("cpu-soft", "cpu-hard", "cpu-tree", "cpu-child",
                                         "memory", "disk", "processes", "noop"))
    args = parser.parse_args()
    lower_limit(resource.RLIMIT_CORE, 0, 0)
    # Raising lets an active child() call clean up its retained handle. Each
    # child helper also has a backstop distinct from the asserted CPU signal.
    def expired(signum, frame):
        raise TimeoutError("Finite resource probe exceeded its wall deadline")

    signal.signal(signal.SIGALRM, expired)
    signal.alarm(30)
    if args.mode in ("cpu-soft", "cpu-hard"):
        effective = lower_limit(resource.RLIMIT_CPU, 1, 2)
        signal.signal(signal.SIGXCPU, signal.SIG_IGN if args.mode == "cpu-hard" else signal.SIG_DFL)
        emit(args.mode + "-ready", effective=effective)
        emit(args.mode + "-completed", cpu_seconds=burn(3),
             effective=resource.getrlimit(resource.RLIMIT_CPU))
    elif args.mode == "cpu-child":
        emit("cpu-child", effective=resource.getrlimit(resource.RLIMIT_CPU),
             cpu_seconds=burn(0.8))
    elif args.mode == "cpu-tree":
        cpu_tree()
    elif args.mode == "memory":
        memory()
    elif args.mode == "disk":
        disk()
    elif args.mode == "processes":
        processes()
    else:
        emit("noop", real_uid=os.getuid())


if __name__ == "__main__":
    main()
