import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness_state import StorageError
from harness_runtime import linux_limits
from harness_runtime.linux_limits import (ENV, GATE, LINUX_CONTROLS, PID_MAX_LIMIT, SHELL, LimitGate,
                                          LimitUnavailable, enforceable, expected_values, scope_command,
                                          scope_directory, scope_result, verify, watcher_command)
from harness_runtime.systemd_units import SYSTEMCTL, SYSTEMD_RUN, SupervisorUnitsUnavailable, unit_prefix

RUN_ID = "run-" + "a" * 32


def completed(argv, code=0, stdout=b""):
    return subprocess.CompletedProcess(argv, code, stdout, b"")


def all_controls(reason):
    return dict.fromkeys(LINUX_CONTROLS, reason)


class EnforceableTests(unittest.TestCase):
    def check(self, controllers=None, *, kill=True, manager=True, answer=b"/user.slice/user@1000.service\n", code=0):
        with tempfile.TemporaryDirectory() as root:
            group = Path(root, "user.slice", "user@1000.service")
            group.mkdir(parents=True)
            if controllers is not None:
                (group / "cgroup.controllers").write_text(controllers)
            if kill:
                (group / "cgroup.kill").write_text("")
            calls = []

            def run(argv, **options):
                calls.append(argv)
                return completed(argv, code, answer)

            patches = [mock.patch.object(linux_limits, "CGROUP_ROOT", Path(root))]
            patches.append(mock.patch.object(linux_limits, "manager_environment", return_value={"X": "1"}) if manager
                           else mock.patch.object(linux_limits, "manager_environment",
                                                  side_effect=SupervisorUnitsUnavailable("absent")))
            with patches[0], patches[1]:
                return enforceable(run=run), calls

    def test_needs_the_manager_both_controllers_and_cgroup_kill(self):
        self.assertEqual(self.check("cpu memory pids")[0], all_controls(None))
        self.assertEqual(self.check("memory pids", kill=False)[0],
                         {"memory_bytes": None, "processes": None, "cpu_time_ms": "cgroup_kill_unavailable"})
        self.assertEqual(self.check("cpu memory pids", manager=False)[0],
                         all_controls("systemd_user_manager_unavailable"))
        for controllers in ("cpu memory", "", None):
            with self.subTest(controllers=controllers):
                self.assertEqual(self.check(controllers)[0], all_controls("cgroup_controllers_unavailable"))
        self.assertEqual(self.check("memory pids", code=1)[0], all_controls("systemd_user_manager_unavailable"))
        self.assertEqual(self.check("memory pids", answer=b"")[0], all_controls("systemd_user_manager_unavailable"))
        self.assertEqual(self.check("memory pids", answer=b"/user.slice/../../etc\n")[0],
                         all_controls("cgroup_controllers_unavailable"))
        _, calls = self.check("memory pids")
        self.assertEqual(calls, [[SYSTEMCTL, "--user", "--no-pager", "show", "--property=ControlGroup", "--value"]])

    def test_unanswered_manager_is_unavailable(self):
        def slow(argv, **options):
            raise subprocess.TimeoutExpired(argv, options["timeout"])
        with mock.patch.object(linux_limits, "manager_environment", return_value={}):
            self.assertEqual(enforceable(run=slow), all_controls("systemd_user_manager_unavailable"))

    def test_this_host_reports_a_consistent_answer(self):
        reasons = enforceable()
        self.assertEqual(set(reasons), set(LINUX_CONTROLS))
        if sys.platform != "linux":
            self.assertEqual(reasons, all_controls("systemd_user_manager_unavailable"))


