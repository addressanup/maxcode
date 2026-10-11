"""Opt-in native memory and process limit tests. They create real systemd scopes."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from harness_runtime.control import Runtime, child_environment
from harness_runtime.linux_limits import LimitGate, backend_status
from harness_runtime.service import service_status
from harness_runtime.store import TERMINAL, fixture_config
from harness_runtime.systemd_units import SYSTEMCTL, manager_environment, unit_prefix

OPT_IN = "MAXCODE_SYSTEMD_UNITS"
TIMEOUT = 60
MIB = 1 << 20


@unittest.skipUnless(os.environ.get(OPT_IN) == "1" and sys.platform == "linux",
                     "Native systemd limits are opt-in on Linux")
class LinuxLimitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Opting in on a host without the controllers is a setup error, not a skip.
        available, reason = backend_status()
        if not available:
            raise AssertionError("Memory and process limits are unavailable here: %s" % reason)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.runtime = Runtime(temporary.name)
        self.store = self.runtime.store
        self.environment = manager_environment()
        self.processes = []
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for process in self.processes:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=TIMEOUT)
        for task in self.store.list_tasks(1000):
            if task["run_state"] not in TERMINAL:
                self.store.cancel(task["task_id"], idempotency_key="cleanup-" + task["task_id"])
        self.wait(lambda: all(self.runtime.status(item["task_id"])["run_state"] in TERMINAL
                              for item in self.store.list_tasks(1000)))
        # The manager unloads an emptied scope shortly after its last process exits.
        self.wait(lambda: self.scopes() == [], seconds=15)

    def scopes(self):
        result = subprocess.run([SYSTEMCTL, "--user", "--no-pager", "list-units", "--all", "--plain", "--no-legend",
                                 "--full", unit_prefix(self.runtime.directory) + "*"],
                                env=self.environment, capture_output=True, text=True, timeout=TIMEOUT)
        return [line.split()[0] for line in result.stdout.splitlines() if line.strip()]

    def wait(self, condition, seconds=TIMEOUT):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            value = condition()
            if value:
                return value
            time.sleep(0.05)
        self.fail("Timed out waiting for a limit condition")

    def run_limited(self, limits, steps=3):
        task = self.store.submit(fixture_config(steps, 20), idempotency_key=uuid.uuid4().hex,
                                 required_limits=limits)["snapshot"]["task_id"]
        self.processes.append(self.runtime.launch(task))
        self.wait(lambda: self.runtime.status(task)["run_state"] in TERMINAL)
        return self.runtime.status(task)

    def gated(self, limits, argv, *, tamper=None, release=True):
        """Run one command through the production gate, outside a task."""
        gate = LimitGate(self.runtime.directory, "run-" + uuid.uuid4().hex, limits, argv, child_environment())
        child = subprocess.Popen(gate.argv, env=gate.environment, pass_fds=(gate.read_fd,), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        gate.started()
        if tamper:
            tamper(gate)
        if release:
            deadline = time.monotonic() + 15
            while not (gate.released or gate.failure) and child.poll() is None and time.monotonic() < deadline:
                gate.poll(child.pid)
                time.sleep(0.01)
            if not gate.released:
                os.killpg(child.pid, signal.SIGKILL)
        else:
            gate.close()
        output, _ = child.communicate(timeout=TIMEOUT)
        reason = gate.exit_reason()
        gate.close()
        return gate, child.returncode, output.decode("utf-8", "replace"), reason

    def test_limited_counter_finishes_inside_verified_limits(self):
        for limits in ({"memory_bytes": 256 * MIB, "processes": 64}, {"processes": 1}, {"memory_bytes": 64 * MIB}):
            with self.subTest(limits=limits):
                snapshot = self.run_limited(limits)
                self.assertEqual((snapshot["run_state"], snapshot["exit_code"]), ("finished", 0), snapshot)
                self.assertEqual(snapshot["resource_limits"], limits)
                self.assertGreater(snapshot["output"]["observed_bytes"], 0)
                self.assertEqual(self.scopes(), [])

    def test_memory_limit_kill_is_reported_and_its_scope_reset(self):
        snapshot = self.run_limited({"memory_bytes": 4 * MIB})
        self.assertEqual(snapshot["run_state"], "failed", snapshot)
        self.assertEqual(snapshot["reason_code"], "memory_limit_exceeded")
        self.assertEqual(self.scopes(), [])

    def test_process_limit_refuses_tasks_beyond_the_limit(self):
        program = ("import os, time\nkids = []\ntry:\n    for _ in range(10):\n        pid = os.fork()\n"
                   "        if pid == 0:\n            time.sleep(1)\n            os._exit(0)\n        kids.append(pid)\n"
                   "except OSError as exc:\n    print('refused', len(kids), exc.errno)\n"
                   "for pid in kids:\n    os.waitpid(pid, 0)\n")
        gate, code, output, reason = self.gated({"processes": 3}, (sys.executable, "-I", "-c", program))
        self.assertTrue(gate.released)
        self.assertEqual(code, 0, output)
        self.assertIn("refused 2 11", output)
        self.assertIsNone(reason)

    def test_unverified_values_never_start_the_command(self):
        marker = Path(self.runtime.directory, "ran")

        def tamper(gate):
            gate.expected["pids.max"] = "6"
        gate, code, output, reason = self.gated({"processes": 5}, ("/bin/sh", "-c", 'touch "$0"', str(marker)),
                                                tamper=tamper)
        self.assertEqual((gate.released, gate.failure), (False, "resource_limit_unavailable"))
        self.assertEqual(reason, "resource_limit_unavailable")
        self.assertFalse(marker.exists())

    def test_a_closed_gate_never_starts_the_command(self):
        marker = Path(self.runtime.directory, "ran")
        gate, code, output, reason = self.gated({"memory_bytes": 64 * MIB},
                                                ("/bin/sh", "-c", 'touch "$0"', str(marker)), release=False)
        self.assertEqual(code, 125)
        self.assertEqual(reason, "resource_limit_unavailable")
        self.assertFalse(marker.exists())

    def test_cli_admits_enforced_controls_and_queue_units_apply_them(self):
        argv = [sys.executable, "-m", "harness_runtime", "--state-dir", str(self.runtime.directory)]

        def cli(*args):
            result = subprocess.run(argv + list(args), cwd="/", env=child_environment(), capture_output=True,
                                    text=True, timeout=TIMEOUT)
            return result.returncode, json.loads(result.stdout)
        code, response = cli("run", "--fixture", "counter", "--steps", "2", "--interval-ms", "10",
                             "--idempotency-key", "cli-limited", "--wait-seconds", "30",
                             "--require-limits", json.dumps({"memory_bytes": 128 * MIB, "processes": 16}))
        self.assertEqual(code, 3, response)
        self.assertEqual(response["result"]["snapshot"]["resource_limits"]["processes"], 16)
        for request, fixture in (({"cpu_time_ms": 10}, "counter"), ({"disk_bytes": 10}, "counter"),
                                 ({"processes": 4}, "terminal")):
            with self.subTest(request=request, fixture=fixture):
                code, response = cli("run", "--fixture", fixture, "--idempotency-key", "denied",
                                     "--require-limits", json.dumps(request))
                self.assertEqual((code, response["error"]["code"]), (8, "resource_limit_unavailable"))
        task = self.store.submit(fixture_config(2, 10), idempotency_key="queued-limited",
                                 required_limits={"processes": 8})["snapshot"]["task_id"]
        service = subprocess.Popen(argv + ["service", "run", "--max-active", "1", "--supervisor-units", "systemd"],
                                   cwd="/", env=child_environment(), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.processes.append(service)
        self.wait(lambda: self.runtime.status(task)["run_state"] in TERMINAL)
        self.assertEqual(self.runtime.status(task)["run_state"], "finished")
        self.wait(lambda: not service_status(self.runtime)["queue"]["occupied"])
        # The running dispatcher removes the exited supervisor unit; the scope unloads itself.
        self.wait(lambda: self.scopes() == [])
        service.terminate()
        service.communicate(timeout=TIMEOUT)


if __name__ == "__main__":
    unittest.main()
