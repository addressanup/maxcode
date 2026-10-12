"""Native sandbox tests. Boundary checks run wherever a sandbox works; escape and
Xcode tests are opt-in because they touch launchd, a keychain or run builds."""

import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

import eval_tasks
from harness_runtime.sandbox import capability, policy_for, self_check, wrap

AVAILABLE = capability()["available"]
ENVIRONMENT = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C"}


@unittest.skipUnless(AVAILABLE, "No working sandbox on this host")
class SandboxBoundaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(os.path.realpath(temporary.name))
        self.workspace, self.run_tmp = self.root / "workspace", self.root / "run-tmp"
        self.workspace.mkdir()
        self.run_tmp.mkdir()
        self.policy = policy_for([self.workspace], self.run_tmp, self.root / "state")

    def run_inside(self, *argv):
        command, environment = wrap(list(argv), self.policy, ENVIRONMENT)
        return subprocess.run(command, cwd=str(self.workspace), env=environment, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=60, check=False)

    def test_every_check_boundary_holds(self):
        report = self_check()
        self.assertTrue(report["passed"], [check for check in report["checks"] if not check["passed"]])

    def test_ordinary_reads_and_tools_still_work(self):
        result = self.run_inside("/bin/sh", "-c", 'cat /etc/hosts >/dev/null && git --version && echo "$TMPDIR"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("git version", result.stdout)
        self.assertEqual(result.stdout.splitlines()[-1], str(self.run_tmp) + "/")

    def test_real_secret_locations_are_unreadable(self):
        present = [path for path in (Path.home() / ".ssh", Path.home() / ".gnupg", Path.home() / ".aws")
                   if path.is_dir() and os.access(path, os.R_OK)]
        if not present:
            self.skipTest("No secret directory exists here")
        for path in present:
            with self.subTest(path=path):
                self.assertNotEqual(self.run_inside("/bin/ls", str(path)).returncode, 0)


@unittest.skipUnless(os.environ.get("MAXCODE_SANDBOX_ESCAPES") == "1" and AVAILABLE and sys.platform == "darwin",
                     "Escape tests are opt-in on macOS")
class SeatbeltEscapeTests(SandboxBoundaryTests):
    def test_apps_launch_services_and_launchd_jobs_are_unreachable(self):
        self.assertNotEqual(self.run_inside("/usr/bin/open", "-a", "Calculator").returncode, 0)
        label = "org.maxcode.test.%s.escape" % uuid.uuid4().hex
        plist = self.run_tmp / "escape.plist"
        marker = self.root / "escaped"
        plist.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": ["/usr/bin/touch", str(marker)],
                                          "RunAtLoad": True}))
        try:
            result = self.run_inside("/bin/launchctl", "bootstrap", "gui/%d" % os.getuid(), str(plist))
            self.assertNotEqual(result.returncode, 0)
        finally:
            subprocess.run(["/bin/launchctl", "bootout", "gui/%d/%s" % (os.getuid(), label)], capture_output=True)
        self.assertFalse(marker.exists())

    def test_a_planted_keychain_secret_stays_out_of_reach(self):
        keychain = self.root / "probe.keychain-db"
        security = "/usr/bin/security"
        subprocess.run([security, "create-keychain", "-p", "probe", str(keychain)], check=True, capture_output=True)
        try:
            subprocess.run([security, "unlock-keychain", "-p", "probe", str(keychain)], check=True, capture_output=True)
            subprocess.run([security, "add-generic-password", "-a", "probe", "-s", "maxcode-probe", "-w",
                            "planted-secret", "-A", str(keychain)], check=True, capture_output=True)
            direct = subprocess.run([security, "find-generic-password", "-s", "maxcode-probe", "-w", str(keychain)],
                                    capture_output=True, text=True)
            self.assertEqual(direct.stdout.strip(), "planted-secret")
            inside = self.run_inside(security, "find-generic-password", "-s", "maxcode-probe", "-w", str(keychain))
            self.assertNotIn("planted-secret", inside.stdout + inside.stderr)
        finally:
            subprocess.run([security, "delete-keychain", str(keychain)], capture_output=True)


@unittest.skipUnless(os.environ.get("MAXCODE_SYSTEMD_UNITS") == "1" and AVAILABLE and sys.platform == "linux",
                     "systemd escape tests are opt-in on Linux")
class BubblewrapEscapeTests(SandboxBoundaryTests):
    def test_the_user_manager_is_unreachable(self):
        from harness_runtime.systemd_units import manager_environment
        environment = dict(ENVIRONMENT, **manager_environment())
        outside = None
        for _ in range(60):
            # The manager's private socket can exist before it accepts connections.
            outside = subprocess.run(["systemd-run", "--user", "--quiet", "/bin/true"], env=environment,
                                     capture_output=True, timeout=60)
            if outside.returncode == 0:
                break
            time.sleep(0.5)
        self.assertEqual(outside.returncode, 0, outside.stderr)
        command, inside_environment = wrap(["systemd-run", "--user", "--quiet", "/bin/true"], self.policy,
                                           environment)
        inside = subprocess.run(command, env=inside_environment, capture_output=True, timeout=60)
        self.assertNotEqual(inside.returncode, 0)


@unittest.skipUnless(os.environ.get("MAXCODE_SANDBOX_XCODE") == "1" and AVAILABLE and sys.platform == "darwin",
                     "Sandboxed Xcode builds are opt-in on macOS")
class SandboxedXcodeTests(unittest.TestCase):
    """AT-13's build/check fixture: native tasks graded inside the sandbox."""

    def test_swiftpm_and_xcodebuild_tasks_grade_inside_the_sandbox(self):
        tasks = {eval_tasks.load(path)["toolchain"]: path for path in eval_tasks.task_directories()}
        for toolchain in ("swiftpm", "xcodebuild"):
            with self.subTest(toolchain=toolchain):
                passed, log = eval_tasks.grade(tasks[toolchain], with_solution=True, sandboxed=True)
                self.assertTrue(passed, log)
                failed, log = eval_tasks.grade(tasks[toolchain], with_solution=False, sandboxed=True)
                self.assertFalse(failed, log)
        self.assertFalse(shutil.which("xcodebuild") is None)


if __name__ == "__main__":
    unittest.main()