class CommandTests(unittest.TestCase):
    def test_expected_values_round_memory_to_pages_and_cap_tasks(self):
        page = os.sysconf("SC_PAGE_SIZE")
        self.assertEqual(expected_values({"memory_bytes": 10 * page + 7}),
                         {"memory.max": str(10 * page), "memory.swap.max": "0"})
        self.assertEqual(expected_values({"memory_bytes": 1})["memory.max"], "0")
        self.assertEqual(expected_values({"processes": 5}), {"pids.max": "5"})
        self.assertEqual(expected_values({"processes": PID_MAX_LIMIT + 9})["pids.max"], str(PID_MAX_LIMIT))
        self.assertEqual(expected_values({"cpu_time_ms": 5}), {"cpu.stat": None, "cgroup.kill": None})
        self.assertEqual(expected_values({}), {})

    def test_watcher_command_is_fixed_and_named_after_its_scope(self):
        scope = unit_prefix("/state") + RUN_ID + "-abcdef012345.scope"
        name, command = watcher_command(scope, Path("/sys/fs/cgroup/app.slice") / scope, 1500000,
                                        Path("/state/limits/r"), Path("/state/limits/v"), {"PATH": "/bin"})
        self.assertEqual(name, scope[:-len(".scope")] + "-cpu.service")
        separator = command.index("--")
        self.assertEqual(command[:separator], [
            SYSTEMD_RUN, "--user", "--no-ask-password", "--quiet", "--collect", "--unit=" + name,
            "--description=maxcode CPU watcher for " + scope, "--property=Type=exec",
            "--property=Restart=on-failure", "--property=RestartSec=100ms",
            "--property=StandardOutput=null", "--property=StandardError=null", "--setenv=PATH=/bin"])
        self.assertEqual(command[separator + 1:], [
            sys.executable, "-m", "harness_runtime.cpu_watch", "--cgroup", "/sys/fs/cgroup/app.slice/" + scope,
            "--limit-usec", "1500000", "--ready", "/state/limits/r", "--verdict", "/state/limits/v"])

    def test_scope_command_is_fixed_and_carries_only_requested_limits(self):
        environment = {"PATH": "/bin", "LANG": "C.UTF-8"}
        argv = ("/usr/bin/python3", "-I", "fixture.py", "--steps", "1")
        name, command = scope_command("/state", RUN_ID, {"memory_bytes": 1 << 26, "processes": 8}, argv,
                                      environment, 7)
        self.assertRegex(name, r"^%s%s-[0-9a-f]{12}\.scope$" % (unit_prefix("/state"), RUN_ID))
        separator = command.index("--")
        self.assertEqual(command[:separator], [
            SYSTEMD_RUN, "--user", "--scope", "--quiet", "--unit=" + name, "--description=maxcode fixture " + RUN_ID,
            "--property=OOMPolicy=stop", "--property=MemoryMax=67108864", "--property=MemorySwapMax=0",
            "--property=TasksMax=8"])
        self.assertEqual(command[separator + 1:], [SHELL, "-c", GATE, "maxcode-limit-gate", "7", ENV, "-i",
                                                   "LANG=C.UTF-8", "PATH=/bin"] + list(argv))
        _, memory_only = scope_command("/state", RUN_ID, {"memory_bytes": 4096}, argv, environment, 7)
        self.assertNotIn("--property=TasksMax=8", memory_only)
        _, tasks_only = scope_command("/state", RUN_ID, {"processes": PID_MAX_LIMIT * 2}, argv, environment, 7)
        self.assertIn("--property=TasksMax=%d" % PID_MAX_LIMIT, tasks_only)
        self.assertFalse(any(item.startswith("--property=Memory") for item in tasks_only))
        other, _ = scope_command("/state", RUN_ID, {"processes": 1}, argv, environment, 7)
        self.assertNotEqual(other, name)


@unittest.skipUnless(os.path.exists(SHELL), "POSIX shell")
class GateScriptTests(unittest.TestCase):
    def gate(self, token, *, close_only=False):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "ran"
            read_fd, write_fd = os.pipe()
            try:
                child = subprocess.Popen([SHELL, "-c", GATE, "maxcode-limit-gate", str(read_fd), SHELL, "-c",
                                          'touch "$0"; ls /proc/self/fd 2>/dev/null | wc -l', str(marker)],
                                         pass_fds=(read_fd,), stdout=subprocess.PIPE)
            finally:
                os.close(read_fd)
            if not close_only:
                os.write(write_fd, token)
            os.close(write_fd)
            child.communicate(timeout=30)
            return child.returncode, marker.exists()

    def test_runs_the_command_only_after_go(self):
        self.assertEqual(self.gate(b"go\n"), (0, True))
        self.assertEqual(self.gate(b"stop\n"), (125, False))
        self.assertEqual(self.gate(b"", close_only=True), (125, False))


