"""Opt-in native Linux tests that install the queue service as a systemd user service.

They change the test user's systemd configuration, so run them only in a
disposable environment such as the systemd test image.
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from harness_runtime.control import Runtime, child_environment
from harness_runtime.service import service_status
from harness_runtime.service_install import SystemdInstaller
from harness_runtime.store import TERMINAL, fixture_config
from harness_runtime.systemd_units import SYSTEMCTL, UnitLauncher, manager_environment, unit_prefix

OPT_IN = "MAXCODE_SYSTEMD_UNITS"
TIMEOUT = 60


@unittest.skipUnless(os.environ.get(OPT_IN) == "1" and sys.platform == "linux",
                     "Native service installation is opt-in on Linux")
class SystemdServiceInstallTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.runtime = Runtime(temporary.name)
        self.store = self.runtime.store
        self.environment = manager_environment()
        self.installer = SystemdInstaller(self.runtime.directory)
        self.processes = []
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.cli("service", "uninstall")
        for process in self.processes:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=TIMEOUT)
        for task in self.store.list_tasks(1000):
            if task["run_state"] not in TERMINAL:
                self.store.cancel(task["task_id"], idempotency_key="cleanup-" + task["task_id"])
        self.wait(lambda: all(self.runtime.status(item["task_id"])["run_state"] in TERMINAL
                              for item in self.store.list_tasks(1000)))
        # With no dispatcher left, finished runs' units stay until one starts; do its reconcile here.
        self.wait(lambda: not UnitLauncher(self.runtime).reconcile())
        self.assertEqual(self.systemctl("list-units", "--all", "--plain", "--no-legend",
                                        unit_prefix(self.runtime.directory) + "*"), "")

    def cli(self, *args):
        result = subprocess.run([sys.executable, "-m", "harness_runtime", "--state-dir", str(self.runtime.directory),
                                 *args], cwd="/", env=child_environment(), capture_output=True, text=True,
                                timeout=TIMEOUT)
        return result.returncode, json.loads(result.stdout)

    def systemctl(self, *args):
        return subprocess.run([SYSTEMCTL, "--user", "--no-pager", *args], env=self.environment, capture_output=True,
                              text=True, timeout=TIMEOUT).stdout.strip()

    def main_pid(self):
        return int(self.systemctl("show", "-p", "MainPID", "--value", self.installer.name) or 0)

    def wait(self, condition, seconds=TIMEOUT):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            value = condition()
            if value:
                return value
            time.sleep(0.05)
        self.fail("Timed out waiting for a service condition")

    def install(self, max_active):
        code, response = self.cli("service", "install", "--max-active", str(max_active))
        self.assertEqual(code, 0, response)
        return response["result"]["service_installation"]

    def test_install_survives_restarts_and_uninstall_leaves_runs_alone(self):
        report = self.install(1)
        self.assertEqual((report["installed"], report["active"], report["max_active"]), (True, True, 1))
        self.assertEqual(Path(report["definition_path"]).parent, Path.home() / ".config/systemd/user")
        self.assertEqual(self.systemctl("is-enabled", self.installer.name), "enabled")
        code, status = self.cli("service", "status")
        self.assertEqual(status["result"]["service"]["installation"], {k: v for k, v in report.items()
                                                                      if k != "max_active"})
        task = self.store.submit(fixture_config(300, 50), idempotency_key="long")["snapshot"]["task_id"]
        self.wait(lambda: self.runtime.status(task)["run_state"] == "running")
        owner = self.store.get(task)["owner_token"]
        first = self.main_pid()
        self.systemctl("restart", self.installer.name)
        self.wait(lambda: self.main_pid() not in (0, first) and service_status(self.runtime)["lock_held"])
        self.assertEqual(self.runtime.status(task)["run_state"], "running")
        self.assertEqual(self.store.get(task)["owner_token"], owner)
        crashed = self.main_pid()
        os.kill(crashed, signal.SIGKILL)
        # Restart=on-failure brings the dispatcher back after RestartSec=5.
        self.wait(lambda: self.main_pid() not in (0, crashed) and service_status(self.runtime)["lock_held"],
                  seconds=20)
        code, response = self.cli("service", "uninstall")
        self.assertEqual(code, 0, response)
        removed = response["result"]["service_installation"]
        self.assertEqual((removed["installed"], removed["active"]), (False, False))
        self.assertFalse(Path(report["definition_path"]).exists())
        self.assertNotEqual(self.systemctl("is-enabled", self.installer.name), "enabled")
        self.assertFalse(service_status(self.runtime)["lock_held"])
        self.assertEqual(self.runtime.status(task)["run_state"], "running")
        self.wait(lambda: self.runtime.status(task)["run_state"] == "finished")
        self.assertEqual(self.cli("service", "uninstall")[0], 0)

    def test_reinstall_is_idempotent_and_a_new_limit_restarts_the_dispatcher(self):
        self.install(1)
        first = self.main_pid()
        self.install(1)
        self.assertEqual(self.main_pid(), first)
        self.assertEqual(self.install(3)["max_active"], 3)
        self.assertNotEqual(self.main_pid(), first)
        self.assertEqual(self.store.queue_status()["max_active"], 3)

    def test_a_foreground_service_blocks_installation(self):
        service = subprocess.Popen([sys.executable, "-m", "harness_runtime", "--state-dir", str(self.runtime.directory),
                                    "service", "run", "--max-active", "1"], cwd="/", env=child_environment(),
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, start_new_session=True)
        self.processes.append(service)
        self.wait(lambda: service_status(self.runtime)["lock_held"])
        code, response = self.cli("service", "install", "--max-active", "1")
        self.assertEqual((code, response["error"]["code"]), (11, "service_already_running"))
        self.assertFalse(self.installer.path.exists())


if __name__ == "__main__":
    unittest.main()
