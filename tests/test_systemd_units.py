import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import harness_runtime
import jsonschema
from harness_state import InvalidSnapshot, StorageError
from harness_runtime import systemd_units
from harness_runtime.control import Runtime, child_environment
from harness_runtime.service import DispatchFailed, QueueService, run_service
from harness_runtime.store import fixture_config
from harness_runtime.systemd_units import (SYSTEMCTL, SYSTEMD_RUN, UNKNOWN_EXIT, SupervisorUnitStateUnknown,
                                           SupervisorUnitsUnavailable, SystemdUnits, UnitHandle, UnitLauncher,
                                           empty, exit_status, unit_name, unit_prefix)


def running(name):
    return {"Id": name, "LoadState": "loaded", "ActiveState": "active", "SubState": "running",
            "Result": "success", "ExecMainStatus": "0", "ControlGroup": "/app.slice/" + name, "TasksCurrent": "1"}


class FakeManager:
    """Answers systemd-run and systemctl like a user manager holding `units`."""

    def __init__(self):
        self.units = {}
        self.calls = []
        self.timeouts = set()
        self.create_on_failed_launch = None

    def exit(self, name, status=0, *, leftover=False):
        fields = self.units[name]
        fields.update(ExecMainStatus=str(status), ControlGroup="/app.slice/" + name if leftover else "",
                      TasksCurrent="1" if leftover else "[not set]")
        if status == 0:
            fields.update(ActiveState="active", SubState="exited", Result="success")
        else:
            fields.update(ActiveState="failed", SubState="failed", Result="exit-code")

    def __call__(self, argv, **options):
        self.calls.append(list(argv))
        assert "shell" not in options and options["timeout"] == systemd_units.COMMAND_TIMEOUT_SECONDS
        verb = "launch" if argv[0] == SYSTEMD_RUN else argv[3]
        if verb in self.timeouts:
            raise subprocess.TimeoutExpired(argv, options["timeout"])
        if verb == "launch":
            name = next(item[len("--unit="):] for item in argv if item.startswith("--unit="))
            if name in self.units:
                return subprocess.CompletedProcess(argv, 1, b"", b"Unit was already loaded")
            if self.create_on_failed_launch is not None:
                if self.create_on_failed_launch:
                    self.units[name] = running(name)
                    self.exit(name, 203)
                return subprocess.CompletedProcess(argv, 1, b"", b"Failed")
            self.units[name] = running(name)
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if verb == "show":
            names = [item for item in argv[4:] if not item.startswith("--")]
            blocks = []
            for name in names:
                fields = self.units.get(name, {"Id": name, "LoadState": "not-found", "ActiveState": "inactive",
                                               "SubState": "dead", "Result": "success", "ExecMainStatus": "0",
                                               "ControlGroup": "", "TasksCurrent": "[not set]"})
                blocks.append("\n".join("%s=%s" % item for item in sorted(fields.items())))
            return subprocess.CompletedProcess(argv, 0, ("\n\n".join(blocks) + "\n").encode(), b"")
        if verb == "list-units":
            prefix = argv[-1][:-len("*.service")]
            lines = ["%s loaded %s %s maxcode supervisor" % (name, fields["ActiveState"], fields["SubState"])
                     for name, fields in sorted(self.units.items()) if name.startswith(prefix)]
            return subprocess.CompletedProcess(argv, 0, "\n".join(lines).encode(), b"")
        if verb in ("stop", "reset-failed"):
            self.units.pop(argv[4], None)
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        raise AssertionError("unexpected command %r" % argv)

    def verbs(self):
        return ["launch" if argv[0] == SYSTEMD_RUN else argv[3] for argv in self.calls]


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def advance(self):
        self.now += systemd_units.REFRESH_SECONDS


class UnitNamingTests(unittest.TestCase):
    def test_names_are_fixed_per_directory_and_run(self):
        run = "run-" + "a" * 32
        self.assertEqual(unit_name("/state/one", run), unit_name("/state/one", run))
        self.assertNotEqual(unit_prefix("/state/one"), unit_prefix("/state/two"))
        self.assertRegex(unit_name("/state/one", run), r"^maxcode-[0-9a-f]{16}-run-a{32}\.service$")
        for invalid in ("run-short", "task-" + "a" * 32, "run-" + "A" * 32, None, "run-" + "a" * 32 + ";x"):
            with self.subTest(run=invalid), self.assertRaises(StorageError):
                unit_name("/state/one", invalid)

    def test_run_ids_come_only_from_this_directory(self):
        units = SystemdUnits("/state/one", environment={}, run=FakeManager())
        run = "run-" + "b" * 32
        self.assertEqual(units.run_id(unit_name("/state/one", run)), run)
        self.assertIsNone(units.run_id(unit_name("/state/two", run)))
        self.assertIsNone(units.run_id(units.prefix + "run-zz.service"))
        self.assertIsNone(units.run_id(units.prefix + run + ".scope"))