class ScopeObservationTests(unittest.TestCase):
    def test_scope_directory_requires_the_named_scope(self):
        name = "maxcode-x-run.scope"
        with mock.patch.object(Path, "read_text", return_value="0::/user.slice/app.slice/%s\n" % name):
            self.assertEqual(scope_directory(42, name), linux_limits.CGROUP_ROOT / "user.slice/app.slice" / name)
        for text in ("0::/user.slice/app.slice/other.scope\n", "0::/\n", "1:name=systemd:/x/%s\n" % name):
            with self.subTest(text=text), mock.patch.object(Path, "read_text", return_value=text):
                self.assertIsNone(scope_directory(42, name))
        with mock.patch.object(Path, "read_text", return_value="0::/a/../%s\n" % name), self.assertRaises(StorageError):
            scope_directory(42, name)
        with mock.patch.object(Path, "read_text", side_effect=FileNotFoundError):
            self.assertIsNone(scope_directory(42, name))

    def test_verify_compares_exact_kernel_values(self):
        with tempfile.TemporaryDirectory() as directory:
            group = Path(directory)
            (group / "memory.max").write_text("67108864\n")
            (group / "pids.max").write_text("8\n")
            expected = {"memory.max": "67108864", "memory.swap.max": "0", "pids.max": "8"}
            self.assertTrue(verify(group, expected))
            (group / "memory.swap.max").write_text("max\n")
            self.assertFalse(verify(group, expected))
            (group / "memory.swap.max").write_text("0\n")
            self.assertTrue(verify(group, expected))
            (group / "pids.max").write_text("max\n")
            self.assertFalse(verify(group, expected))
            (group / "pids.max").unlink()
            self.assertFalse(verify(group, expected))
            self.assertTrue(verify(group, {}))
            cpu = {"cpu.stat": None, "cgroup.kill": None}
            self.assertFalse(verify(group, cpu))
            (group / "cpu.stat").write_text("usage_usec 1\n")
            self.assertFalse(verify(group, cpu))
            (group / "cgroup.kill").write_text("")
            self.assertTrue(verify(group, cpu))
            (group / "cgroup.kill").chmod(0o400)
            self.assertFalse(verify(group, cpu))

    def test_scope_result_reads_the_result_and_resets_failed_scopes(self):
        calls = []

        def run(argv, **options):
            calls.append(argv[3])
            return completed(argv, 0, b"ActiveState=failed\nResult=oom-kill\n" if argv[3] == "show" else b"")
        self.assertEqual(scope_result("s.scope", {}, run=run), "oom-kill")
        self.assertEqual(calls, ["show", "reset-failed"])
        calls.clear()
        self.assertIsNone(scope_result("s.scope", {}, run=lambda argv, **options: completed(argv, 0, b"")))

        def slow(argv, **options):
            raise subprocess.TimeoutExpired(argv, 2)
        self.assertIsNone(scope_result("s.scope", {}, run=slow))


