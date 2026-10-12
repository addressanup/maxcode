import contextlib
import io
import json
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import harness_runtime
import jsonschema
from harness_state import StateError
from harness_runtime import launchd_jobs, service_install, systemd_units
from harness_runtime.cli import main
from harness_runtime.control import Runtime, child_environment, service_lock
from harness_runtime.launchd_jobs import LAUNCHCTL, NOT_FOUND
from harness_runtime.service import ServiceBusy
from harness_runtime.service_install import (LaunchdInstaller, ServiceInstallFailed, SystemdInstaller,
                                             dispatcher_command, install, installation, uninstall)
from harness_runtime.systemd_units import SYSTEMCTL, SupervisorUnitStateUnknown, SupervisorUnitsUnavailable


def completed(argv, code=0, stdout=b""):
    return subprocess.CompletedProcess(argv, code, stdout, b"")


def validator():
    schema = json.loads(Path(harness_runtime.__file__).with_name("diagnostic-cli.v1.schema.json").read_text())
    return jsonschema.Draft202012Validator(schema)


class FakeDispatcher:
    """An installer whose 'service' holds the real service lock in this process."""

    manager, units, name = "launchd", "launchd", "org.maxcode.0123456789abcdef.dispatcher"

    def __init__(self, runtime, *, starts=True):
        self.runtime = runtime
        self.path = runtime.directory / "agent.plist"
        self.starts = starts
        self.active = False
        self.calls = []
        self.stack = contextlib.ExitStack()

    def definition(self, max_active):
        return b"dispatcher --max-active %d" % max_active

    def state(self):
        return {"active": self.active}

    def prepare(self):
        self.calls.append("prepare")

    def _stop(self):
        self.stack.close()
        self.stack = contextlib.ExitStack()
        self.active = False

    def activate(self, was_active):
        self.calls.append(("activate", was_active))
        self._stop()
        if self.starts:
            self.runtime.store.configure_queue(int(self.path.read_bytes().split()[-1]))
            assert self.stack.enter_context(service_lock(self.runtime.directory))
            self.active = True

    def remove(self):
        self.calls.append("remove")
        self._stop()
        self.path.unlink(missing_ok=True)

    def report(self):
        return {"manager": self.manager, "name": self.name, "definition_path": str(self.path),
                "installed": self.path.exists(), "active": self.active}


class InstallFlowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.runtime = Runtime(temporary.name)

    def dispatcher(self, **options):
        dispatcher = FakeDispatcher(self.runtime, **options)
        self.addCleanup(dispatcher._stop)
        return dispatcher

    def test_install_waits_for_the_dispatcher_and_is_idempotent(self):
        dispatcher = self.dispatcher()
        report = install(self.runtime, 2, installer=dispatcher)
        self.assertEqual(report, dict(dispatcher.report(), max_active=2, installed=True, active=True))
        self.assertEqual(dispatcher.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(dispatcher.calls, ["prepare", ("activate", False)])
        self.assertEqual(install(self.runtime, 2, installer=dispatcher)["active"], True)
        self.assertEqual(dispatcher.calls, ["prepare", ("activate", False)])
        validator().validate({"schema_version": 1, "command": "service", "operation_id": None,
                              "result": {"service_installation": report}, "error": None})

    def test_a_changed_setting_restarts_the_installed_dispatcher(self):
        dispatcher = self.dispatcher()
        install(self.runtime, 1, installer=dispatcher)
        self.assertEqual(install(self.runtime, 3, installer=dispatcher)["max_active"], 3)
        self.assertEqual(dispatcher.calls[-1], ("activate", True))
        self.assertEqual(self.runtime.store.queue_status()["max_active"], 3)

    def test_a_foreground_service_blocks_installation(self):
        dispatcher = self.dispatcher()
        with service_lock(self.runtime.directory) as acquired:
            self.assertTrue(acquired)
            with self.assertRaises(ServiceBusy):
                install(self.runtime, 1, installer=dispatcher)
        self.assertEqual(dispatcher.calls, [])
        self.assertFalse(dispatcher.path.exists())

    def test_a_dispatcher_that_never_starts_is_removed(self):
        dispatcher = self.dispatcher(starts=False)
        with self.assertRaises(ServiceInstallFailed):
            install(self.runtime, 1, installer=dispatcher, timeout=0.3)
        self.assertEqual(dispatcher.calls, ["prepare", ("activate", False), "remove"])
        self.assertFalse(dispatcher.path.exists())

    def test_uninstall_removes_and_reports_the_current_limit(self):
        dispatcher = self.dispatcher()
        install(self.runtime, 2, installer=dispatcher)
        report = uninstall(self.runtime, installer=dispatcher)
        self.assertEqual((report["installed"], report["active"], report["max_active"]), (False, False, 2))
        self.assertEqual(dispatcher.calls[-1], "remove")
        with service_lock(self.runtime.directory) as acquired:
            self.assertTrue(acquired)

    def test_invalid_limits_change_nothing(self):
        dispatcher = self.dispatcher()
        for value in (0, 33, True, "2"):
            with self.subTest(value=value), self.assertRaises(StateError):
                install(self.runtime, value, installer=dispatcher)
        self.assertEqual(dispatcher.calls, [])


class FakeSystemctl:
    def __init__(self, unit_path):
        self.unit_path = unit_path
        self.calls = []
        self.active = False
        self.codes = {}

    def __call__(self, argv, **options):
        assert argv[:4] == [SYSTEMCTL, "--user", "--no-pager", "--no-ask-password"], argv
        arguments = argv[4:]
        self.calls.append(arguments)
        if arguments[:2] == ["show", "--property=UnitPath"]:
            return completed(argv, 0, self.unit_path.encode())
        if arguments[0] == "show":
            return completed(argv, 0, b"ActiveState=" + (b"active" if self.active else b"inactive") + b"\n")
        code = self.codes.get(arguments[0], 0)
        if code == 0 and (arguments[0] == "restart" or arguments[:2] == ["enable", "--now"]):
            self.active = True
        if arguments[:2] == ["disable", "--now"]:
            self.active = False
        return completed(argv, code)


class SystemdInstallerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        units = self.home / ".config/systemd/user"
        self.systemctl = FakeSystemctl("%s.control /run/user/1/systemd/transient %s /etc/systemd/user" % (units, units))
        patcher = mock.patch.object(service_install.Path, "home", return_value=self.home)
        patcher.start()
        self.addCleanup(patcher.stop)

    def installer(self, directory="/state"):
        return SystemdInstaller(directory, run=self.systemctl, environment={"X": "1"})

    def test_finds_the_unit_directory_in_this_home(self):
        installer = self.installer()
        self.assertEqual(installer.unit_directory, self.home / ".config/systemd/user")
        self.assertEqual(installer.path.name, installer.name)
        self.assertRegex(installer.name, r"^maxcode-[0-9a-f]{16}-dispatcher\.service$")
        self.systemctl.unit_path = "/etc/systemd/user /usr/lib/systemd/user"
        with self.assertRaises(SupervisorUnitsUnavailable):
            self.installer()

    def test_definition_quotes_every_argument(self):
        directory = '/tmp/state dir/%h$HOME"q\\'
        text = self.installer(directory).definition(2).decode()
        lines = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
        quoted = '"/tmp/state dir/%%h$$HOME\\"q\\\\"'
        command = dispatcher_command("X", 2, "systemd")
        self.assertEqual(command[3:5], ["--state-dir", "X"])
        self.assertEqual(lines["ExecStart"], " ".join(
            ['"%s"' % part for part in command[:4]] + [quoted] + ['"%s"' % part for part in command[5:]]))
        self.assertEqual(lines["Environment"], " ".join(
            '"%s=%s"' % (key, value.replace("%", "%%")) for key, value in sorted(child_environment().items())))
        self.assertEqual(lines["Description"], "maxcode queue service for /tmp/state dir/%%h$HOME\"q\\")
        for key, value in (("Type", "exec"), ("Restart", "on-failure"), ("RestartSec", "5"),
                           ("StartLimitIntervalSec", "300"), ("StartLimitBurst", "5"), ("WantedBy", "default.target")):
            self.assertEqual(lines[key], value)
        with self.assertRaises(StateError):
            self.installer("/tmp/state\nExecStartPre=/bin/false").definition(1)

    def test_activation_enables_or_restarts_and_removal_disables(self):
        installer = self.installer()
        installer.prepare()
        installer.path.write_bytes(installer.definition(1))
        installer.activate(False)
        self.assertEqual(self.systemctl.calls[-2:], [["daemon-reload"], ["enable", "--now", installer.name]])
        installer.activate(True)
        self.assertEqual(self.systemctl.calls[-3:], [["daemon-reload"], ["restart", installer.name],
                                                     ["enable", installer.name]])
        self.assertEqual(installer.report(), {"manager": "systemd", "name": installer.name,
                                              "definition_path": str(installer.path), "installed": True,
                                              "active": True})
        installer.remove()
        self.assertEqual(self.systemctl.calls[-2:], [["disable", "--now", installer.name], ["daemon-reload"]])
        self.assertFalse(installer.path.exists())
        self.systemctl.codes["enable"] = 1
        with self.assertRaises(ServiceInstallFailed):
            installer.activate(False)

    def test_an_unanswered_manager_is_unknown(self):
        installer = self.installer()

        def slow(argv, **options):
            raise subprocess.TimeoutExpired(argv, options["timeout"])
        installer._run = slow
        with self.assertRaises(SupervisorUnitStateUnknown):
            installer.state()


class FakeAgentLaunchctl:
    def __init__(self):
        self.loaded = False
        self.calls = []
        self.bootstrap_code = 0
        self.print_code = None

    def __call__(self, argv, **options):
        assert argv[0] == LAUNCHCTL
        self.calls.append(argv[1:])
        if argv[1] == "print":
            code = self.print_code if self.print_code is not None else (0 if self.loaded else NOT_FOUND)
            return completed(argv, code)
        if argv[1] == "bootstrap":
            plistlib.loads(Path(argv[3]).read_bytes())
            self.loaded = self.bootstrap_code == 0
            return completed(argv, self.bootstrap_code)
        if argv[1] == "bootout":
            self.loaded = False
        return completed(argv, 0)


class LaunchdInstallerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.agents = Path(temporary.name) / "LaunchAgents"
        self.launchctl = FakeAgentLaunchctl()
        self.installer = LaunchdInstaller("/state", run=self.launchctl, uid=501, agents=self.agents)

    def test_definition_is_a_login_agent_restarted_only_after_failure(self):
        self.assertRegex(self.installer.name, r"^org\.maxcode\.[0-9a-f]{16}\.dispatcher$")
        self.assertEqual(plistlib.loads(self.installer.definition(4)), {
            "Label": self.installer.name, "ProgramArguments": dispatcher_command("/state", 4, "launchd"),
            "EnvironmentVariables": child_environment(), "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 5, "Umask": 0o077,
            "StandardInPath": "/dev/null", "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null"})
        self.assertEqual(LaunchdInstaller("/state", uid=501).path,
                         Path.home() / "Library/LaunchAgents" / (self.installer.name + ".plist"))

    def test_activation_reloads_a_loaded_agent_and_removal_unloads_it(self):
        target = "gui/501/" + self.installer.name
        self.installer.prepare()
        self.installer.path.write_bytes(self.installer.definition(1))
        self.installer.activate(False)
        self.assertEqual(self.launchctl.calls, [["print", target], ["bootstrap", "gui/501", str(self.installer.path)],
                                                ["enable", target]])
        self.launchctl.calls.clear()
        self.installer.activate(True)
        self.assertEqual([call[0] for call in self.launchctl.calls], ["print", "bootout", "print", "bootstrap",
                                                                      "enable"])
        self.assertTrue(self.installer.report()["active"])
        self.installer.remove()
        self.assertFalse(self.installer.path.exists())
        self.assertFalse(self.launchctl.loaded)
        self.installer.path.write_bytes(self.installer.definition(1))
        self.launchctl.bootstrap_code = 5
        with self.assertRaises(ServiceInstallFailed):
            self.installer.activate(False)

    def test_unexpected_query_results_are_unknown(self):
        self.launchctl.print_code = 3
        with self.assertRaises(SupervisorUnitStateUnknown):
            self.installer.state()


class InstallCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state = Path(temporary.name) / "state"

    def cli(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--state-dir", str(self.state), *args])
        response = json.loads(output.getvalue())
        validator().validate(response)
        return code, response

    def test_unavailable_hosts_refuse_before_opening_state(self):
        try:
            if sys.platform == "darwin":
                launchd_jobs.require_available(str(self.state))
            else:
                systemd_units.require_available()
        except SupervisorUnitsUnavailable:
            pass
        else:
            self.skipTest("This host can install the queue service")
        code, response = self.cli("service", "install", "--max-active", "1")
        self.assertEqual((code, response["error"]["code"]), (8, "supervisor_units_unavailable"))
        self.assertFalse(self.state.exists())
        code, response = self.cli("service", "install", "--max-active", "0")
        self.assertEqual(code, 2)

    def test_status_reports_installation_where_supported(self):
        code, response = self.cli("service", "status")
        self.assertEqual(code, 0)
        expected = installation(Runtime(self.state))
        if expected is None:
            self.assertNotIn("installation", response["result"]["service"])
        else:
            self.assertEqual(response["result"]["service"]["installation"], expected)
            self.assertFalse(expected["installed"])


if __name__ == "__main__":
    unittest.main()
