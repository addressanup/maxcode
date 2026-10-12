import contextlib
import copy
import io
import json
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import jsonschema
import harness_runtime
from harness_runtime.cli import main
from harness_runtime.control import Runtime
from harness_runtime.native_service import _user_manager_socket, preflight
from harness_runtime.resource_limits import ResourceLimitUnavailable, require_limits
from harness_runtime.store import fixture_config


MODULE = "harness_runtime.native_service."


class NativeServiceProbeTests(unittest.TestCase):
    def probe(self, platform="darwin", *, uid=501, euid=501, result=0, error=None, location=None):
        with (patch(MODULE + "sys.platform", platform),
              patch(MODULE + "runtime_location_problem", return_value=location),
              patch(MODULE + "os.getuid", return_value=uid, create=True),
              patch(MODULE + "os.geteuid", return_value=euid, create=True),
              patch(MODULE + "Path.is_file", return_value=True),
              patch(MODULE + "os.access", return_value=True),
              patch(MODULE + "_user_manager_socket", return_value=(Path("/run/user/501"), None)),
              patch(MODULE + "subprocess.run", return_value=SimpleNamespace(returncode=result),
                    side_effect=error) as run):
            report = preflight()
        return report, run

    def test_mac_queries_only_current_gui_domain_with_no_caller_environment(self):
        with patch.dict(os.environ, {"PATH": "/untrusted", "PROVIDER_KEY": "secret-marker",
                                     "DBUS_SESSION_BUS_ADDRESS": "tcp:host=remote,port=1234",
                                     "DYLD_INSERT_LIBRARIES": "/untrusted/library"}):
            report, run = self.probe()
        self.assertEqual(report["manager"], "launchd")
        self.assertTrue(report["manager_reachable"])
        self.assertEqual(report["probe_reason_code"], "service_manager_observed")
        self.assertEqual((report["schema_version"], report["installation_supported"], report["reason_code"]),
                         (2, True, None))
        self.assertFalse(report["logout_survival_supported"])
        self.assertNotIn("resource_limits_supported", report)
        protected, _ = self.probe(location=("installed package", "/Users/u/Desktop"))
        self.assertEqual((protected["installation_supported"], protected["reason_code"]),
                         (False, "service_runtime_in_protected_folder"))
        run.assert_called_once_with(
            ["/bin/launchctl", "print", "gui/501"],
            env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C", "LC_ALL": "C"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, timeout=2, check=False)
        self.assertNotIn("secret-marker", json.dumps(report))

    def test_linux_queries_private_user_manager_without_remote_or_system_fallback(self):
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/untrusted",
                                     "DBUS_SESSION_BUS_ADDRESS": "tcp:host=remote,port=1234",
                                     "SYSTEMD_BUS_ADDRESS": "unix:path=/run/systemd/private",
                                     "LD_PRELOAD": "/untrusted/library"}):
            report, run = self.probe("linux", location=("interpreter", "/Volumes"))
        self.assertTrue(report["manager_reachable"])
        self.assertEqual(report["manager"], "systemd")
        # Protected folders limit only launchd background jobs.
        self.assertEqual((report["installation_supported"], report["reason_code"]), (True, None))
        run.assert_called_once_with(
            ["/usr/bin/systemctl", "--user", "--no-pager", "--no-ask-password", "show", "--property=Version"],
            env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C", "LC_ALL": "C",
                 "XDG_RUNTIME_DIR": "/run/user/501",
                 "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/501/systemd/private"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, timeout=2, check=False)

    def test_unsupported_platform_and_root_or_mixed_identity_never_query(self):
        for platform, uid, euid, reason in (
                ("win32", 501, 501, "service_platform_unsupported"),
                ("freebsd14", 501, 501, "service_platform_unsupported"),
                ("darwin", 0, 0, "service_user_identity_unsupported"),
                ("linux", 501, 0, "service_user_identity_unsupported"),
                ("darwin", 501, 502, "service_user_identity_unsupported")):
            with self.subTest(platform=platform, uid=uid, euid=euid):
                report, run = self.probe(platform, uid=uid, euid=euid)
                self.assertEqual(report["probe_reason_code"], reason)
                self.assertFalse(report["manager_reachable"])
                run.assert_not_called()

    def test_nonzero_failed_and_timed_out_probes_never_claim_support_or_leak_errors(self):
        for result, error, reason in (
                (1, None, "service_manager_query_failed"),
                (-9, None, "service_manager_query_failed"),
                (0, PermissionError("secret-marker"), "service_manager_query_unavailable"),
                (0, FileNotFoundError("secret-marker"), "service_manager_query_unavailable"),
                (0, subprocess.TimeoutExpired(["secret-marker"], 2), "service_manager_query_timeout")):
            for platform in ("darwin", "linux"):
                with self.subTest(platform=platform, error=error, result=result):
                    report, run = self.probe(platform, result=result, error=error)
                    self.assertEqual(report["probe_reason_code"], reason)
                    self.assertFalse(report["manager_reachable"])
                    self.assertFalse(report["installation_supported"])
                    self.assertNotIn("secret-marker", json.dumps(report))
                    self.assertEqual(run.call_count, 1)

    def test_missing_executable_or_socket_never_launches_query(self):
        for platform in ("darwin", "linux"):
            with (self.subTest(platform=platform), patch(MODULE + "sys.platform", platform),
                  patch(MODULE + "os.getuid", return_value=501),
                  patch(MODULE + "os.geteuid", return_value=501),
                  patch(MODULE + "subprocess.run") as run):
                for exists, executable in ((False, True), (True, False)):
                    with (patch(MODULE + "Path.is_file", return_value=exists),
                          patch(MODULE + "os.access", return_value=executable)):
                        self.assertEqual(preflight()["probe_reason_code"], "service_manager_executable_unavailable")
                if platform == "linux":
                    for reason in ("user_manager_socket_unavailable", "user_manager_socket_unsafe"):
                        with (patch(MODULE + "Path.is_file", return_value=True),
                              patch(MODULE + "os.access", return_value=True),
                              patch(MODULE + "_user_manager_socket", return_value=(None, reason))):
                            self.assertEqual(preflight()["probe_reason_code"], reason)
                run.assert_not_called()

    def test_reports_are_fresh_and_cannot_enable_resource_admission(self):
        report, _ = self.probe(result=1)
        report["installation_supported"] = True
        report["manager_reachable"] = True
        with patch("harness_runtime.resource_limits.linux_limits.enforceable",
                   return_value=dict.fromkeys(("memory_bytes", "processes", "cpu_time_ms"),
                                              "systemd_user_manager_unavailable")), \
                patch("harness_runtime.resource_limits.disk_capability",
                      return_value={"schema_version": 1, "mechanism": "sandbox_tmpfs_size_cap",
                                    "available": False, "reason_code": "disk_enforcement_unavailable"}):
            for name in ("cpu_time_ms", "memory_bytes", "disk_bytes", "processes"):
                with self.subTest(name=name), self.assertRaises(ResourceLimitUnavailable):
                    require_limits({name: 1})
        self.assertFalse(self.probe(result=1)[0]["installation_supported"])

    def test_socket_paths_require_private_owner_directories_and_owned_socket(self):
        valid = [(stat.S_IFDIR | 0o700, 501), (stat.S_IFDIR | 0o755, 501), (stat.S_IFSOCK | 0o600, 501)]
        with patch(MODULE + "Path.lstat", side_effect=[SimpleNamespace(st_mode=m, st_uid=u) for m, u in valid]):
            self.assertEqual(_user_manager_socket(501), (Path("/run/user/501"), None))
        for index, mode, uid in (
                (0, stat.S_IFLNK | 0o777, 501), (0, stat.S_IFDIR | 0o755, 501),
                (0, stat.S_IFDIR | 0o700, 502), (1, stat.S_IFLNK | 0o777, 501),
                (1, stat.S_IFDIR | 0o775, 501), (1, stat.S_IFDIR | 0o755, 0),
                (2, stat.S_IFREG | 0o600, 501), (2, stat.S_IFLNK | 0o777, 501),
                (2, stat.S_IFSOCK | 0o600, 502)):
            values = list(valid)
            values[index] = (mode, uid)
            with (self.subTest(index=index, mode=mode, uid=uid),
                  patch(MODULE + "Path.lstat", side_effect=[SimpleNamespace(st_mode=m, st_uid=u) for m, u in values])):
                self.assertEqual(_user_manager_socket(501), (None, "user_manager_socket_unsafe"))
        for error in (FileNotFoundError(), PermissionError()):
            with patch(MODULE + "Path.lstat", side_effect=error):
                self.assertEqual(_user_manager_socket(501), (None, "user_manager_socket_unavailable"))

    @unittest.skipUnless(hasattr(socket, "AF_UNIX") and hasattr(os, "getuid"), "Unix socket evidence")
    def test_real_socket_inspection_is_read_only_and_rejects_symlink_replacement(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / str(os.getuid())
            manager = directory / "systemd"
            directory.mkdir(mode=0o700)
            manager.mkdir(mode=0o700)
            target = manager / "private"
            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(str(target))
                before = target.lstat()
                with patch(MODULE + "Path", side_effect=lambda _: Path(temporary)):
                    self.assertEqual(_user_manager_socket(os.getuid()), (directory, None))
                self.assertEqual(target.lstat(), before)
                target.rename(manager / "real")
                target.symlink_to(manager / "real")
                with patch(MODULE + "Path", side_effect=lambda _: Path(temporary)):
                    self.assertEqual(_user_manager_socket(os.getuid()), (None, "user_manager_socket_unsafe"))


class NativeServiceCLITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / "state"
        schema = json.loads(Path(harness_runtime.__file__).with_name("diagnostic-cli.v1.schema.json").read_text())
        self.validator = jsonschema.Draft202012Validator(schema)

    def cli(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--state-dir", str(self.directory), *args])
        response = json.loads(output.getvalue())
        self.validator.validate(response)
        return code, response

    def tree(self):
        return {str(path.relative_to(self.directory)): (path.stat().st_mode, path.read_bytes() if path.is_file() else None)
                for path in self.directory.rglob("*")}

    def test_preflight_does_not_create_state_or_invoke_runtime_paths(self):
        with (patch("harness_runtime.cli.Runtime", side_effect=AssertionError("opened runtime")),
              patch("harness_runtime.cli.state_directory", side_effect=AssertionError("opened state")),
              patch("harness_runtime.cli.run_service", side_effect=AssertionError("started dispatcher")),
              patch("harness_runtime.cli.service_status", side_effect=AssertionError("reconciled state")),
              patch("sqlite3.connect", side_effect=AssertionError("opened database"))):
            code, response = self.cli("service", "preflight")
        self.assertEqual(code, 0)
        self.assertEqual(response["command"], "service")
        self.assertIsNone(response["operation_id"])
        self.assertFalse(self.directory.exists())
        self.assertEqual(response["result"]["service_preflight"], preflight())

    def test_current_legacy_and_future_state_remains_byte_identical(self):
        runtime = Runtime(self.directory)
        receipt = runtime.store.submit(fixture_config(1, 1, 32), idempotency_key="preserved")
        for version in (10, 8, 6, 999):
            with self.subTest(version=version):
                with sqlite3.connect(str(self.directory / "state.sqlite3")) as database:
                    database.execute("UPDATE runtime_format SET version = ?", (version,))
                before = self.tree()
                code, response = self.cli("service", "preflight")
                self.assertEqual(code, 0)
                self.assertIsNone(response["error"])
                self.assertEqual(self.tree(), before)
        self.assertTrue(receipt["snapshot"]["task_id"].startswith("task-"))

    def test_invalid_database_and_state_path_are_not_inspected(self):
        self.directory.mkdir(mode=0o700)
        database = self.directory / "state.sqlite3"
        database.write_bytes(b"not a database")
        before = self.tree()
        self.assertEqual(self.cli("service", "preflight")[0], 0)
        self.assertEqual(self.tree(), before)
        self.directory = database
        self.assertEqual(self.cli("service", "preflight")[0], 0)
        self.assertEqual(database.read_bytes(), b"not a database")

    def test_doctor_and_standalone_share_report_and_preserve_historical_responses(self):
        report, _ = NativeServiceProbeTests().probe()
        with patch("harness_runtime.cli.service_preflight", return_value=report):
            _, standalone = self.cli("service", "preflight")
            code, doctor = self.cli("doctor")
        self.assertEqual(code, 0)
        self.assertEqual(standalone["result"]["service_preflight"], doctor["result"]["service_preflight"])
        self.assertTrue(doctor["result"]["capabilities"]["installed_user_service"])
        self.assertFalse((self.directory / "state.sqlite3").exists())
        del doctor["result"]["service_preflight"]
        del doctor["result"]["capabilities"]["installed_user_service"]
        self.validator.validate(doctor)

    def test_schema_rejects_capability_promotion_inconsistent_observations_and_extra_data(self):
        report, _ = NativeServiceProbeTests().probe()
        with patch("harness_runtime.cli.service_preflight", return_value=report):
            _, response = self.cli("service", "preflight")
        for key, value in (
                ("schema_version", 3), ("schema_version", 1), ("profile", "system"), ("manager", "other"),
                ("manager", None), ("manager_reachable", False), ("probe_reason_code", "service_manager_query_failed"),
                ("installation_supported", False), ("logout_survival_supported", True),
                ("resource_limits_supported", False), ("reason_code", "service_runtime_in_protected_folder"),
                ("reason_code", "other"), ("output", "secret-marker")):
            changed = copy.deepcopy(response)
            changed["result"]["service_preflight"][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(jsonschema.ValidationError):
                self.validator.validate(changed)
        for key in report:
            changed = copy.deepcopy(response)
            del changed["result"]["service_preflight"][key]
            with self.subTest(missing=key), self.assertRaises(jsonschema.ValidationError):
                self.validator.validate(changed)
        legacy = copy.deepcopy(response)
        legacy["result"]["service_preflight"].update(schema_version=1, installation_supported=False,
                                                     reason_code="native_service_backend_unavailable",
                                                     resource_limits_supported=False)
        self.validator.validate(legacy)

    def test_real_cli_uses_installed_schema_and_does_not_create_missing_state(self):
        result = subprocess.run([sys.executable, "-m", "harness_runtime", "--state-dir", str(self.directory),
                                 "service", "preflight"], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        response = json.loads(result.stdout)
        self.validator.validate(response)
        self.assertFalse(self.directory.exists())
        self.assertEqual(response["result"]["service_preflight"]["schema_version"], 2)


if __name__ == "__main__":
    unittest.main()