class LimitGateTests(unittest.TestCase):
    def gate(self, limits=None):
        with mock.patch.object(linux_limits, "manager_environment", return_value={"M": "1"}):
            gate = LimitGate("/state", RUN_ID, limits or {"memory_bytes": 1 << 26, "processes": 8},
                             ("fixture",), {"PATH": "/bin"}, )
        self.addCleanup(gate.close)
        return gate

    def test_unreachable_manager_raises_before_a_pipe_exists(self):
        with mock.patch.object(linux_limits, "manager_environment", side_effect=SupervisorUnitsUnavailable("x")):
            with self.assertRaises(SupervisorUnitsUnavailable):
                LimitGate("/state", RUN_ID, {"processes": 1}, ("fixture",), {})

    def test_releases_only_after_verified_scope(self):
        gate = self.gate()
        self.assertEqual(gate.environment, {"M": "1"})
        reader = os.dup(gate.read_fd)
        self.addCleanup(os.close, reader)
        gate.started()
        self.assertIsNone(gate.read_fd)
        with mock.patch.object(linux_limits, "scope_directory", return_value=None):
            gate.poll(10)
        self.assertFalse(gate.released)
        self.assertIsNone(gate.failure)
        with mock.patch.object(linux_limits, "scope_directory", return_value=Path("/g")), \
                mock.patch.object(linux_limits, "verify", return_value=True) as checked:
            gate.poll(10)
        checked.assert_called_once_with(Path("/g"), gate.expected)
        self.assertTrue(gate.released)
        self.assertEqual(os.read(reader, 16), b"go\n")
        self.assertIsNone(gate.write_fd)
        with mock.patch.object(linux_limits, "scope_result", return_value="oom-kill") as result:
            self.assertEqual(gate.exit_reason(), "memory_limit_exceeded")
            self.assertEqual(gate.exit_reason(), "memory_limit_exceeded")
        result.assert_called_once_with(gate.name, {"M": "1"}, run=subprocess.run)
        clean = self.gate()
        clean_reader = os.dup(clean.read_fd)
        self.addCleanup(os.close, clean_reader)
        clean.started()
        with mock.patch.object(linux_limits, "scope_directory", return_value=Path("/g")), \
                mock.patch.object(linux_limits, "verify", return_value=True):
            clean.poll(10)
        with mock.patch.object(linux_limits, "scope_result", return_value="success"):
            self.assertIsNone(clean.exit_reason())

    def test_mismatch_or_timeout_never_releases(self):
        gate = self.gate()
        gate.started()
        with mock.patch.object(linux_limits, "scope_directory", return_value=Path("/g")), \
                mock.patch.object(linux_limits, "verify", return_value=False):
            gate.poll(10)
        self.assertEqual((gate.released, gate.failure), (False, "resource_limit_unavailable"))
        self.assertEqual(gate.exit_reason(), "resource_limit_unavailable")
        late = self.gate()
        late.started()
        late.deadline = time.monotonic() - 1
        with mock.patch.object(linux_limits, "scope_directory", return_value=None):
            late.poll(10)
        self.assertEqual((late.released, late.failure), (False, "resource_limit_unavailable"))

    def test_process_limit_alone_never_reports_memory(self):
        gate = self.gate({"processes": 8})
        reader = os.dup(gate.read_fd)
        self.addCleanup(os.close, reader)
        gate.started()
        with mock.patch.object(linux_limits, "scope_directory", return_value=Path("/g")), \
                mock.patch.object(linux_limits, "verify", return_value=True):
            gate.poll(10)
        self.assertTrue(gate.released)
        with mock.patch.object(linux_limits, "scope_result", return_value="oom-kill"):
            self.assertIsNone(gate.exit_reason())

    def test_a_gate_that_already_exited_is_never_released(self):
        gate = self.gate()
        gate.started()
        with mock.patch.object(linux_limits, "scope_directory", return_value=Path("/g")), \
                mock.patch.object(linux_limits, "verify", return_value=True):
            gate.poll(10)
        self.assertFalse(gate.released)
        self.assertEqual(gate.exit_reason(), "resource_limit_unavailable")


