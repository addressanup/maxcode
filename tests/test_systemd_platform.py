"""Opt-in native systemd user-unit lifecycle tests. They register real units."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

from harness_runtime.control import Runtime, child_environment
from harness_runtime.service import service_status
from harness_runtime.store import TERMINAL, fixture_config
from harness_runtime.systemd_units import (SYSTEMCTL, SYSTEMD_RUN, SystemdUnits, SupervisorUnitsUnavailable,
                                           empty, manager_environment, require_available, unit_name)

OPT_IN = "MAXCODE_SYSTEMD_UNITS"
TIMEOUT = 60


def manager_ready():
    if os.environ.get(OPT_IN) != "1":
        return False
    try:
        require_available()
    except SupervisorUnitsUnavailable:
        return False
    return True


@unittest.skipUnless(manager_ready(), "Native systemd user units are opt-in and need a user manager")
class SystemdSupervisorUnitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.runtime = Runtime(temporary.name)
        self.store = self.runtime.store
        self.units = SystemdUnits(self.runtime.directory)
        self.environment = manager_environment()
        self.services = []
        self.extra_units = []
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for process in self.services:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=TIMEOUT)
        for name in self.extra_units:
            self.systemctl("stop", name)
        for task in self.store.list_tasks(1000):
            if task["run_state"] not in TERMINAL:
                self.store.cancel(task["task_id"], idempotency_key="cleanup-" + task["task_id"])
        self.wait(lambda: all(self.runtime.status(item["task_id"])["run_state"] in TERMINAL
                              for item in self.store.list_tasks(1000)))
        for name in self.units.listed():
            self.systemctl("kill", "--signal=KILL", name)
            self.systemctl("stop", name)
            self.systemctl("reset-failed", name)
        self.assertEqual(self.units.listed(), [])

    def systemctl(self, *args):
        return subprocess.run([SYSTEMCTL, "--user", "--no-pager"] + list(args), env=self.environment,
                              capture_output=True, text=True, timeout=TIMEOUT)

    def transient(self, name, *command, remain=True):
        properties = ["--property=Type=exec"] + (["--property=RemainAfterExit=yes"] if remain else [])
        result = subprocess.run([SYSTEMD_RUN, "--user", "--quiet", "--unit=" + name] + properties +
                                ["--setenv=%s=%s" % item for item in sorted(child_environment().items())] +
                                ["--"] + list(command), env=self.environment, capture_output=True, text=True,
                                timeout=TIMEOUT)
        return result

    def wait(self, condition, seconds=TIMEOUT):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            value = condition()
            if value:
                return value
            time.sleep(0.05)
        self.fail("Timed out waiting for systemd unit condition")

    def argv(self, *args):
        return [sys.executable, "-m", "harness_runtime", "--state-dir", str(self.runtime.directory)] + list(args)

    def start(self, units="systemd", maximum=1):
        process = subprocess.Popen(self.argv("service", "run", "--max-active", str(maximum), "--supervisor-units",
                                             units), cwd="/", env=child_environment(), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.services.append(process)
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

    def submit(self, key, steps=1, interval=1):
        return self.store.submit(fixture_config(steps, interval), idempotency_key=key)["snapshot"]["task_id"]

    def name(self, task):
        return unit_name(self.runtime.directory, self.store.get(task)["run_id"])

    def starts(self, task):
        events = self.store.events_after(task, {"stream": "task_control", "task_id": task, "sequence": 0}, 100)
        return [event for event in events["events"] if event["type"] == "run.started"]

    def state(self, task):
        return self.runtime.status(task)["run_state"]

    def test_service_runs_a_unit_once_and_removes_it(self):
        service = self.start()
        task = self.submit("one", steps=5, interval=20)
        self.wait(lambda: self.state(task) == "finished")
        self.wait(lambda: self.units.listed() == [])
        self.assertEqual(len(self.starts(task)), 1)
        self.assertEqual(self.stop(service)["result"]["service"]["supervisor_units"], "systemd")

    def dispatcher_unit(self, units):
        name = "maxcode-test-dispatcher-%s.service" % uuid.uuid4().hex
        self.extra_units.append(name)
        result = self.transient(name, *self.argv("service", "run", "--max-active", "1", "--supervisor-units", units),
                                remain=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.wait(lambda: service_status(self.runtime)["lock_held"])
        return name

    def test_stopping_a_dispatcher_unit_keeps_unit_supervisors(self):
        dispatcher = self.dispatcher_unit("systemd")
        task = self.submit("survives", steps=60, interval=50)
        self.wait(lambda: self.state(task) == "running")
        before = self.store.get(task)
        self.assertEqual(self.systemctl("stop", dispatcher).returncode, 0)
        self.assertFalse(service_status(self.runtime)["lock_held"])
        self.assertEqual(self.state(task), "running")
        self.assertEqual(self.store.get(task)["owner_token"], before["owner_token"])
        self.wait(lambda: self.state(task) == "finished")
        self.assertEqual(len(self.starts(task)), 1)
        self.assertEqual(self.store.get(task)["exit_code"], 0)
        restarted = self.start()
        self.wait(lambda: self.units.listed() == [])
        self.stop(restarted)

    def test_direct_supervisors_stop_with_their_dispatcher_unit(self):
        # The motivating failure: direct children share the dispatcher's unit,
        # so stopping it signals the supervisor and fixture together. Which
        # one records the loss first decides between the two outcomes.
        dispatcher = self.dispatcher_unit("direct")
        task = self.submit("dies", steps=60, interval=50)
        self.wait(lambda: self.state(task) == "running")
        self.assertEqual(self.systemctl("stop", dispatcher).returncode, 0)
        self.wait(lambda: self.state(task) in TERMINAL)
        self.assertIn(self.state(task), ("failed", "interrupted"))

    def test_existing_unit_blocks_relaunch_until_it_exits(self):
        task = self.submit("blocked")
        result = self.transient(self.name(task), "/bin/sleep", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        service = self.start()
        time.sleep(1)
        self.assertEqual(self.state(task), "queued")
        self.assertEqual(self.units.listed(), [self.name(task)])
        self.wait(lambda: self.state(task) == "finished")
        self.assertEqual(len(self.starts(task)), 1)
        self.wait(lambda: self.units.listed() == [])
        self.stop(service)

    def test_failed_preclaim_unit_stops_dispatch_until_restart(self):
        holder = self.submit("holder", steps=40, interval=50)
        service = self.start()
        self.wait(lambda: self.state(holder) == "running")
        task = self.submit("fails")
        self.transient(self.name(task), "/bin/false")
        self.wait(lambda: self.units.states([self.name(task)])[self.name(task)]["ActiveState"] == "failed")
        stdout, stderr = service.communicate(timeout=TIMEOUT)
        self.assertEqual(service.returncode, 1, stdout + stderr)
        self.assertEqual(json.loads(stdout)["error"]["code"], "supervisor_dispatch_failed")
        self.assertIn(self.name(task), self.units.listed())
        self.assertEqual(self.state(task), "queued")
        restarted = self.start()
        self.wait(lambda: self.state(task) == "finished")
        self.assertEqual(len(self.starts(task)), 1)
        self.stop(restarted)

    def test_unit_with_a_leftover_process_is_kept(self):
        service = self.start()
        task = self.submit("finished-first")
        self.wait(lambda: self.state(task) == "finished")
        self.wait(lambda: self.units.listed() == [])
        self.stop(service)
        name = self.name(task)
        self.assertEqual(self.transient(name, "/bin/sh", "-c", "sleep 30 & exit 0").returncode, 0)
        self.wait(lambda: self.units.states([name])[name]["SubState"] == "exited")
        restarted = self.start()
        time.sleep(1)
        self.assertEqual(self.units.listed(), [name])
        # systemd 259 leaves the task count unset until a unit requests limits;
        # an unmeasured count is never treated as empty.
        fields = self.units.states([name])[name]
        self.assertNotEqual(fields["ControlGroup"], "")
        self.assertIn(fields["TasksCurrent"], ("1", "[not set]"))
        self.assertFalse(empty(fields))
        self.stop(restarted)


if __name__ == "__main__":
    unittest.main()