class ExitStatusTests(unittest.TestCase):
    def test_states_map_to_exit_codes(self):
        base = running("u.service")
        cases = [
            ({}, None),
            ({"ActiveState": "activating", "SubState": "start"}, None),
            ({"ActiveState": "deactivating", "SubState": "stop-sigterm"}, None),
            ({"ActiveState": "active", "SubState": "exited", "ExecMainStatus": "0"}, 0),
            ({"ActiveState": "failed", "ExecMainStatus": "3"}, 3),
            ({"ActiveState": "failed", "ExecMainStatus": "9", "Result": "signal"}, 9),
            ({"ActiveState": "failed", "ExecMainStatus": "0", "Result": "timeout"}, 1),
            ({"ActiveState": "inactive", "ExecMainStatus": "0"}, 0),
            ({"LoadState": "not-found"}, UNKNOWN_EXIT),
            ({"ActiveState": "active", "SubState": "exited", "ExecMainStatus": "[not set]"}, UNKNOWN_EXIT),
        ]
        for changes, expected in cases:
            with self.subTest(changes=changes):
                self.assertEqual(exit_status(dict(base, **changes)), expected)

    def test_only_a_missing_group_or_zero_tasks_is_empty(self):
        self.assertTrue(empty({"ControlGroup": "", "TasksCurrent": "[not set]"}))
        self.assertTrue(empty({"ControlGroup": "/x", "TasksCurrent": "0"}))
        self.assertFalse(empty({"ControlGroup": "/x", "TasksCurrent": "1"}))
        self.assertFalse(empty({"ControlGroup": "/x", "TasksCurrent": "[not set]"}))
        self.assertFalse(empty({}))


class SystemdUnitsTests(unittest.TestCase):
    def setUp(self):
        self.manager = FakeManager()
        self.units = SystemdUnits("/state/one", environment={"MARKER": "1"}, run=self.manager)
        self.run = "run-" + "c" * 32
        self.name = unit_name("/state/one", self.run)

    def test_launch_uses_a_fixed_command_and_minimal_environment(self):
        self.assertEqual(self.units.launch("task-" + "d" * 32, self.run), self.name)
        argv = self.manager.calls[0]
        self.assertEqual(argv[:5], [SYSTEMD_RUN, "--user", "--no-ask-password", "--quiet", "--unit=" + self.name])
        for option in ("--property=Type=exec", "--property=RemainAfterExit=yes", "--property=StandardOutput=null",
                       "--property=StandardError=null", "--working-directory=/state/one"):
            self.assertIn(option, argv)
        expected_env = ["--setenv=%s=%s" % item for item in sorted(child_environment().items())]
        separator = argv.index("--")
        self.assertEqual([item for item in argv[:separator] if item.startswith("--setenv=")], expected_env)
        self.assertEqual(argv[separator + 1:], [sys.executable, "-m", "harness_runtime.supervisor",
                                                "--state-dir", "/state/one", "--task-id", "task-" + "d" * 32])

    def test_refused_launch_watches_an_existing_unit(self):
        self.manager.units[self.name] = running(self.name)
        self.assertEqual(self.units.launch("task-x", self.run), self.name)
        self.assertEqual(self.manager.verbs(), ["launch", "show"])

    def test_failed_launch_without_a_unit_raises(self):
        self.manager.create_on_failed_launch = False
        with self.assertRaises(OSError):
            self.units.launch("task-x", self.run)
        self.manager.create_on_failed_launch = True
        self.manager.units.clear()
        self.assertEqual(self.units.launch("task-x", self.run), self.name)
        self.assertEqual(exit_status(self.units.states([self.name])[self.name]), 203)

    def test_unanswered_manager_is_unknown_never_absent(self):
        for verb in ("launch", "show", "list-units", "stop"):
            self.manager.timeouts = {verb}
            with self.subTest(verb=verb), self.assertRaises(SupervisorUnitStateUnknown):
                if verb == "launch":
                    self.units.launch("task-x", self.run)
                elif verb == "show":
                    self.units.states([self.name])
                elif verb == "list-units":
                    self.units.listed()
                else:
                    self.manager.units[self.name] = running(self.name)
                    self.manager.exit(self.name)
                    self.units.remove(self.name, self.manager.units[self.name])

    def test_incomplete_or_failed_show_is_unknown(self):
        failing = SystemdUnits("/state/one", environment={},
                               run=lambda argv, **options: subprocess.CompletedProcess(argv, 1, b"", b""))
        with self.assertRaises(SupervisorUnitStateUnknown):
            failing.states([self.name])
        partial = SystemdUnits("/state/one", environment={},
                               run=lambda argv, **options: subprocess.CompletedProcess(argv, 0, b"Id=other\n", b""))
        with self.assertRaises(SupervisorUnitStateUnknown):
            partial.states([self.name])
        self.assertEqual(failing.states([]), {})

    def test_removal_needs_an_exited_empty_unit(self):
        self.manager.units[self.name] = running(self.name)
        self.assertFalse(self.units.remove(self.name, self.manager.units[self.name]))
        self.manager.exit(self.name, leftover=True)
        self.assertFalse(self.units.remove(self.name, self.manager.units[self.name]))
        self.assertNotIn("stop", self.manager.verbs())
        self.manager.exit(self.name)
        self.assertTrue(self.units.remove(self.name, self.manager.units[self.name]))
        self.assertEqual(self.manager.calls[-1], [SYSTEMCTL, "--user", "--no-pager", "stop", self.name])
        self.manager.units[self.name] = running(self.name)
        self.manager.exit(self.name, 4)
        self.assertTrue(self.units.remove(self.name, self.manager.units[self.name]))
        self.assertEqual(self.manager.calls[-1][3], "reset-failed")
        self.assertTrue(self.units.remove(self.name, {"LoadState": "not-found"}))

    def test_listing_keeps_only_this_directory(self):
        other = unit_name("/state/two", self.run)
        for name in (self.name, other):
            self.manager.units[name] = running(name)
        self.manager.units[self.units.prefix + "run-zz.service"] = running("bad")
        self.assertEqual(self.units.listed(), [self.name])


class UnitLauncherTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.runtime = Runtime(temporary.name)
        self.store = self.runtime.store
        self.store.configure_queue(1)
        self.manager = FakeManager()
        self.clock = Clock()
        self.units = SystemdUnits(self.runtime.directory, environment={}, run=self.manager)
        self.launcher = UnitLauncher(self.runtime, self.units, clock=self.clock)
        self.service = QueueService(self.runtime, self.launcher)

    def submit(self, key):
        return self.store.submit(fixture_config(), idempotency_key=key)["snapshot"]["task_id"]

    def name(self, task):
        return unit_name(self.runtime.directory, self.store.get(task)["run_id"])

    def tick(self):
        self.clock.advance()
        self.service.tick()

    def test_pending_unit_is_watched_not_relaunched(self):
        task = self.submit("pending")
        self.tick()
        self.assertEqual(list(self.service.children), [task])
        for _ in range(3):
            self.tick()
        self.assertEqual(self.manager.verbs().count("launch"), 1)

    def test_failed_preclaim_unit_stops_dispatch_and_is_kept(self):
        task = self.submit("fails")
        self.tick()
        self.manager.exit(self.name(task), 1)
        with self.assertRaises(DispatchFailed):
            self.tick()
        self.assertIn(self.name(task), self.manager.units)
        self.assertNotIn("reset-failed", self.manager.verbs())

    def test_clean_preclaim_exit_is_removed_and_relaunched(self):
        task = self.submit("capacity")
        self.tick()
        self.manager.exit(self.name(task), 0)
        self.tick()
        self.assertEqual(self.manager.verbs().count("launch"), 2)
        self.assertIn("stop", self.manager.verbs())

    def test_claimed_run_unit_is_removed_after_exit(self):
        task = self.submit("claimed")
        self.tick()
        self.assertIsNotNone(self.store.claim(task, "owner-test", 1))
        self.manager.exit(self.name(task), 0)
        self.tick()
        self.assertNotIn(self.name(task), self.manager.units)
        self.assertEqual(self.service.children, {})
        self.assertEqual(self.manager.verbs().count("launch"), 1)

    def test_unit_with_processes_is_kept(self):
        task = self.submit("leftover")
        self.tick()
        self.store.claim(task, "owner-test", 1)
        self.manager.exit(self.name(task), 0, leftover=True)
        self.tick()
        self.assertIn(self.name(task), self.manager.units)
        self.assertNotIn("stop", self.manager.verbs())

    def test_refreshes_are_batched_and_rate_limited(self):
        self.store.configure_queue(3)
        for key in ("a", "b", "c"):
            self.submit(key)
        self.tick()
        self.service.tick()
        shows = self.manager.verbs().count("show")
        self.assertEqual(shows, 1)
        self.service.tick()
        self.service.tick()
        self.assertEqual(self.manager.verbs().count("show"), shows)
        self.tick()
        self.assertEqual(self.manager.verbs().count("show"), shows + 1)
        self.assertEqual(len([item for item in self.manager.calls[-1] if item.endswith(".service")]), 3)

    def test_vanished_unit_counts_as_an_unknown_preclaim_exit(self):
        task = self.submit("vanished")
        self.tick()
        self.manager.units.clear()
        with self.assertRaises(DispatchFailed):
            self.tick()
        self.assertEqual(self.store.get(task)["run_state"], "queued")

    def test_reconcile_watches_running_units_and_removes_exited_ones(self):
        running_task, exited_task = self.submit("running"), self.submit("exited")
        for task in (running_task, exited_task):
            self.manager.units[self.name(task)] = running(self.name(task))
        self.manager.exit(self.name(exited_task), 1)
        stranger = unit_name(self.runtime.directory, "run-" + "e" * 32)
        self.manager.units[stranger] = running(stranger)
        self.manager.exit(stranger, 0)
        watched = self.launcher.reconcile()
        self.assertEqual(list(watched), [running_task])
        self.assertIsInstance(watched[running_task], UnitHandle)
        self.assertNotIn(self.name(exited_task), self.manager.units)
        self.assertIn(stranger, self.manager.units)

    def test_launch_skips_tasks_that_are_no_longer_queued(self):
        task = self.submit("cancelled")
        self.store.cancel(task, idempotency_key="cancel")
        self.assertIsNone(self.launcher.launch(task))
        self.assertEqual(self.manager.calls, [])