class CpuLimitGateTests(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.state = state.name
        group = tempfile.TemporaryDirectory()
        self.addCleanup(group.cleanup)
        self.group = Path(group.name)
        (self.group / "cpu.stat").write_text("usage_usec 10\n")
        (self.group / "cgroup.kill").write_text("")
        self.calls = []

    def gate(self, code=0, limits=None):
        def run(argv, **options):
            self.calls.append(argv)
            if code is None:
                raise subprocess.TimeoutExpired(argv, options["timeout"])
            return completed(argv, code)
        with mock.patch.object(linux_limits, "manager_environment", return_value={"M": "1"}):
            gate = LimitGate(self.state, RUN_ID, limits or {"cpu_time_ms": 250}, ("fixture",), {"PATH": "/bin"},
                             run=run)
        self.addCleanup(gate.close)
        return gate

    def poll(self, gate, times=1):
        with mock.patch.object(linux_limits, "scope_directory", return_value=self.group):
            for _ in range(times):
                gate.poll(10)

    def test_releases_after_a_ready_watcher_and_backs_it_up(self):
        gate = self.gate()
        self.assertEqual(Path(self.state, "limits").stat().st_mode & 0o777, 0o700)
        reader = os.dup(gate.read_fd)
        self.addCleanup(os.close, reader)
        gate.started()
        self.poll(gate, 2)
        self.assertEqual(len(self.calls), 1)
        self.assertIn("--unit=" + gate.watcher, self.calls[0])
        self.assertIn(str(self.group), self.calls[0])
        self.assertFalse(gate.released)
        gate.ready.write_text("")
        self.poll(gate)
        self.assertTrue(gate.released)
        self.assertEqual(os.read(reader, 16), b"go\n")
        gate.poll(10)
        self.assertEqual((self.group / "cgroup.kill").read_text(), "")
        (self.group / "cpu.stat").write_text("usage_usec 250000\n")
        gate.poll(10)
        self.assertEqual((self.group / "cgroup.kill").read_text(), "1")
        self.assertTrue(gate.verdict.exists())
        self.assertEqual(gate.exit_reason(), "cpu_time_limit_exceeded")
        self.assertEqual(gate.exit_reason(), "cpu_time_limit_exceeded")
        self.assertFalse(gate.verdict.exists())
        self.assertFalse(gate.ready.exists())
        self.assertEqual(len(self.calls), 1)

    def test_backup_stops_once_the_group_is_gone(self):
        gate = self.gate(limits={"cpu_time_ms": 250, "memory_bytes": 1 << 26})
        reader = os.dup(gate.read_fd)
        self.addCleanup(os.close, reader)
        gate.started()
        with mock.patch.object(linux_limits, "verify", return_value=True):
            self.poll(gate)
            gate.ready.write_text("")
            self.poll(gate)
        self.assertTrue(gate.released)
        for name in ("cpu.stat", "cgroup.kill"):
            (self.group / name).unlink()
        gate.poll(10)
        self.assertIsNone(gate.cgroup)
        with mock.patch.object(linux_limits, "scope_result", return_value="oom-kill"):
            self.assertEqual(gate.exit_reason(), "memory_limit_exceeded")

    def test_failed_or_unready_watchers_never_release(self):
        for code in (1, None):
            with self.subTest(code=code):
                gate = self.gate(code)
                gate.started()
                self.poll(gate)
                self.assertEqual((gate.released, gate.failure), (False, "resource_limit_unavailable"))
                self.assertIsNone(gate.watcher)
        late = self.gate()
        late.started()
        late.deadline = time.monotonic() - 1
        self.poll(late)
        self.assertEqual((late.released, late.failure), (False, "resource_limit_unavailable"))
        self.assertEqual(late.exit_reason(), "resource_limit_unavailable")

    def test_missing_cpu_files_never_release(self):
        (self.group / "cgroup.kill").unlink()
        gate = self.gate()
        gate.started()
        self.poll(gate)
        self.assertEqual((gate.failure, self.calls), ("resource_limit_unavailable", []))

    def test_unknown_controls_and_unsafe_directories_are_refused(self):
        with mock.patch.object(linux_limits, "manager_environment", return_value={}):
            with self.assertRaises(LimitUnavailable):
                LimitGate(self.state, RUN_ID, {"disk_bytes": 5}, ("fixture",), {})
            Path(self.state, "limits").mkdir(mode=0o755)
            Path(self.state, "limits").chmod(0o755)
            with self.assertRaises(StorageError):
                LimitGate(self.state, RUN_ID, {"cpu_time_ms": 5}, ("fixture",), {})


if __name__ == "__main__":
    unittest.main()
