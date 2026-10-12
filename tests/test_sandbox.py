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
from harness_runtime.sandbox import (BWRAP, SANDBOX_EXEC, SECRET_DIRECTORIES, SECRET_FILES, SEATBELT_SERVICES,
                                     SWIFTPM_DIAGNOSTICS, SandboxPolicy, SandboxUnavailable, bubblewrap_arguments,
                                     capability, config_directory, policy_for, seatbelt_profile, wrap)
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


if __name__ == "__main__":
    unittest.main()
