import json
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import harness_runtime
import jsonschema
from harness_state import StorageError
from harness_runtime import launchd_jobs, native_service
from harness_runtime.control import Runtime, child_environment
from harness_runtime.launchd_jobs import (LAUNCHCTL, NOT_FOUND, LaunchdJobs, exit_status, job_label, job_prefix,
                                          protected_location)
from harness_runtime.service import DispatchFailed, QueueService
from harness_runtime.store import fixture_config
from harness_runtime.systemd_units import (REFRESH_SECONDS, UNKNOWN_EXIT, SupervisorUnitStateUnknown,
                                           SupervisorUnitsUnavailable, UnitHandle, UnitLauncher)

RUN_ID = "run-" + "c" * 32


class FakeLaunchctl:
    """Answers launchctl like a gui/<uid> domain holding `jobs` (label -> pid, status)."""

    def __init__(self):
        self.jobs = {}
        self.calls = []
        self.timeouts = set()
        self.hidden = set()
        self.bootstrap_code = None
        self.bootout_code = 0

    def exit(self, label, status=0):
        self.jobs[label] = {"pid": None, "status": status}

    def __call__(self, argv, **options):
        assert argv[0] == LAUNCHCTL and "shell" not in options
        assert options["timeout"] == launchd_jobs.COMMAND_TIMEOUT_SECONDS
        verb = argv[1]
        self.calls.append(argv[1:])
        if verb in self.timeouts:
            raise subprocess.TimeoutExpired(argv, options["timeout"])
        if verb == "list":
            rows = ["PID\tStatus\tLabel", "123\t0\tcom.apple.example"]
            rows += ["%s\t%d\t%s" % ("-" if job["pid"] is None else job["pid"], job["status"], label)
                     for label, job in sorted(self.jobs.items()) if label not in self.hidden]
            return subprocess.CompletedProcess(argv, 0, "\n".join(rows).encode(), b"")
        if verb == "print":
            label = argv[2].split("/", 2)[2]
            return subprocess.CompletedProcess(argv, 0 if label in self.jobs else NOT_FOUND, b"", b"")
        if verb == "bootstrap":
            label = plistlib.loads(Path(argv[3]).read_bytes())["Label"]
            if label in self.jobs:
                return subprocess.CompletedProcess(argv, 5, b"", b"Bootstrap failed: 5")
            if self.bootstrap_code is not None:
                return subprocess.CompletedProcess(argv, self.bootstrap_code, b"", b"")
            self.jobs[label] = {"pid": 4242, "status": 0}
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if verb == "bootout":
            label = argv[2].split("/", 2)[2]
            if self.bootout_code == 0:
                self.jobs.pop(label, None)
            return subprocess.CompletedProcess(argv, self.bootout_code, b"", b"")
        raise AssertionError("unexpected launchctl call %r" % argv)

    def verbs(self):
        return [call[0] for call in self.calls]


class Clock:
    def __init__(self):
        self.now = 50.0

    def __call__(self):
        return self.now


class LabelAndLocationTests(unittest.TestCase):
    def test_labels_are_fixed_per_directory_and_run(self):
        self.assertEqual(job_label("/state/one", RUN_ID), job_label("/state/one", RUN_ID))
        self.assertNotEqual(job_prefix("/state/one"), job_prefix("/state/two"))
        self.assertRegex(job_label("/state/one", RUN_ID), r"^org\.maxcode\.[0-9a-f]{16}\.run-c{32}$")
        for invalid in ("run-1", "task-" + "c" * 32, None, RUN_ID + "\n"):
            with self.subTest(run=invalid), self.assertRaises(StorageError):
                job_label("/state/one", invalid)
        jobs = LaunchdJobs("/state/one", run=FakeLaunchctl(), uid=501)
        self.assertEqual(jobs.run_id(job_label("/state/one", RUN_ID)), RUN_ID)
        self.assertIsNone(jobs.run_id(job_label("/state/two", RUN_ID)))
        self.assertIsNone(jobs.run_id(jobs.prefix + "run-zz"))

    def test_protected_folders_are_recognized(self):
        home = Path.home()
        for path, folder in ((home / "Desktop", home / "Desktop"), (home / "Desktop/x/y", home / "Desktop"),
                             (home / "Documents/p", home / "Documents"), (home / "Downloads/a", home / "Downloads"),
                             (home / "Library/Mobile Documents/c", home / "Library/Mobile Documents")):
            with self.subTest(path=path):
                self.assertEqual(protected_location(path), str(folder))
        self.assertEqual(protected_location("/Volumes/USB/state"), "/Volumes")
        for path in (home, home / ".local/state/maxcode", home / "DesktopNotes", "/tmp/x", "/opt/maxcode"):
            with self.subTest(path=path):
                self.assertIsNone(protected_location(path))