class SupervisorUnitInterfaceTests(unittest.TestCase):
    def test_unavailable_off_linux_or_without_a_manager(self):
        with mock.patch.object(systemd_units.sys, "platform", "darwin"):
            with self.assertRaises(SupervisorUnitsUnavailable):
                systemd_units.require_available()
        with mock.patch.object(systemd_units.sys, "platform", "linux"), \
                mock.patch.object(systemd_units, "_user_manager_socket", return_value=(None, "missing")), \
                mock.patch.object(systemd_units.Path, "is_file", return_value=True), \
                mock.patch.object(systemd_units.os, "access", return_value=True), \
                mock.patch.object(systemd_units.os, "getuid", return_value=1000), \
                mock.patch.object(systemd_units.os, "geteuid", return_value=1000):
            with self.assertRaises(SupervisorUnitsUnavailable):
                systemd_units.manager_environment()

    def test_service_rejects_unknown_modes(self):
        with tempfile.TemporaryDirectory() as temporary, self.assertRaises(InvalidSnapshot):
            run_service(Runtime(temporary), 1, "upstart")

    @unittest.skipUnless(sys.platform in ("linux", "darwin"), "POSIX CLI")
    def test_cli_rejects_units_before_opening_state(self):
        try:
            systemd_units.require_available()
        except SupervisorUnitsUnavailable:
            pass
        else:
            self.skipTest("A systemd user manager is available here")
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state"
            argv = [sys.executable, "-m", "harness_runtime", "--state-dir", str(state), "service", "run",
                    "--max-active", "1", "--supervisor-units", "systemd"]
            result = subprocess.run(argv, env=child_environment(), capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 8, result.stdout + result.stderr)
            response = json.loads(result.stdout)
            schema = json.loads(Path(harness_runtime.__file__).with_name("diagnostic-cli.v1.schema.json").read_text())
            jsonschema.Draft202012Validator(schema).validate(response)
            self.assertEqual(response["error"]["code"], "supervisor_units_unavailable")
            self.assertFalse(state.exists())
            invalid = subprocess.run(argv[:-1] + ["upstart"], env=child_environment(), capture_output=True,
                                     text=True, timeout=60)
            self.assertEqual(invalid.returncode, 2)
            self.assertFalse(state.exists())


if __name__ == "__main__":
    unittest.main()
