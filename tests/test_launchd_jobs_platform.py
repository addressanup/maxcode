"""Opt-in native launchd supervisor job tests. They register real gui/<uid> jobs.

launchd jobs cannot read a checkout in a folder macOS protects, such as the
Desktop, so these tests run a copy of the runtime from a temporary directory.
"""

import importlib.metadata
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

import harness_runtime
from harness_runtime.control import Runtime
from harness_runtime.launchd_jobs import LAUNCHCTL, NOT_FOUND, job_label, job_prefix, protected_location
from harness_runtime.service import service_status
from harness_runtime.store import TERMINAL, fixture_config

OPT_IN = "MAXCODE_LAUNCHD_JOBS"
TIMEOUT = 60
ENVIRONMENT = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C", "LC_ALL": "C"}


def requirements(name, seen):
    """Installed distributions needed by `name`, following markers for this interpreter."""
    if name in seen:
        return
    seen.add(name)
    for requirement in importlib.metadata.requires(name) or ():
        if "extra ==" in requirement:
            continue
        if ";" in requirement:
            marker = requirement.split(";", 1)[1]
            if "python_version" in marker and not eval_marker(marker):
                continue
        requirements(re.split(r"[ <>=!~;\[(]", requirement, maxsplit=1)[0], seen)


def eval_marker(marker):
    match = re.search(r'python_version\s*(<|<=|>=|>)\s*"(\d+)\.(\d+)"', marker)
    if not match:
        return True
    version = (int(match.group(2)), int(match.group(3)))
    return {"<": sys.version_info[:2] < version, "<=": sys.version_info[:2] <= version,
            ">=": sys.version_info[:2] >= version, ">": sys.version_info[:2] > version}[match.group(1)]


def relocated_runtime(root):
    """Copy maxcode and its dependency files outside protected folders."""
    target = root / "runtime"
    source = Path(harness_runtime.__file__).resolve().parent.parent
    for package in ("harness_state", "harness_runtime", "harness_agent"):
        shutil.copytree(source / package, target / package, ignore=shutil.ignore_patterns("__pycache__"))
    seen = set()
    requirements("jsonschema", seen)
    for name in sorted(seen):
        distribution = importlib.metadata.distribution(name)
        for file in distribution.files or ():
            path = Path(str(distribution.locate_file(file)))
            if "__pycache__" in file.parts or file.parts[0] == ".." or not path.is_file():
                continue
            (target / file).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target / file)
    return target


@unittest.skipUnless(os.environ.get(OPT_IN) == "1" and sys.platform == "darwin",
                     "Native launchd supervisor jobs are opt-in on macOS")
class LaunchdSupervisorJobTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="maxcode-launchd-jobs-")).resolve()
        cls.python = str(Path(sys.executable).resolve())
        for path in (cls.root, cls.python, sys.base_prefix):
            if protected_location(path) is not None:
                raise AssertionError("%s is in a protected folder; launchd jobs cannot run it" % path)
        cls.runtime_path = relocated_runtime(cls.root)
        cls.environment = {"PATH": os.defpath, "LANG": "C.UTF-8", "PYTHONUNBUFFERED": "1",
                           "PYTHONPATH": str(cls.runtime_path)}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root)

    def setUp(self):
        self.state = Path(tempfile.mkdtemp(dir=self.root, prefix="state-")).resolve()
        self.runtime = Runtime(self.state)
        self.store = self.runtime.store
        self.domain = "gui/%d" % os.getuid()
        self.processes = []
        self.extra_labels = []
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for process in self.processes:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=TIMEOUT)
        for label in self.extra_labels:
            self.launchctl("bootout", "%s/%s" % (self.domain, label))
        for task in self.store.list_tasks(1000):
            if task["run_state"] not in TERMINAL:
                self.store.cancel(task["task_id"], idempotency_key="cleanup-" + task["task_id"])
        self.wait(lambda: all(self.runtime.status(item["task_id"])["run_state"] in TERMINAL
                              for item in self.store.list_tasks(1000)))
        for label in self.jobs():
            self.launchctl("bootout", "%s/%s" % (self.domain, label))
        self.wait(lambda: self.jobs() == [] and all(self.launchctl("print", "%s/%s" % (self.domain, label)) ==
                                                     NOT_FOUND for label in self.extra_labels))

    def launchctl(self, *arguments):
        return subprocess.run([LAUNCHCTL, *arguments], env=dict(ENVIRONMENT), capture_output=True,
                              timeout=TIMEOUT).returncode

    def jobs(self):
        listing = subprocess.run([LAUNCHCTL, "list"], env=dict(ENVIRONMENT), capture_output=True, text=True,
                                 timeout=TIMEOUT).stdout
        # Supervisor jobs only; an installed dispatcher agent shares the prefix.
        prefix = job_prefix(self.state) + "run-"
        return [line.split("\t")[2] for line in listing.splitlines()[1:] if line.split("\t")[-1].startswith(prefix)]

    def wait(self, condition, seconds=TIMEOUT, describe=None):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            value = condition()
            if value:
                return value
            time.sleep(0.05)
        self.fail("Timed out waiting for a launchd condition" + ("; observed %r" % (describe(),) if describe else ""))

    def finished(self, task):
        self.wait(lambda: self.state_of(task) == "finished",
                  describe=lambda: {key: self.runtime.status(task).get(key) for key in (
                      "run_state", "reason_code", "exit_code", "process_pid", "owner_token")})

    def argv(self, *args):
        return [self.python, "-s", "-m", "harness_runtime", "--state-dir", str(self.state)] + list(args)

    def start(self, units="launchd"):
        process = subprocess.Popen(self.argv("service", "run", "--max-active", "1", "--supervisor-units", units),
                                   cwd="/", env=self.environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.processes.append(process)
        self.wait(lambda: process.poll() is not None or service_status(self.runtime)["lock_held"])
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            self.fail("Service exited during startup: %r %s %s" % (process.returncode, stdout, stderr))
        return process

    def stop(self, process):
        process.terminate()
        stdout, stderr = process.communicate(timeout=TIMEOUT)
        self.assertEqual(process.returncode, 0, stdout + stderr)
        return json.loads(stdout)

    def bootstrap(self, label, program, **extra):
        """Register a test-made job, outside the dispatcher's own plist directory."""
        path = self.root / ("%s.plist" % label)
        configuration = {"Label": label, "ProgramArguments": program, "RunAtLoad": True, "KeepAlive": False,
                         "WorkingDirectory": "/", "StandardInPath": "/dev/null", "StandardOutPath": "/dev/null",
                         "StandardErrorPath": "/dev/null", "Umask": 0o077}
        configuration.update(extra)
        with path.open("wb") as output:
            plistlib.dump(configuration, output)
        path.chmod(0o600)
        self.assertEqual(self.launchctl("bootstrap", self.domain, str(path)), 0)

    def submit(self, key, steps=1, interval=1):
        return self.store.submit(fixture_config(steps, interval), idempotency_key=key)["snapshot"]["task_id"]

    def label(self, task):
        return job_label(self.state, self.store.get(task)["run_id"])

    def starts(self, task):
        events = self.store.events_after(task, {"stream": "task_control", "task_id": task, "sequence": 0}, 100)
        return [event for event in events["events"] if event["type"] == "run.started"]

    def state_of(self, task):
        return self.runtime.status(task)["run_state"]

    def dispatcher_job(self, units):
        label = "org.maxcode.test.%s.dispatcher" % uuid.uuid4().hex
        self.extra_labels.append(label)
        # Direct supervisors inherit this job's limits; match the runtime's supervisor jobs.
        self.bootstrap(label, self.argv("service", "run", "--max-active", "1", "--supervisor-units", units),
                       EnvironmentVariables=self.environment, ProcessType="Interactive")
        self.wait(lambda: service_status(self.runtime)["lock_held"])
        return label

    def test_service_runs_a_job_once_and_removes_it(self):
        service = self.start()
        task = self.submit("one", steps=5, interval=20)
        self.wait(lambda: self.state_of(task) == "finished")
        self.wait(lambda: self.jobs() == [])
        self.assertFalse((self.state / "launchd" / (self.label(task) + ".plist")).exists())
        self.assertEqual(len(self.starts(task)), 1)
        self.assertEqual(self.stop(service)["result"]["service"]["supervisor_units"], "launchd")

    def test_stopping_a_dispatcher_job_keeps_supervisor_jobs(self):
        dispatcher = self.dispatcher_job("launchd")
        task = self.submit("survives", steps=60, interval=50)
        self.wait(lambda: self.state_of(task) == "running")
        owner = self.store.get(task)["owner_token"]
        self.assertEqual(self.jobs(), [self.label(task)])
        self.assertEqual(self.launchctl("bootout", "%s/%s" % (self.domain, dispatcher)), 0)
        self.wait(lambda: not service_status(self.runtime)["lock_held"])
        self.assertEqual(self.state_of(task), "running")
        self.assertEqual(self.store.get(task)["owner_token"], owner)
        self.finished(task)
        self.assertEqual(len(self.starts(task)), 1)
        restarted = self.start()
        self.wait(lambda: self.jobs() == [])
        self.stop(restarted)

    def test_direct_supervisors_escape_a_stopped_dispatcher_job(self):
        # Observed macOS behavior: bootout ends the job's process group, but a
        # new-session supervisor survives without any launchd job to manage it.
        dispatcher = self.dispatcher_job("direct")
        task = self.submit("escapes", steps=40, interval=50)
        self.wait(lambda: self.state_of(task) == "running")
        self.assertEqual(self.launchctl("bootout", "%s/%s" % (self.domain, dispatcher)), 0)
        self.wait(lambda: not service_status(self.runtime)["lock_held"])
        self.assertEqual(self.state_of(task), "running")
        self.assertEqual(self.jobs(), [])
        self.finished(task)

    def test_existing_job_blocks_relaunch_until_it_exits(self):
        task = self.submit("blocked")
        self.extra_labels.append(self.label(task))
        self.bootstrap(self.label(task), ["/bin/sleep", "2"])
        service = self.start()
        time.sleep(1)
        self.assertEqual(self.state_of(task), "queued")
        self.assertEqual(self.jobs(), [self.label(task)])
        self.wait(lambda: self.state_of(task) == "finished")
        self.assertEqual(len(self.starts(task)), 1)
        self.wait(lambda: self.jobs() == [])
        self.stop(service)

    def test_failed_preclaim_job_stops_dispatch_until_restart(self):
        holder = self.submit("holder", steps=40, interval=50)
        service = self.start()
        self.wait(lambda: self.state_of(holder) == "running")
        task = self.submit("fails")
        self.extra_labels.append(self.label(task))
        self.bootstrap(self.label(task), ["/bin/sh", "-c", "exit 3"])
        stdout, stderr = service.communicate(timeout=TIMEOUT)
        self.assertEqual(service.returncode, 1, stdout + stderr)
        self.assertEqual(json.loads(stdout)["error"]["code"], "supervisor_dispatch_failed")
        self.assertIn(self.label(task), self.jobs())
        self.assertEqual(self.state_of(task), "queued")
        restarted = self.start()
        self.wait(lambda: self.state_of(task) == "finished")
        self.assertEqual(len(self.starts(task)), 1)
        self.wait(lambda: self.jobs() == [])
        self.stop(restarted)

    INSTALLER = (
        "import json, sys\n"
        "from harness_runtime.control import Runtime\n"
        "from harness_runtime.service_install import LaunchdInstaller, install, uninstall\n"
        "runtime = Runtime(sys.argv[1])\n"
        "installer = LaunchdInstaller(runtime.directory, agents=sys.argv[2])\n"
        "report = (install(runtime, int(sys.argv[4]), installer=installer) if sys.argv[3] == 'install'\n"
        "          else uninstall(runtime, installer=installer))\n"
        "print(json.dumps(report))\n")

    def agent(self, action, agents, max_active=1):
        """Install from a temporary agents directory, never the user's LaunchAgents."""
        result = subprocess.run([self.python, "-s", "-c", self.INSTALLER, str(self.state), str(agents), action,
                                 str(max_active)], cwd="/", env=self.environment, capture_output=True, text=True,
                                timeout=TIMEOUT)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def agent_pid(self, label):
        listing = subprocess.run([LAUNCHCTL, "list"], env=dict(ENVIRONMENT), capture_output=True, text=True,
                                 timeout=TIMEOUT).stdout
        for line in listing.splitlines()[1:]:
            pid, _, name = line.split("\t")
            if name == label:
                return None if pid == "-" else int(pid)
        return None

    def test_installed_agent_runs_work_restarts_after_a_crash_and_uninstalls(self):
        agents = self.root / ("agents-" + uuid.uuid4().hex)
        report = self.agent("install", agents)
        label = report["name"]
        self.extra_labels.append(label)
        self.assertEqual((report["installed"], report["active"], report["max_active"]), (True, True, 1))
        self.assertEqual(Path(report["definition_path"]).parent, agents)
        self.assertEqual(self.launchctl("print", "%s/%s" % (self.domain, label)), 0)
        task = self.submit("installed", steps=3, interval=20)
        self.wait(lambda: self.state_of(task) == "finished")
        self.wait(lambda: self.jobs() == [])
        crashed = self.wait(lambda: self.agent_pid(label))
        os.kill(crashed, 9)
        # KeepAlive restarts only an unsuccessful exit, at most every 5 seconds.
        self.wait(lambda: self.agent_pid(label) not in (None, crashed) and service_status(self.runtime)["lock_held"],
                  seconds=30)
        restarted = self.agent_pid(label)
        self.assertEqual(self.agent("install", agents, 2)["max_active"], 2)
        self.assertNotEqual(self.agent_pid(label), restarted)
        self.assertEqual(self.store.queue_status()["max_active"], 2)
        removed = self.agent("uninstall", agents)
        self.assertEqual((removed["installed"], removed["active"]), (False, False))
        self.assertFalse(Path(report["definition_path"]).exists())
        self.assertEqual(self.launchctl("print", "%s/%s" % (self.domain, label)), NOT_FOUND)
        self.assertFalse(service_status(self.runtime)["lock_held"])

    def test_a_plist_without_a_job_is_removed_at_start(self):
        stale = self.state / "launchd" / (job_label(self.state, "run-" + uuid.uuid4().hex) + ".plist")
        stale.parent.mkdir(mode=0o700)
        stale.write_bytes(b"left by a crash before bootstrap")
        service = self.start()
        self.wait(lambda: not stale.exists())
        self.stop(service)


if __name__ == "__main__":
    unittest.main()
