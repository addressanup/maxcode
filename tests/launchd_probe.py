"""Opt-in, test-only launchd jobs. No production installation or PID control."""

import fcntl
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from harness_runtime.native_service import preflight


OPT_IN = "MAXCODE_LAUNCHD_PROBES"
ENVIRONMENT = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C", "LC_ALL": "C"}
QUERY_NOT_FOUND = 113  # Observed missing-service response on the macOS 27 profile.


class ProbeError(RuntimeError):
    pass


@dataclass(frozen=True)
class ProbeJob:
    target: str
    directory: Path
    plist: Path


def record(path):
    try:
        return json.loads(path.read_text(encoding="ascii"))
    except FileNotFoundError:
        return None


def lock_available(path):
    # Do not manufacture evidence by creating a missing worker lock.
    try:
        descriptor = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return None
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True
    finally:
        os.close(descriptor)


def wait_for(check, *, seconds=5):
    deadline = time.monotonic() + seconds
    while True:
        result = check()
        if result:
            return result
        if time.monotonic() >= deadline:
            raise ProbeError("Native fixture observation deadline expired")
        time.sleep(0.02)


class LaunchdProbe:
    def __init__(self):
        # Gate even direct helper callers, before allocating files or querying.
        if os.environ.get(OPT_IN) != "1":
            raise ProbeError("Native job registration requires " + OPT_IN + "=1")
        if sys.platform != "darwin":
            raise ProbeError("This probe requires native macOS")
        observation = preflight()
        if observation["manager"] != "launchd" or not observation["manager_reachable"]:
            raise ProbeError("Native prerequisite unavailable: " + observation["probe_reason_code"])
        self.domain = "gui/%d" % os.getuid()
        self.directory = Path(tempfile.mkdtemp(prefix="maxcode-launchd-probe-")).resolve()
        self.jobs = []
        self.acknowledged = set()
        self.removed = set()
        self.closed = False
        try:
            # launchd need not access the checkout (which can be on Desktop).
            self.worker = self.directory / "worker.py"
            shutil.copyfile(Path(__file__).with_name("launchd_probe_worker.py"), self.worker)
        except BaseException:
            shutil.rmtree(self.directory)
            raise

    def command(self, *arguments):
        try:
            result = subprocess.run(
                ["/bin/launchctl", *arguments], env=dict(ENVIRONMENT),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                close_fds=True, timeout=5, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ProbeError("launchctl result unavailable; retain attempted job identity") from exc
        return result.returncode

    def start(self, role):
        if self.closed or role not in ("dispatcher", "owner"):
            raise ProbeError("A live probe accepts only its two fixed fixture roles")
        label = "org.maxcode.probe.%s.%s" % (uuid.uuid4().hex, role)
        target = self.domain + "/" + label
        if self.command("print", target) != QUERY_NOT_FOUND:
            raise ProbeError("New probe label is not confirmed absent")
        directory = self.directory / label
        directory.mkdir(mode=0o700)
        path = directory / "job.plist"
        configuration = {
            "Label": label,
            "ProgramArguments": ["/usr/bin/env", "-i", *[key + "=" + value for key, value in ENVIRONMENT.items()],
                                 str(Path(sys.executable).resolve()), "-I", str(self.worker), str(directory)],
            "WorkingDirectory": str(directory), "RunAtLoad": True, "KeepAlive": False,
            "AbandonProcessGroup": False, "ExitTimeOut": 3, "Umask": 0o077,
            "StandardInPath": "/dev/null", "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null",
        }
        with path.open("xb") as output:
            os.chmod(path, 0o600)
            plistlib.dump(configuration, output)
        job = ProbeJob(target, directory, path)
        # Both failed and timed-out bootstrap replies may hide an actual effect.
        self.jobs.append(job)
        if self.command("bootstrap", self.domain, str(path)) != 0:
            raise ProbeError("Native registration failed; attempted job retained for cleanup")
        self.acknowledged.add(job)
        wait_for(lambda: record(directory / "heartbeat.json"))
        return job

    def owned(self, job):
        if self.closed or not any(job is item for item in self.jobs):
            raise ProbeError("Only this probe's exact job handles can be controlled")
        if job in self.removed:
            raise ProbeError("Probe job has already been removed")

    def duplicate(self, job):
        self.owned(job)
        # An intentional collision test, never used as launch recovery.
        return self.command("bootstrap", self.domain, str(job.plist))

    def remove(self, job):
        self.owned(job)
        observed = self.command("print", job.target)
        if observed == 0:
            if self.command("bootout", job.target) != 0:
                raise ProbeError("Native removal unconfirmed for " + job.target)
            wait_for(lambda: self.command("print", job.target) == QUERY_NOT_FOUND)
        elif observed != QUERY_NOT_FOUND:
            raise ProbeError("Native job absence unconfirmed for " + job.target)
        elif job not in self.acknowledged:
            # An unavailable bootstrap reply plus a momentarily absent label
            # cannot exclude delayed registration. Preserve its recovery files.
            raise ProbeError("Unacknowledged registration remains uncertain for " + job.target)
        if (job.directory / "starts.jsonl").exists():
            wait_for(lambda: lock_available(job.directory / "owner.lock") is True)
        self.removed.add(job)

    def close(self):
        if self.closed:
            return
        failures = []
        for job in reversed(self.jobs):
            if job in self.removed:
                continue
            # A cooperative release also bounds the fixture if bootout fails.
            try:
                (job.directory / "stop").touch()
                self.remove(job)
            except Exception:
                failures.append(job.target)
        if failures:
            raise ProbeError("Cleanup unconfirmed; retained %s for %s" % (self.directory, ", ".join(failures)))
        shutil.rmtree(self.directory)
        self.closed = True
