import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import harness_runtime
import jsonschema
from harness_state import IdempotencyConflict
from harness_runtime import sandbox
from harness_runtime.broker import CounterBroker
from harness_runtime.cli import main
from harness_runtime.control import Runtime, owner_lock
from harness_runtime.processes import ProcessOwner, ProcessStopped
from harness_runtime.resource_limits import ResourceLimitUnavailable
from harness_runtime.sandbox import (BWRAP, DISK_GATE, SANDBOX_EXEC, SECRET_DIRECTORIES, SECRET_FILES,
                                     SEATBELT_SERVICES, SWIFTPM_DIAGNOSTICS, UNSHARE, SandboxPolicy,
                                     SandboxUnavailable, bubblewrap_arguments, capability, config_directory,
                                     disk_capability, policy_for, seatbelt_profile, wrap)
from harness_runtime.store import fixture_config
from harness_runtime.supervisor import supervise
from harness_runtime.terminal_broker import TerminalBroker
from harness_runtime.terminal_state import terminal_config

AVAILABLE = {"schema_version": 1, "backend": "seatbelt", "available": True, "reason_code": None}


def validator():
    schema = json.loads(Path(harness_runtime.__file__).with_name("diagnostic-cli.v1.schema.json").read_text())
    return jsonschema.Draft202012Validator(schema)


class PolicyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(os.path.realpath(temporary.name))
        for name in ("work", "tmp", "state"):
            (self.root / name).mkdir()

    def test_policy_hides_state_configuration_and_secrets(self):
        policy = policy_for([self.root / "work"], self.root / "tmp", self.root / "state", hidden=[self.root / "x"])
        self.assertEqual(policy.writable, (self.root / "work", self.root / "tmp"))
        self.assertEqual(policy.protected, (self.root / "work" / ".git",))
        self.assertEqual(policy.run_tmp, self.root / "tmp")
        self.assertFalse(policy.network)
        home = Path(os.path.realpath(Path.home()))
        expected = {self.root / "state", Path(os.path.realpath(config_directory())), self.root / "x"} | {
            Path(os.path.realpath(home / name)) for name in SECRET_DIRECTORIES + SECRET_FILES}
        self.assertEqual(set(policy.hidden), expected)
        self.assertEqual(len(policy.hidden), len(set(policy.hidden)))

    def test_configuration_directory_follows_the_credential_design(self):
        with mock.patch.object(sandbox.sys, "platform", "darwin"):
            self.assertEqual(config_directory(), Path.home() / "Library/Application Support/maxcode")
        with mock.patch.object(sandbox.sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/cfg"}):
            self.assertEqual(config_directory(), Path("/cfg/maxcode"))
        with mock.patch.object(sandbox.sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": ""}):
            self.assertEqual(config_directory(), Path.home() / ".config/maxcode")


class SeatbeltProfileTests(unittest.TestCase):
    def policy(self, **changes):
        values = dict(writable=(Path("/w"), Path("/r")), protected=(Path("/w/.git"),),
                      hidden=(Path("/s"), Path('/q"x\\y')), run_tmp=Path("/r"))
        values.update(changes)
        return SandboxPolicy(**values)

    def test_profile_denies_by_default_and_orders_rules(self):
        lines = seatbelt_profile(self.policy(), darwin_temp=Path("/T"), home=Path("/h")).splitlines()
        self.assertEqual(lines[:2], ["(version 1)", "(deny default)"])
        self.assertLess(lines.index("(allow file-read*)"), lines.index('(deny file-read* (subpath "/s") (subpath "/q\\"x\\\\y"))'))
        self.assertIn('(allow file-write* (subpath "/w") (subpath "/r") (subpath "/T") (subpath "/h/%s"))'
                      % SWIFTPM_DIAGNOSTICS, lines)
        protect = lines.index('(deny file-write* (literal "/w/.git") (subpath "/w/.git"))')
        hidden_writes = lines.index('(deny file-write* (subpath "/s") (subpath "/q\\"x\\\\y"))')
        self.assertLess(lines.index('(allow file-write* (subpath "/w") (subpath "/r") (subpath "/T") (subpath "/h/%s"))'
                                    % SWIFTPM_DIAGNOSTICS), min(protect, hidden_writes))
        services = next(line for line in lines if line.startswith("(allow mach-lookup"))
        for name in SEATBELT_SERVICES:
            self.assertIn('(global-name "%s")' % name, services)
        self.assertIn('(global-name-prefix "com.apple.testmanagerd")', services)
        for forbidden in ("network", "appleevent", "coreservices.launchservicesd", "SecurityServer", "(allow default)"):
            self.assertNotIn(forbidden, "\n".join(lines))
        self.assertIn("(allow network*)", seatbelt_profile(self.policy(network=True), darwin_temp=Path("/T"),
                                                           home=Path("/h")))

    def test_control_characters_are_refused(self):
        with self.assertRaises(SandboxUnavailable):
            seatbelt_profile(self.policy(hidden=(Path("/a\n(allow default)"),)), darwin_temp=Path("/T"),
                             home=Path("/h"))

    def test_nested_worktree_under_hidden_state_reopens_only_worktree(self):
        ws = Path("/s/workspaces/ws-1")
        policy = self.policy(writable=(ws, Path("/r")), protected=(ws / ".git",), hidden=(Path("/s"),))
        lines = seatbelt_profile(policy, darwin_temp=Path("/T"), home=Path("/h")).splitlines()
        deny_state_write = lines.index('(deny file-write* (subpath "/s"))')
        allow_ws_read = lines.index('(allow file-read* (subpath "/s/workspaces/ws-1"))')
        allow_ws_write = lines.index('(allow file-write* (subpath "/s/workspaces/ws-1"))')
        deny_git = max(
            idx for idx, line in enumerate(lines)
            if line == '(deny file-write* (literal "/s/workspaces/ws-1/.git") (subpath "/s/workspaces/ws-1/.git"))'
        )
        self.assertIn('(allow file-read-metadata (literal "/s/workspaces") (literal "/s"))', lines)
        self.assertLess(deny_state_write, allow_ws_read)
        self.assertLess(deny_state_write, allow_ws_write)
        self.assertLess(allow_ws_write, deny_git)


class BubblewrapArgumentTests(unittest.TestCase):
    def test_mounts_hide_secrets_and_runtime_sockets(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            work, tmp, hidden_dir, hidden_file = root / "w", root / "t", root / "secrets", root / "token"
            for path in (work, tmp, hidden_dir):
                path.mkdir()
            hidden_file.write_text("x")
            (work / ".git").write_text("gitdir: x\n")
            runtime = root / "run-user"
            runtime.mkdir()
            policy = SandboxPolicy((work, tmp), (work / ".git", tmp / ".git"), (hidden_dir, hidden_file, root / "absent"),
                                   tmp)
            with mock.patch.object(sandbox, "Path", side_effect=lambda value: runtime if value.startswith("/run/user/")
                                   else Path(value)):
                arguments = bubblewrap_arguments(policy, uid=1000)
        self.assertEqual(arguments[:10], ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
                                          "--bind"])
        joined = " ".join(arguments)
        self.assertIn("--bind %s %s --bind %s %s" % (work, work, tmp, tmp), joined)
        self.assertIn("--ro-bind %s %s" % (work / ".git", work / ".git"), joined)
        self.assertNotIn(str(tmp / ".git"), joined)
        self.assertIn("--tmpfs %s --remount-ro %s" % (hidden_dir, hidden_dir), joined)
        self.assertIn("--ro-bind /dev/null %s" % hidden_file, joined)
        self.assertIn("--tmpfs %s --remount-ro %s" % (runtime, runtime), joined)
        self.assertNotIn("absent", joined)
        self.assertEqual(arguments[-6:], ["--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
                                          "--unshare-net", "--new-session"])
        networked = bubblewrap_arguments(SandboxPolicy((), (), (), Path("/t"), network=True), uid=1000)
        self.assertNotIn("--unshare-net", networked)

    def test_disk_policy_binds_a_capped_scratch_and_drops_mount_power(self):
        with tempfile.TemporaryDirectory() as temporary:
            run_tmp = Path(os.path.realpath(temporary))
            policy = policy_for([], run_tmp, Path("/missing-state"), disk_bytes=4 << 20)
            arguments = bubblewrap_arguments(policy, uid=1000)
        joined = " ".join(arguments)
        self.assertNotIn("--tmpfs /tmp", joined)
        self.assertIn("--bind %s /tmp" % run_tmp, joined)
        self.assertNotIn("--bind %s %s" % (run_tmp, run_tmp), joined)
        self.assertEqual(arguments[-4:], ["--cap-drop", "CAP_SYS_ADMIN", "--chdir", "/tmp"])

    def test_nested_worktree_mounts_inside_hidden_state_tmpfs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "state"
            ws = state / "workspaces" / "ws-1"
            tmp = root / "tmp"
            ws.mkdir(parents=True)
            tmp.mkdir()
            (ws / ".git").write_text("gitdir: x\n")
            policy = SandboxPolicy((ws, tmp), (ws / ".git",), (state,), tmp)
            arguments = bubblewrap_arguments(policy, uid=1000)
        joined = " ".join(arguments)
        expected = "--tmpfs %s --bind %s %s --ro-bind %s %s --remount-ro %s" % (
            state, ws, ws, ws / ".git", ws / ".git", state)
        self.assertIn(expected, joined)


class DiskLimitTests(unittest.TestCase):
    def report(self, platform="linux", *, executable=True, code=0, error=None):
        def run(argv, **options):
            self.calls.append(argv)
            if error:
                raise error
            return subprocess.CompletedProcess(argv, code)
        self.calls = []
        with mock.patch.object(sandbox.sys, "platform", platform), \
                mock.patch.object(sandbox.os, "access", return_value=executable):
            return disk_capability(run=run)

    def test_the_probe_must_show_the_cap_holds(self):
        self.assertEqual(self.report(), {"schema_version": 1, "mechanism": "sandbox_tmpfs_size_cap",
                                         "available": True, "reason_code": None})
        probe = self.calls[0]
        self.assertEqual(probe[0], UNSHARE)
        self.assertEqual(probe[1:6], ["--user", "--map-root-user", "--mount", "--propagation", "private"])
        gate = probe.index(DISK_GATE)
        self.assertEqual(probe[gate + 1], "maxcode-disk-probe")
        self.assertIn(BWRAP, probe)
        self.assertIn("--cap-drop", probe)
        self.assertIn("dd if=/dev/zero", probe[-1])
        for platform, kwargs, reason in (
                ("darwin", {}, "disk_platform_unsupported"),
                ("linux", {"executable": False}, "disk_tool_unavailable"),
                ("linux", {"code": 1}, "user_namespaces_unavailable"),
                ("linux", {"error": subprocess.TimeoutExpired(["x"], 1)}, "sandbox_probe_failed")):
            with self.subTest(platform=platform, kwargs=kwargs):
                report = self.report(platform, **kwargs)
                self.assertEqual((report["available"], report["reason_code"]), (False, reason))
                if platform != "linux":
                    self.assertEqual(self.calls, [])

    def test_disk_wrap_requires_bubblewrap_and_a_workless_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            run_tmp = Path(os.path.realpath(temporary))
            policy = policy_for([], run_tmp, Path("/missing-state"), disk_bytes=4 << 20)
            for report in (AVAILABLE, dict(AVAILABLE, available=False, reason_code="x")):
                with self.subTest(report=report), self.assertRaises(SandboxUnavailable):
                    wrap(["/bin/true"], policy, {}, report=report)
            work = run_tmp / "workspace"
            work.mkdir()
            with self.assertRaises(SandboxUnavailable):
                wrap(["/bin/true"], policy_for([work], run_tmp, Path("/missing-state"), disk_bytes=1), {},
                     report=dict(AVAILABLE, backend="bubblewrap"))
            argv, environment = wrap(["/bin/payload"], policy, {},
                                     report=dict(AVAILABLE, backend="bubblewrap"))
        self.assertEqual(argv[0], UNSHARE)
        self.assertEqual(argv[1:7], ["--user", "--map-root-user", "--mount", "--propagation", "private", "--"])
        gate = argv.index(DISK_GATE)
        self.assertEqual(argv[gate + 1:gate + 4], ["maxcode-disk-gate", str(4 << 20), str(run_tmp)])
        inner = argv[argv.index(BWRAP):]
        self.assertIn("--bind %s /tmp" % run_tmp, " ".join(inner))
        self.assertEqual(inner[-2:], ["--", "/bin/payload"])
        self.assertEqual(environment["TMPDIR"], "/tmp/")

    @unittest.skipUnless(sys.platform == "linux", "bounded tmpfs needs Linux user namespaces")
    def test_the_cap_bounds_writes_remounts_and_descendants(self):
        if not disk_capability()["available"]:
            self.skipTest("no working bounded tmpfs on this host")
        with tempfile.TemporaryDirectory() as temporary:
            run_tmp = Path(temporary) / "run"
            run_tmp.mkdir()
            policy = policy_for([], run_tmp, Path(temporary) / "state", disk_bytes=4 << 20)

            def execute(script):
                argv, environment = wrap(["/bin/sh", "-c", script], policy, {})
                return subprocess.run(argv, env=environment, capture_output=True, text=True, timeout=30)

            under = execute("dd if=/dev/zero bs=1M count=2 of=/tmp/a conv=fsync")
            self.assertEqual(under.returncode, 0, under.stderr)
            for name, script in (
                    ("over cap", "dd if=/dev/zero bs=6M count=1 of=/tmp/b conv=fsync"),
                    ("descendant", "/bin/sh -c 'dd if=/dev/zero bs=6M count=1 of=/tmp/c conv=fsync'"),
                    ("remount", "mount -o remount,rw /tmp"),
                    ("host write", "echo x > '%s/x'" % run_tmp)):
                with self.subTest(name=name):
                    self.assertNotEqual(execute(script).returncode, 0)
            # A nested-namespace tmpfs escape can only hold RAM, never host
            # storage: whatever it writes must stay invisible in the capped
            # filesystem and in run_tmp on the host.
            escape = execute("unshare -Urm /bin/sh -c 'mount -t tmpfs tmpfs /tmp && "
                             "dd if=/dev/zero bs=6M count=1 of=/tmp/e' || true; test ! -e /tmp/e")
            self.assertEqual(escape.returncode, 0, escape.stderr)
        self.assertFalse((run_tmp / "x").exists())
        self.assertFalse((run_tmp / "e").exists())


class CapabilityTests(unittest.TestCase):
    def report(self, platform, *, executable=True, code=0, error=None):
        def run(argv, **options):
            self.calls.append(argv)
            if error:
                raise error
            return subprocess.CompletedProcess(argv, code)
        self.calls = []
        with mock.patch.object(sandbox.sys, "platform", platform), \
                mock.patch.object(sandbox.os, "access", return_value=executable):
            return capability(run=run)

    def test_backends_must_prove_they_work(self):
        self.assertEqual(self.report("darwin"), AVAILABLE)
        self.assertEqual(self.calls[0][:3], [SANDBOX_EXEC, "-p", "(version 1)(allow default)"])
        self.assertEqual(self.report("linux"), dict(AVAILABLE, backend="bubblewrap"))
        self.assertEqual(self.calls[0][0], BWRAP)
        self.assertIn("--unshare-user", self.calls[0])
        for platform, kwargs, reason in (
                ("win32", {}, "sandbox_platform_unsupported"),
                ("darwin", {"executable": False}, "sandbox_tool_unavailable"),
                ("linux", {"code": 1}, "user_namespaces_unavailable"),
                ("darwin", {"code": 71}, "sandbox_probe_failed"),
                ("linux", {"error": subprocess.TimeoutExpired(["x"], 1)}, "sandbox_probe_failed")):
            with self.subTest(platform=platform, kwargs=kwargs):
                report = self.report(platform, **kwargs)
                self.assertEqual((report["available"], report["reason_code"]), (False, reason))
                validator().validate({"schema_version": 1, "command": "sandbox", "operation_id": None,
                                      "result": None, "error": {"code": "sandbox_unavailable", "message": "x"}})

    def test_wrap_refuses_without_a_sandbox_and_needs_existing_roots(self):
        unavailable = dict(AVAILABLE, available=False, reason_code="sandbox_tool_unavailable")
        policy = SandboxPolicy((Path("/nonexistent-root"),), (), (), Path("/nonexistent-root"))
        with self.assertRaises(SandboxUnavailable):
            wrap(["/bin/true"], policy, {}, report=unavailable)
        with self.assertRaises(SandboxUnavailable):
            wrap(["/bin/true"], policy, {}, report=AVAILABLE)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(os.path.realpath(temporary))
            policy = SandboxPolicy((root,), (), (), root)
            with mock.patch.object(sandbox, "seatbelt_profile", return_value="PROFILE"):
                argv, environment = wrap(["/bin/true", "x"], policy, {"PATH": "/bin"}, report=AVAILABLE)
            self.assertEqual(argv, [SANDBOX_EXEC, "-p", "PROFILE", "--", "/bin/true", "x"])
            self.assertEqual(environment, {"PATH": "/bin", "TMPDIR": str(root) + "/", "XDG_CACHE_HOME": str(root / "cache"),
                                           "CLANG_MODULE_CACHE_PATH": str(root / "clang-module-cache")})
            argv, _ = wrap(["/bin/true"], policy, {}, report=dict(AVAILABLE, backend="bubblewrap"))
            self.assertEqual(argv[0], BWRAP)
            self.assertEqual(argv[-2:], ["--", "/bin/true"])


class SandboxCliTests(unittest.TestCase):
    def cli(self, *args):
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "unopened"
            with contextlib.redirect_stdout(output):
                code = main(["--state-dir", str(state), *args])
            if args[0] == "sandbox":
                self.assertFalse(state.exists())
        response = json.loads(output.getvalue())
        validator().validate(response)
        return code, response

    def test_check_reports_every_boundary_or_refuses(self):
        code, response = self.cli("sandbox", "check")
        if capability()["available"]:
            self.assertEqual(code, 0, response)
            report = response["result"]["sandbox_check"]
            self.assertTrue(report["passed"])
            self.assertEqual({check["name"] for check in report["checks"]}, {
                "workspace_write", "run_tmp_write", "outside_write", "git_rewrite", "hidden_read", "state_read",
                "state_write", "child_inherits", "network_connect", "allowed_writes_took_effect",
                "denied_writes_left_no_trace"})
        else:
            self.assertEqual((code, response["error"]["code"]), (8, "sandbox_unavailable"))

    def test_doctor_reports_the_backend(self):
        code, response = self.cli("doctor")
        self.assertEqual(code, 0)
        self.assertEqual(response["result"]["sandbox"], capability())
        self.assertFalse(response["result"]["capabilities"]["security_isolation"])

    def test_a_failed_boundary_exits_1(self):
        failing = dict(AVAILABLE, checks=[{"name": "outside_write", "expected": "denied", "observed": "allowed",
                                           "passed": False}], passed=False)
        with mock.patch("harness_runtime.cli.sandbox_self_check", return_value=failing):
            code, response = self.cli("sandbox", "check")
        self.assertEqual((code, response["result"]["sandbox_check"]["passed"]), (1, False))


class SandboxRunTests(unittest.TestCase):
    """A sandboxed run request is persisted, fingerprinted and fences execution."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(os.path.realpath(temporary.name)) / "state"
        self.runtime = Runtime(self.directory)
        self.store = self.runtime.store
        self.store.configure_queue(1)

    def invoke(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--state-dir", str(self.directory), *args])
        response = json.loads(output.getvalue())
        validator().validate(response)
        return code, response

    def test_sandboxed_submission_is_stored_fingerprinted_and_schema_valid(self):
        for backend in ("seatbelt", "bubblewrap"):
            report = dict(AVAILABLE, backend=backend)
            with mock.patch.object(sandbox, "capability", return_value=report):
                receipt = self.store.submit(fixture_config(), idempotency_key="sandboxed-" + backend,
                                            sandbox_required=True)
                snapshot = receipt["snapshot"]
                self.assertEqual(snapshot["sandbox"], {"required": True, "backend": backend})
                self.assertEqual(self.store.get(snapshot["task_id"])["sandbox"], snapshot["sandbox"])
                self.assertEqual(self.store.submit(fixture_config(), idempotency_key="sandboxed-" + backend,
                                                   sandbox_required=True), receipt)
                for changed in ({}, {"required": False}):
                    with self.subTest(backend=backend, changed=changed), self.assertRaises(IdempotencyConflict):
                        self.store.submit(fixture_config(), idempotency_key="sandboxed-" + backend)
                validator().validate({"schema_version": 1, "command": "status", "operation_id": None,
                                      "result": {"snapshot": snapshot}, "error": None})
        plain = self.store.submit(fixture_config(), idempotency_key="plain")
        self.assertNotIn("sandbox", plain["snapshot"])
        with mock.patch.object(sandbox, "capability", return_value=AVAILABLE), \
                self.assertRaises(IdempotencyConflict):
            self.store.submit(fixture_config(), idempotency_key="plain", sandbox_required=True)

    def test_refusal_precedes_state_and_side_effects(self):
        unavailable = dict(AVAILABLE, available=False, reason_code="sandbox_tool_unavailable")
        with mock.patch.object(self.store.database, "_transaction") as transaction, \
                mock.patch.object(sandbox, "capability", return_value=unavailable):
            with self.assertRaises(SandboxUnavailable):
                self.store.submit(fixture_config(), idempotency_key="fenced", sandbox_required=True)
            transaction.assert_not_called()
        self.runtime = None
        shutil.rmtree(self.directory)
        for extra in (["--fixture", "counter"], ["--fixture", "counter", "--enqueue"],
                      ["--fixture", "terminal", "--lifetime-seconds", "1"]):
            with mock.patch.object(sandbox, "capability", return_value=unavailable):
                code, response = self.invoke("run", "--steps", "1", "--idempotency-key", "fenced",
                                             "--sandbox", *extra)
            self.assertEqual(code, 8, extra)
            self.assertEqual(response["error"]["code"], "sandbox_unavailable")
            self.assertIsNone(response["operation_id"])
            self.assertFalse(self.directory.exists())

    def _claimed_broker(self, broker_class, config=None, sandbox_required=True):
        with mock.patch.object(sandbox, "capability", return_value=AVAILABLE):
            record = self.store.submit(config or fixture_config(), idempotency_key="fenced",
                                       sandbox_required=sandbox_required)["snapshot"]
        task_id, run_id = record["task_id"], record["run_id"]
        self.lock = owner_lock(self.runtime.directory, run_id)
        self.addCleanup(self.lock.__exit__, None, None, None)
        lease = self.lock.__enter__()
        self.store.claim(task_id, "owner", os.getpid())
        owner = ProcessOwner(self.store, task_id, "owner", lambda: False, lease=lease)
        return broker_class(owner, lease), record

    def test_counter_command_is_wrapped_before_launch_and_run_tmp_is_removed(self):
        broker, record = self._claimed_broker(CounterBroker)
        seen = []

        def wrapped(argv, policy, environment):
            seen.append((tuple(argv), policy, dict(environment)))
            return ["WRAPPER", *argv], dict(environment, WRAPPED="1")

        with mock.patch("harness_runtime.broker.wrap", side_effect=wrapped), \
                mock.patch("harness_runtime.broker.run_process", return_value="result") as launch:
            result = broker.run_counter(self.runtime.directory)
        self.assertEqual(result, "result")
        argv, policy, environment = seen[0]
        self.assertIn("fixture.py", " ".join(argv))
        self.assertEqual(policy.writable, (broker._run_tmp,))
        self.assertIn(Path(self.runtime.directory).resolve(), policy.hidden)
        launched = launch.call_args
        self.assertEqual(launched[0][0][0], "WRAPPER")
        self.assertEqual(launched[1]["env"]["WRAPPED"], "1")
        self.assertEqual(Path(launched[1]["cwd"]).resolve(), broker._run_tmp)
        self.assertFalse(broker._run_tmp.exists())

    @unittest.skipUnless(sys.platform in ("linux", "darwin"), "PTY fixtures need POSIX")
    def test_terminal_command_is_wrapped_before_launch(self):
        broker, record = self._claimed_broker(TerminalBroker, config=terminal_config(lifetime_seconds=1))
        seen = []

        def wrapped(argv, policy, environment):
            seen.append(tuple(argv))
            return ["WRAPPER", *argv], environment

        with mock.patch("harness_runtime.broker.wrap", side_effect=wrapped), \
                mock.patch("harness_runtime.broker.run_process", return_value="result") as launch:
            result = broker.run_terminal(self.runtime.directory)
        self.assertEqual(result, "result")
        self.assertIn("terminal_fixture.py", " ".join(seen[0]))
        self.assertEqual(launch.call_args[0][0][0], "WRAPPER")

    def test_a_wrap_failure_never_launches(self):
        broker, _ = self._claimed_broker(CounterBroker)
        run_tmp = []
        real = tempfile.mkdtemp
        with mock.patch("harness_runtime.broker.tempfile.mkdtemp",
                        side_effect=lambda *a, **kw: run_tmp.append(Path(real(*a, **kw))) or run_tmp[-1]), \
                mock.patch("harness_runtime.broker.wrap", side_effect=SandboxUnavailable("no backend")), \
                mock.patch("harness_runtime.broker.subprocess.Popen") as spawn, \
                self.assertRaises(ProcessStopped) as stopped:
            broker.run_counter(self.runtime.directory)
        self.assertEqual(stopped.exception.reason, "sandbox_unavailable")
        spawn.assert_not_called()
        self.assertEqual(len(run_tmp), 1)
        self.assertFalse(run_tmp[0].exists())

    def test_disk_limits_force_the_sandbox_and_stay_fingerprinted(self):
        disk = {"schema_version": 1, "mechanism": "sandbox_tmpfs_size_cap",
                "available": True, "reason_code": None}
        with mock.patch("harness_runtime.resource_limits.disk_capability", return_value=disk), \
                mock.patch.object(sandbox, "capability", return_value=AVAILABLE), \
                mock.patch.object(self.store.database, "_transaction", wraps=self.store.database._transaction) \
                as transaction:
            receipt = self.store.submit(fixture_config(steps=1), idempotency_key="disk",
                                        required_limits={"disk_bytes": 4 << 20})
            snapshot = receipt["snapshot"]
            self.assertEqual(snapshot["sandbox"], {"required": True, "backend": "seatbelt"})
            self.assertEqual(snapshot["resource_limits"], {"disk_bytes": 4 << 20})
            self.assertEqual(self.store.submit(fixture_config(steps=1), idempotency_key="disk",
                                               required_limits={"disk_bytes": 4 << 20}), receipt)
            for changed in ({"disk_bytes": 2 << 20}, {}, None):
                with self.subTest(changed=changed), self.assertRaises(IdempotencyConflict):
                    self.store.submit(fixture_config(steps=1), idempotency_key="disk", required_limits=changed)
            before = transaction.call_count
            with self.assertRaises(ResourceLimitUnavailable):
                self.store.submit(fixture_config(), idempotency_key="disk-workspace",
                                  required_limits={"disk_bytes": 1},
                                  workspace_request={"repository": "/absent", "base_revision": None})
            self.assertEqual(transaction.call_count, before)
            validator().validate({"schema_version": 1, "command": "status", "operation_id": None,
                                  "result": {"snapshot": snapshot}, "error": None})

    def test_a_sandboxed_command_cannot_read_a_planted_credential(self):
        if not capability()["available"]:
            self.skipTest("no usable sandbox on this host")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(os.path.realpath(temporary))
            run_tmp = root / "tmp"
            run_tmp.mkdir()
            credential = root / "credential-profiles.json"
            credential.write_text("secret-material")
            policy = policy_for([], run_tmp, root / "state", hidden=(credential,))
            argv, environment = wrap(["/bin/sh", "-c", "cat '%s'" % credential], policy, {})
            result = subprocess.run(argv, env=environment, capture_output=True, timeout=20)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(b"secret-material", result.stdout + result.stderr)

    def test_a_disk_limited_run_without_the_sandbox_never_launches(self):
        broker, record = self._claimed_broker(CounterBroker)
        broker._limits = {"disk_bytes": 4 << 20}
        broker._sandbox = None
        with mock.patch("harness_runtime.broker.subprocess.Popen") as spawn, \
                self.assertRaises(ProcessStopped) as stopped:
            broker.run_counter(self.runtime.directory)
        self.assertEqual(stopped.exception.reason, "disk_limit_unavailable")
        spawn.assert_not_called()

    @unittest.skipUnless(capability()["available"], "no usable sandbox on this host")
    def test_fixtures_really_run_inside_the_sandbox(self):
        for fixture, config in (("counter", fixture_config(steps=1, interval_ms=1)),
                                ("terminal", terminal_config(lifetime_seconds=1))):
            with self.subTest(fixture=fixture):
                record = self.store.submit(config, idempotency_key="real-" + fixture,
                                           sandbox_required=True)["snapshot"]
                calls = []
                real_wrap = sandbox.wrap

                def observed(argv, policy, environment, **kwargs):
                    calls.append(policy)
                    return real_wrap(argv, policy, environment, **kwargs)

                with mock.patch("harness_runtime.broker.wrap", side_effect=observed):
                    supervise(self.runtime, record["task_id"])
                snapshot = self.store.get(record["task_id"])
                self.assertEqual(snapshot["run_state"], "finished")
                self.assertEqual(len(calls), 1)
                self.assertIn(Path(self.runtime.directory).resolve(), calls[0].hidden)
                self.assertEqual(snapshot["process_resources"][0]["state"], "exited")

    @unittest.skipUnless(capability()["available"], "no usable sandbox on this host")
    def test_nested_worktree_live_sandbox_allows_worktree_and_hides_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(os.path.realpath(temporary))
            state = root / "state"
            ws = state / "workspaces" / "ws-1"
            other = state / "workspaces" / "ws-other"
            run_tmp = root / "tmp"
            for folder in (ws, other, run_tmp):
                folder.mkdir(parents=True)
            (state / "state.sqlite3").write_text("db-secret")
            (other / "secret.txt").write_text("other-ws-secret")
            (ws / "app.txt").write_text("hello")
            (ws / ".git").write_text("gitdir: /nonexistent\n")
            policy = policy_for([ws], run_tmp, state)

            def run_probe(script):
                argv, environment = wrap(["/bin/sh", "-c", script], policy, {"PATH": os.defpath})
                return subprocess.run(argv, cwd=str(ws), env=environment, capture_output=True, timeout=20)

            ok_rw = run_probe("cat app.txt && echo world > app.txt")
            self.assertEqual(ok_rw.returncode, 0, ok_rw.stderr)
            self.assertEqual((ws / "app.txt").read_text().strip(), "world")

            for label, script in (
                ("state_db_read", "cat '%s'" % (state / "state.sqlite3")),
                ("state_dir_list", "ls '%s'" % state),
                ("other_ws_read", "cat '%s'" % (other / "secret.txt")),
                ("state_write", "echo no > '%s'" % (state / "escape")),
                ("git_rewrite", "echo hooked > '%s'" % (ws / ".git")),
            ):
                with self.subTest(probe=label):
                    res = run_probe(script)
                    self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertFalse((state / "escape").exists())
            self.assertEqual((ws / ".git").read_text(), "gitdir: /nonexistent\n")


if __name__ == "__main__":
    unittest.main()