class AvailabilityTests(unittest.TestCase):
    def test_requires_macos(self):
        with mock.patch.object(launchd_jobs.sys, "platform", "linux"), self.assertRaises(SupervisorUnitsUnavailable):
            launchd_jobs.require_available("/tmp/state")

    def test_refuses_protected_runtime_or_state(self):
        desktop = str(Path.home() / "Desktop" / "venv")
        with mock.patch.object(launchd_jobs.sys, "platform", "darwin"), \
                mock.patch.object(launchd_jobs.os, "getuid", return_value=501), \
                mock.patch.object(launchd_jobs.os, "geteuid", return_value=501), \
                mock.patch.object(launchd_jobs.os, "access", return_value=True), \
                mock.patch.object(launchd_jobs.Path, "is_file", return_value=True), \
                mock.patch.object(launchd_jobs.sys, "executable", "/opt/py/bin/python3"), \
                mock.patch.object(launchd_jobs.sys, "prefix", "/opt/py"), \
                mock.patch.object(native_service, "__file__", "/opt/site/harness_runtime/native_service.py"):
            for change, location in (({"executable": desktop + "/bin/python3"}, "interpreter"),
                                     ({"prefix": desktop}, "interpreter prefix"),
                                     ({"__file__": desktop + "/site/harness_runtime/native_service.py"},
                                      "installed package")):
                target = native_service if "__file__" in change else launchd_jobs.sys
                name, value = next(iter(change.items()))
                with self.subTest(location=location), mock.patch.object(target, name, value), \
                        self.assertRaises(SupervisorUnitsUnavailable) as caught:
                    launchd_jobs.require_available("/tmp/state")
                self.assertIn("The %s is inside" % location, str(caught.exception))
            with self.assertRaises(SupervisorUnitsUnavailable) as caught:
                launchd_jobs.require_available(Path.home() / "Documents" / "state")
            self.assertIn("The state directory is inside %s" % (Path.home() / "Documents"), str(caught.exception))
            failing = mock.Mock(return_value=subprocess.CompletedProcess([], 113, b"", b""))
            with mock.patch.object(launchd_jobs.subprocess, "run", failing), \
                    self.assertRaises(SupervisorUnitsUnavailable):
                launchd_jobs.require_available("/tmp/state")
            self.assertEqual(failing.call_args.args[0], [LAUNCHCTL, "print", "gui/501"])


class LaunchdJobsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.launchctl = FakeLaunchctl()
        self.jobs = LaunchdJobs(self.directory, run=self.launchctl, uid=501)
        self.label = job_label(self.directory, RUN_ID)

    def plist(self):
        return self.directory / "launchd" / (self.label + ".plist")

    def test_launch_writes_a_private_fixed_plist_and_bootstraps_it(self):
        self.assertEqual(self.jobs.launch("task-" + "d" * 32, RUN_ID), self.label)
        self.assertEqual(self.launchctl.calls, [["bootstrap", "gui/501", str(self.plist())]])
        self.assertEqual(self.plist().stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.directory / "launchd").stat().st_mode & 0o777, 0o700)
        configuration = plistlib.loads(self.plist().read_bytes())
        self.assertEqual(configuration, {
            "Label": self.label,
            "ProgramArguments": [sys.executable, "-m", "harness_runtime.supervisor", "--state-dir",
                                 str(self.directory), "--task-id", "task-" + "d" * 32],
            "EnvironmentVariables": child_environment(), "WorkingDirectory": str(self.directory),
            "RunAtLoad": True, "KeepAlive": False, "AbandonProcessGroup": False, "Umask": 0o077,
            "StandardInPath": "/dev/null", "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null",
            "ProcessType": "Interactive"})

    def test_refused_bootstrap_watches_a_loaded_label_or_removes_the_plist(self):
        self.launchctl.jobs[self.label] = {"pid": 7, "status": 0}
        self.assertEqual(self.jobs.launch("task-x", RUN_ID), self.label)
        self.assertEqual(self.launchctl.verbs(), ["bootstrap", "list"])
        self.launchctl.jobs.clear()
        self.launchctl.bootstrap_code = 37
        with self.assertRaises(OSError):
            self.jobs.launch("task-x", RUN_ID)
        self.assertFalse(self.plist().exists())

    def test_states_read_one_table_and_confirm_absence(self):
        running, exited, failed, killed = (job_label(self.directory, "run-%s" % (c * 32)) for c in "1234")
        self.launchctl.jobs = {running: {"pid": 9, "status": 0}, exited: {"pid": None, "status": 0},
                               failed: {"pid": None, "status": 3}, killed: {"pid": None, "status": -9}}
        missing = job_label(self.directory, "run-" + "5" * 32)
        states = self.jobs.states([running, exited, failed, killed, missing])
        self.assertEqual([exit_status(states[label]) for label in (running, exited, failed, killed, missing)],
                         [None, 0, 3, -9, UNKNOWN_EXIT])
        self.assertEqual(self.launchctl.verbs(), ["list", "print"])
        self.assertEqual(self.jobs.states([]), {})

    def test_disagreeing_views_and_failures_are_unknown(self):
        self.launchctl.jobs[self.label] = {"pid": 1, "status": 0}
        self.launchctl.hidden.add(self.label)
        with self.assertRaises(SupervisorUnitStateUnknown):
            self.jobs.states([self.label])
        for verb in ("list", "bootstrap", "bootout"):
            self.launchctl.timeouts = {verb}
            with self.subTest(verb=verb), self.assertRaises(SupervisorUnitStateUnknown):
                if verb == "list":
                    self.jobs.listed()
                elif verb == "bootstrap":
                    self.jobs.launch("task-x", RUN_ID)
                else:
                    self.jobs.remove(self.label, {"loaded": True, "pid": None, "status": 0})
        broken = LaunchdJobs(self.directory, uid=501, run=lambda argv, **options: subprocess.CompletedProcess(
            argv, 0, b"PID\tStatus\tLabel\nx\t0\t" + self.label.encode(), b""))
        with self.assertRaises(SupervisorUnitStateUnknown):
            broken.listed()

    def test_removal_needs_an_exited_job(self):
        self.jobs.launch("task-x", RUN_ID)
        self.assertFalse(self.jobs.remove(self.label, {"loaded": True, "pid": 4242, "status": 0}))
        self.assertNotIn("bootout", self.launchctl.verbs())
        self.launchctl.bootout_code = 5
        self.assertFalse(self.jobs.remove(self.label, {"loaded": True, "pid": None, "status": 0}))
        self.assertTrue(self.plist().exists())
        self.launchctl.bootout_code = 0
        self.assertTrue(self.jobs.remove(self.label, {"loaded": True, "pid": None, "status": 0}))
        self.assertEqual(self.launchctl.calls[-1], ["bootout", "gui/501/" + self.label])
        self.assertFalse(self.plist().exists())
        self.assertTrue(self.jobs.remove(self.label, {"loaded": False, "pid": None, "status": UNKNOWN_EXIT}))

    def test_prune_deletes_only_this_directorys_unloaded_plists(self):
        self.jobs.launch("task-x", RUN_ID)
        other = self.directory / "launchd" / "notes.txt"
        other.write_text("keep")
        stranger = self.directory / "launchd" / (job_label("/elsewhere", RUN_ID) + ".plist")
        stranger.write_text("keep")
        self.jobs.prune([self.label])
        self.assertTrue(self.plist().exists())
        self.jobs.prune([])
        self.assertFalse(self.plist().exists())
        self.assertTrue(other.exists() and stranger.exists())
        LaunchdJobs(self.directory / "absent", run=self.launchctl, uid=501).prune([])

    def test_unsafe_job_directory_is_refused(self):
        (self.directory / "launchd").mkdir(mode=0o755)
        (self.directory / "launchd").chmod(0o755)
        with self.assertRaises(StorageError):
            self.jobs.launch("task-x", RUN_ID)


class LaunchdLauncherTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.runtime = Runtime(temporary.name)
        self.store = self.runtime.store
        self.store.configure_queue(1)
        self.launchctl = FakeLaunchctl()
        self.clock = Clock()
        self.jobs = LaunchdJobs(self.runtime.directory, run=self.launchctl, uid=501)
        self.launcher = UnitLauncher(self.runtime, self.jobs, clock=self.clock)
        self.service = QueueService(self.runtime, self.launcher)

    def submit(self, key):
        return self.store.submit(fixture_config(), idempotency_key=key)["snapshot"]["task_id"]

    def label(self, task):
        return job_label(self.runtime.directory, self.store.get(task)["run_id"])

    def tick(self):
        self.clock.now += REFRESH_SECONDS
        self.service.tick()

    def test_pending_job_is_watched_and_a_failed_one_stops_dispatch(self):
        task = self.submit("pending")
        self.tick()
        self.tick()
        self.assertEqual(self.launchctl.verbs().count("bootstrap"), 1)
        self.launchctl.exit(self.label(task), 1)
        with self.assertRaises(DispatchFailed):
            self.tick()
        self.assertIn(self.label(task), self.launchctl.jobs)
        self.assertNotIn("bootout", self.launchctl.verbs())

    def test_clean_exit_is_removed_and_relaunched_or_released_after_claim(self):
        task = self.submit("capacity")
        self.tick()
        self.launchctl.exit(self.label(task), 0)
        self.tick()
        self.assertEqual(self.launchctl.verbs().count("bootstrap"), 2)
        self.assertIn("bootout", self.launchctl.verbs())
        self.store.claim(task, "owner-test", 1)
        self.launchctl.exit(self.label(task), 0)
        self.tick()
        self.assertNotIn(self.label(task), self.launchctl.jobs)
        self.assertEqual(self.service.children, {})

    def test_reconcile_watches_running_jobs_removes_exited_and_prunes_plists(self):
        running, exited = self.submit("running"), self.submit("exited")
        self.launchctl.jobs[self.label(running)] = {"pid": 5, "status": 0}
        self.launchctl.exit(self.label(exited), 2)
        stranger = job_label(self.runtime.directory, "run-" + "e" * 32)
        self.launchctl.exit(stranger, 0)
        stale = self.runtime.directory / "launchd" / (job_label(self.runtime.directory, "run-" + "f" * 32) + ".plist")
        stale.parent.mkdir(mode=0o700)
        stale.write_bytes(b"")
        watched = self.launcher.reconcile()
        self.assertEqual(list(watched), [running])
        self.assertIsInstance(watched[running], UnitHandle)
        self.assertIsNone(watched[running].poll())
        self.assertNotIn(self.label(exited), self.launchctl.jobs)
        self.assertIn(stranger, self.launchctl.jobs)
        self.assertFalse(stale.exists())


class LaunchdCliTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform in ("linux", "darwin"), "POSIX CLI")
    def test_this_checkout_cannot_run_launchd_jobs(self):
        # On Linux the platform is wrong; on this Mac the checkout is on the Desktop.
        try:
            launchd_jobs.require_available(tempfile.gettempdir())
        except SupervisorUnitsUnavailable:
            pass
        else:
            self.skipTest("This runtime can run launchd jobs")
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state"
            result = subprocess.run([sys.executable, "-m", "harness_runtime", "--state-dir", str(state), "service",
                                     "run", "--max-active", "1", "--supervisor-units", "launchd"],
                                    env=child_environment(), capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 8, result.stdout + result.stderr)
            response = json.loads(result.stdout)
            schema = json.loads(Path(harness_runtime.__file__).with_name("diagnostic-cli.v1.schema.json").read_text())
            jsonschema.Draft202012Validator(schema).validate(response)
            self.assertEqual(response["error"]["code"], "supervisor_units_unavailable")
            self.assertFalse(state.exists())
        self.assertEqual(os.environ.get("MAXCODE_UNUSED"), None)


if __name__ == "__main__":
    unittest.main()
