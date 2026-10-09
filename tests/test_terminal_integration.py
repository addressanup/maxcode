"""Cross-boundary qualification of the fixed terminal, not general execution."""

import base64
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import harness_runtime
from jsonschema import Draft202012Validator

from harness_state import StorageError
from harness_runtime.control import Runtime, child_environment
from harness_runtime.git_workspace import Git, workspace_request
from harness_runtime.store import ACTIVE, TERMINAL, fixture_config
from harness_runtime.supervisor import supervise
from harness_runtime.terminal_state import terminal_config
from session_assertions import assert_session_history


def encoded(data):
    return base64.b64encode(data).decode("ascii")


def input_arguments(snapshot, data, key):
    return ["input", snapshot["task_id"], "--run-id", snapshot["run_id"],
            "--terminal-id", snapshot["terminal"]["terminal_id"],
            "--owner-generation", str(snapshot["owner_generation"]),
            "--data-base64", encoded(data), "--idempotency-key", key]


@unittest.skipUnless(sys.platform in ("darwin", "linux"), "Native diagnostic PTY required")
class TerminalIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-terminal-integration-")
        self.root = Path(self.temp.name).resolve()
        self.runtime = Runtime(self.root / "state")
        self.store = self.runtime.store
        self.children = []
        self.gates = []
        self.validator = Draft202012Validator(json.loads(
            Path(harness_runtime.__file__).with_name("diagnostic-cli.v1.schema.json").read_text()))

    def tearDown(self):
        # Every process here is a retained test handle. Runtime-owned children
        # are stopped through durable cancellation, never a saved PID.
        for snapshot in self.store.list_tasks():
            if snapshot["run_state"] in ACTIVE or snapshot["run_state"] == "queued":
                self.store.cancel(snapshot["task_id"], idempotency_key="cleanup-" + snapshot["task_id"])
        for gate in self.gates:
            gate.touch()
        for child, service in self.children:
            if service and child.poll() is None:
                child.terminate()
            try:
                child.wait(timeout=35)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
                self.fail("Retained test process did not finish after cancellation")
            finally:
                for stream in (child.stdout, child.stderr):
                    if stream is not None:
                        stream.close()
        for snapshot in self.store.list_tasks():
            self.wait(snapshot["task_id"], lambda s: s["run_state"] in TERMINAL)
        self.temp.cleanup()

    def cli(self, *arguments, code=0):
        result = subprocess.run([sys.executable, "-m", "harness_runtime", "--state-dir",
                                 str(self.runtime.directory), *arguments],
                                env=child_environment(), stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stderr, "")
        response = json.loads(result.stdout)
        self.validator.validate(response)
        self.assertEqual(result.returncode, code, response)
        return response["result"] if response["error"] is None else response["error"]

    def wait(self, task, predicate):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            snapshot = self.runtime.status(task)
            if predicate(snapshot):
                return snapshot
            time.sleep(.02)
        self.fail("Terminal integration timed out: " + repr(snapshot))

    def submit(self, key="terminal", *, repository=None, scope="direct_child", output_limit=65536):
        request = workspace_request(str(repository)) if repository is not None else None
        return self.store.submit(terminal_config(60, output_limit), idempotency_key=key,
                                 workspace_request=request, process_scope=scope)["snapshot"]

    def launch(self, snapshot):
        child = self.runtime.launch(snapshot["task_id"])
        self.assertIsNotNone(child)
        self.children.append((child, False))
        return self.wait(snapshot["task_id"], lambda s: s["run_state"] == "running")

    def send(self, snapshot, data, key, *, code=0):
        return self.cli(*input_arguments(snapshot, data, key), code=code)

    def quit(self, snapshot):
        self.send(snapshot, b"quit\n", "quit-" + snapshot["task_id"])
        return self.wait(snapshot["task_id"], lambda s: s["run_state"] == "finished")

    def worker(self, mode, snapshot, **extra):
        number = len(self.children)
        proof, gate = self.root / ("proof-%d.json" % number), self.root / ("gate-%d" % number)
        self.gates.append(gate)
        spec = dict(mode=mode, task=snapshot["task_id"], directory=str(self.runtime.directory),
                    proof=str(proof), gate=str(gate), **extra)
        child = subprocess.Popen([sys.executable, str(Path(__file__).with_name("terminal_integration_worker.py")),
                                  json.dumps(spec)], env=child_environment(), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.children.append((child, False))
        return child, proof, gate

    def gate_snapshot(self, child, proof):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and child.poll() is None:
            if proof.exists():
                try:
                    return json.loads(proof.read_text())
                except json.JSONDecodeError:
                    pass
            time.sleep(.01)
        out, error = child.communicate(timeout=5)
        self.fail("Worker missed checkpoint: %r %r" % (out, error))

    def repository(self):
        if not shutil.which("git"):
            self.skipTest("System Git required")
        path = self.root / "source repo"
        path.mkdir()
        git = Git()
        git.run(path, "init", "-q")
        git.run(path, "config", "user.name", "Fixture User")
        git.run(path, "config", "user.email", "fixture@example.invalid")
        (path / "file.txt").write_text("base\n")
        git.run(path, "add", "--all")
        git.run(path, "-c", "commit.gpgSign=false", "commit", "-qm", "initial")
        return path, git

    def service(self):
        child = subprocess.Popen([sys.executable, "-m", "harness_runtime", "--state-dir",
                                  str(self.runtime.directory), "service", "run", "--max-active", "2"],
                                 env=child_environment(), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.children.append((child, True))
        return child

    def mixed_workspace_queue(self, scope):
        repository, git = self.repository()
        (repository / "file.txt").write_text("staged\n")
        git.run(repository, "add", "file.txt")
        (repository / "file.txt").write_text("unstaged\n")
        (repository / "private.txt").write_text("user data\n")
        source_status, source_index = git.status(repository), (repository / ".git/index").read_bytes()
        snapshots = [self.cli("run", "--fixture", "terminal", "--lifetime-seconds", "60",
                              "--repository", str(repository), "--enqueue", "--process-scope", scope.replace("_", "-"),
                              "--idempotency-key", key)["snapshot"] for key in ("first", "second")]
        counter = self.cli("run", "--fixture", "counter", "--steps", "1", "--interval-ms", "1",
                           "--repository", str(repository), "--enqueue", "--process-scope", scope.replace("_", "-"),
                           "--idempotency-key", "counter")["snapshot"]
        service = self.service()
        snapshots = [self.wait(s["task_id"], lambda s: s["run_state"] == "running") for s in snapshots]
        self.assertEqual(self.store.get(counter["task_id"])["run_state"], "queued")
        self.assertEqual(self.store.queue_status()["occupied"], 2)
        for key in ("run_id", "owner_token", "supervisor_pid", "process_pid"):
            self.assertNotEqual(snapshots[0][key], snapshots[1][key])
        self.assertNotEqual(snapshots[0]["session"]["session_id"], snapshots[1]["session"]["session_id"])
        self.assertNotEqual(snapshots[0]["terminal"]["terminal_id"], snapshots[1]["terminal"]["terminal_id"])
        for field in ("path", "branch"):
            self.assertNotEqual(snapshots[0]["workspace"]["plan"][field], snapshots[1]["workspace"]["plan"][field])
        first_path = Path(snapshots[0]["workspace"]["plan"]["path"])
        (first_path / "file.txt").write_text("only first workspace\n")
        changed = self.cli("diff", snapshots[0]["task_id"])["diff"]
        untouched = self.cli("diff", snapshots[1]["task_id"])["diff"]
        self.assertIn(b"+only first workspace", base64.b64decode(changed["data"]))
        self.assertEqual(base64.b64decode(untouched["data"]), b"")
        service.kill()
        service.wait(timeout=10)
        self.service()
        for snapshot, data in zip(snapshots, (b"alpha\n", b"beta\n")):
            current = self.cli("status", snapshot["task_id"])["snapshot"]
            for key in ("run_id", "owner_token", "owner_generation", "supervisor_pid", "process_pid"):
                self.assertEqual(current[key], snapshot[key])
            self.assertEqual(current["terminal"]["terminal_id"], snapshot["terminal"]["terminal_id"])
            self.send(snapshot, data, "input-" + snapshot["task_id"])
            self.wait(snapshot["task_id"], lambda s: s["terminal"]["inputs"][0]["state"] == "written" and
                      s["output"]["observed_bytes"] >= len(b"terminal ready\n") + 7 + 2 * (len(data) - 1))
        first, second = snapshots
        foreign = dict(first, terminal=second["terminal"])
        self.send(foreign, b"wrong\n", "foreign-input", code=11)
        cursor = {"stream": "terminal_output", "task_id": first["task_id"],
                  "terminal_id": second["terminal"]["terminal_id"], "offset": 0}
        self.cli("attach", first["task_id"], "--wait-seconds", "0", "--output-cursor", json.dumps(cursor), code=2)
        self.cli("cancel", first["task_id"], "--idempotency-key", "cancel-first")
        self.wait(first["task_id"], lambda s: s["run_state"] == "cancelled")
        self.quit(second)
        self.wait(counter["task_id"], lambda s: s["run_state"] == "finished")
        for snapshot, line, excluded in ((first, b"alpha", b"beta"), (second, b"beta", b"alpha")):
            replay = self.cli("attach", snapshot["task_id"], "--wait-seconds", "0")["replay"]
            output = base64.b64decode(replay["output"]["data"])
            self.assertIn(b"input " + line.hex().encode() + b"\n", output)
            self.assertNotIn(b"input " + excluded.hex().encode() + b"\n", output)
        finals = [self.store.get(s["task_id"]) for s in (*snapshots, counter)]
        self.assertEqual(len({s["workspace"]["plan"]["path"] for s in finals}), 3)
        for snapshot in finals:
            self.assertEqual(snapshot["workspace"]["state"], "ready")
            self.assertTrue(all(r["state"] == "exited" for r in snapshot["process_resources"]))
            if scope == "linux_subreaper":
                self.assertEqual(snapshot["execution_scope"]["state"], "empty")
            path = Path(snapshot["workspace"]["plan"]["path"])
            self.assertEqual((path / "file.txt").read_text(),
                             "only first workspace\n" if path == first_path else "base\n")
            self.assertFalse((path / "private.txt").exists())
            assert_session_history(self, self.store, snapshot["task_id"])
        self.assertEqual(self.store.queue_status()["occupied"], 0)
        self.assertEqual(git.status(repository), source_status)
        self.assertEqual((repository / ".git/index").read_bytes(), source_index)
        self.assertEqual((repository / "file.txt").read_text(), "unstaged\n")
        self.assertEqual((repository / "private.txt").read_text(), "user data\n")

    def test_concurrent_terminal_workspaces_and_mixed_queue_survive_dispatcher_loss(self):
        self.mixed_workspace_queue("direct_child")

    @unittest.skipUnless(sys.platform == "linux", "Linux subreaper workspace integration")
    def test_linux_terminal_workspaces_and_mixed_queue_confirm_empty_scopes(self):
        self.mixed_workspace_queue("linux_subreaper")

    def lost_input_ack(self, phase):
        snapshot = self.launch(self.submit())
        task = snapshot["task_id"]
        arguments = input_arguments(snapshot, b"ack-lost\n", "lost-ack")
        child, proof, _ = self.worker("input_commit", snapshot, phase=phase,
                                     arguments=["--state-dir", str(self.runtime.directory), *arguments])
        out, error = child.communicate(timeout=30)
        self.assertEqual((child.returncode, out, error), (77, b"", b""))
        candidate = json.loads(proof.read_text())
        current = self.store.get(task)
        self.assertEqual(len(current["terminal"]["inputs"]), int(phase == "after"))
        retried = self.cli(*arguments)["receipt"]
        if phase == "after":
            self.assertEqual(retried, candidate)
        else:
            self.assertNotEqual(retried["operation_id"], candidate["operation_id"])
        self.wait(task, lambda s: s["terminal"]["inputs"][0]["state"] == "written")
        self.assertEqual(self.cli(*arguments)["receipt"], retried)
        self.quit(snapshot)
        self.assertEqual(self.cli(*arguments)["receipt"], retried)
        self.send(snapshot, b"different\n", "lost-ack", code=11)
        final = self.cli("attach", task, "--wait-seconds", "0")
        data = base64.b64decode(final["replay"]["output"]["data"])
        self.assertEqual(data.count(b"input " + b"ack-lost".hex().encode() + b"\n"), 1)
        self.assertEqual(len(final["snapshot"]["terminal"]["inputs"]), 2)
        assert_session_history(self, self.store, task)

    def test_client_death_before_input_commit_allows_one_new_admission(self):
        self.lost_input_ack("before")

    def test_client_death_after_input_commit_replays_only_the_original_receipt(self):
        self.lost_input_ack("after")

    def test_large_native_input_records_the_actual_single_write_without_resending(self):
        snapshot = self.submit()
        task = snapshot["task_id"]
        child, proof, _ = self.worker("observe_write", snapshot)
        running = self.wait(task, lambda s: s["run_state"] == "running")
        data = b"x" * 4095 + b"\n"
        receipt = self.send(running, data, "large")["receipt"]
        current = self.wait(task, lambda s: s["terminal"]["inputs"][0]["state"] in ("written", "partial"))
        writes = json.loads(proof.read_text())
        self.assertEqual(len(writes), 1)
        count = writes[0]["count"]
        self.assertEqual(writes[0]["data_base64"], encoded(data))
        request = current["terminal"]["inputs"][0]
        self.assertEqual(request["accepted_bytes"], count)
        self.assertEqual(request["state"], "written" if count == len(data) else "partial")
        self.assertGreater(count, 0)
        self.assertLessEqual(count, len(data))
        for _ in range(2):
            self.assertEqual(self.send(running, data, "large")["receipt"], receipt)
        self.cli("cancel", task, "--idempotency-key", "stop")
        out, error = child.communicate(timeout=30)
        self.assertEqual((child.returncode, out, error), (0, b"", b""))
        self.assertEqual(json.loads(proof.read_text()), writes)
        self.assertEqual(self.send(running, data, "large")["receipt"], receipt)
        assert_session_history(self, self.store, task)

    def test_paginated_cli_replay_preserves_exact_prefix_gaps_and_checkpoint_history(self):
        snapshot = self.launch(self.submit(output_limit=70000))
        task = snapshot["task_id"]
        expected = bytearray(b"terminal ready\n")
        # Keep one line below the observed native Mac input-buffer boundary.
        # Partial writes have their own real-syscall evidence above.
        for number in range(48):
            line = ("line-%02d:" % number).encode().ljust(767, b"x")
            self.store.terminals.submit_input(task, encoded(line + b"\n"), run_id=snapshot["run_id"],
                                             terminal_id=snapshot["terminal"]["terminal_id"],
                                             expected_generation=snapshot["owner_generation"], idempotency_key=str(number))
            expected.extend(b"input " + line.hex().encode() + b"\n")
            self.wait(task, lambda s: s["terminal"]["inputs"][-1]["state"] == "written" and
                      s["output"]["observed_bytes"] == len(expected))
        final = self.quit(snapshot)
        expected.extend(b"input " + b"quit".hex().encode() + b"\n")
        self.assertEqual(final["output"]["observed_bytes"], len(expected))
        self.assertGreater(final["cursor"]["sequence"], 100)
        retained, events, gaps, pages = bytearray(), [], [], 0
        arguments = []
        while True:
            result = self.cli("attach", task, "--wait-seconds", "0", *arguments)
            control, output = result["replay"]["control"], result["replay"]["output"]
            retained.extend(base64.b64decode(output["data"]))
            events.extend(control["events"])
            gaps.extend(output["gaps"])
            pages += 1
            if not control["has_more"] and not output["has_more"]:
                break
            self.assertLess(pages, 10)
            arguments = ["--cursor", json.dumps(control["cursor"]), "--output-cursor", json.dumps(output["cursor"])]
        self.assertGreater(pages, 1)
        self.assertEqual(retained, expected[:70000])
        self.assertEqual(gaps, [{"start": 70000, "end": len(expected)}])
        self.assertEqual(output["cursor"]["offset"], len(expected))
        self.assertEqual([e["sequence"] for e in events], list(range(1, final["cursor"]["sequence"] + 1)))
        self.assertEqual(len({e["event_id"] for e in events}), len(events))
        reopened = Runtime(self.runtime.directory).store
        self.assertEqual(reopened.get(task), final)
        assert_session_history(self, reopened, task)

    def test_workspace_preparation_failure_closes_pending_terminal_and_releases_capacity(self):
        self.store.configure_queue(1)
        repository = self.root / "not a repository"
        repository.mkdir()
        snapshot = self.submit(repository=repository)
        supervise(self.runtime, snapshot["task_id"])
        final = self.store.get(snapshot["task_id"])
        self.assertEqual(final["run_state"], "failed")
        self.assertEqual(final["terminal"]["state"], "closed")
        self.assertIsNone(final["terminal"]["process_resource_id"])
        self.assertEqual(final["terminal"]["inputs"], [])
        self.assertEqual(final["output"]["observed_bytes"], 0)
        self.assertEqual(self.store.queue_status()["available"], 1)
        assert_session_history(self, self.store, snapshot["task_id"])

    def test_input_and_cancellation_after_workspace_ready_cannot_start_a_terminal(self):
        repository, _ = self.repository()
        self.store.configure_queue(1)
        snapshot = self.submit(repository=repository)
        child, proof, gate = self.worker("workspace_ready", snapshot)
        ready = self.gate_snapshot(child, proof)
        self.assertEqual(ready["workspace"]["state"], "ready")
        self.assertEqual(ready["terminal"]["state"], "pending")
        self.send(ready, b"too early\n", "early", code=11)
        self.cli("cancel", snapshot["task_id"], "--idempotency-key", "stop")
        gate.touch()
        out, error = child.communicate(timeout=30)
        self.assertEqual((child.returncode, out, error), (0, b"", b""))
        final = self.store.get(snapshot["task_id"])
        self.assertEqual(final["run_state"], "cancelled")
        self.assertEqual(final["workspace"], ready["workspace"])
        self.assertTrue(Path(final["workspace"]["plan"]["path"]).is_dir())
        self.assertIsNone(final["terminal"]["process_resource_id"])
        self.assertEqual(final["terminal"]["inputs"], [])
        self.assertEqual(final["terminal"]["state"], "closed")
        self.assertEqual(self.store.queue_status()["available"], 1)
        assert_session_history(self, self.store, snapshot["task_id"])

    def workspace_owner_death(self, phase):
        repository, _ = self.repository()
        self.store.configure_queue(1)
        snapshot = self.submit(repository=repository)
        task = snapshot["task_id"]
        proof = self.root / "workspace-crash.json"
        child = subprocess.Popen([sys.executable, str(Path(__file__).with_name("terminal_crash_worker.py")),
                                  str(self.runtime.directory), task, "workspace.ready", phase, str(proof)],
                                 env=child_environment(), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.children.append((child, False))
        out, error = child.communicate(timeout=30)
        self.assertEqual((child.returncode, out, error), (77, b"", b""))
        evidence = json.loads(proof.read_text())
        self.assertEqual(self.store.get(task), evidence["before" if phase == "before" else "candidate"])
        assert_session_history(self, self.store, task)
        final = self.runtime.status(task)
        self.assertEqual(final["run_state"], "interrupted")
        self.assertEqual(final["terminal"]["state"], "unknown")
        self.assertIsNone(final["terminal"]["process_resource_id"])
        self.assertEqual(final["session"]["session_id"], snapshot["session"]["session_id"])
        self.assertTrue(Path(final["workspace"]["plan"]["path"]).is_dir())
        self.assertEqual(self.store.queue_status()["available"], 0)
        self.assertIsNone(self.runtime.launch(task))
        assert_session_history(self, self.store, task)

    def test_owner_death_before_workspace_ready_commit_retains_uncertainty(self):
        self.workspace_owner_death("before")

    def test_owner_death_after_workspace_ready_commit_never_admits_a_terminal(self):
        self.workspace_owner_death("after")

    def cancellation_order(self, mode):
        snapshot = self.submit()
        task = snapshot["task_id"]
        child, proof, gate = self.worker(mode, snapshot)
        running = self.wait(task, lambda s: s["run_state"] == "running")
        self.send(running, b"first\n", "first")
        at_gate = self.gate_snapshot(child, proof)
        expected = "queued" if mode == "before_dispatch" else "dispatching"
        self.assertEqual(at_gate["terminal"]["inputs"][0]["state"], expected)
        self.send(running, b"second\n", "second")
        self.cli("cancel", task, "--idempotency-key", "stop")
        gate.touch()
        out, error = child.communicate(timeout=30)
        self.assertEqual((child.returncode, out, error), (0, b"", b""))
        final = self.store.get(task)
        self.assertEqual(final["run_state"], "cancelled")
        first, second = final["terminal"]["inputs"]
        self.assertEqual((first["state"], first["accepted_bytes"]),
                         ("rejected", 0) if mode == "before_dispatch" else ("written", 6))
        self.assertEqual((second["state"], second["accepted_bytes"]), ("rejected", 0))
        self.assertEqual(final["terminal"]["state"], "closed")
        self.assertTrue(all(r["state"] == "exited" for r in final["process_resources"]))
        assert_session_history(self, self.store, task)

    def test_cancellation_before_input_dispatch_rejects_both_pending_requests(self):
        self.cancellation_order("before_dispatch")

    def test_cancellation_after_input_dispatch_preserves_only_the_admitted_write(self):
        self.cancellation_order("after_dispatch")

    def test_output_commit_failure_retains_unknown_terminal_and_reserved_capacity(self):
        self.store.configure_queue(1)
        snapshot = self.submit()
        with patch.object(self.store, "append_output", side_effect=StorageError("injected output failure")):
            with self.assertRaises(StorageError):
                supervise(self.runtime, snapshot["task_id"])
        final = self.runtime.status(snapshot["task_id"])
        self.assertEqual(final["run_state"], "interrupted")
        self.assertEqual(final["terminal"]["state"], "unknown")
        self.assertEqual(final["output"]["observed_bytes"], 0)
        self.assertTrue(all(r["state"] == "exited" for r in final["process_resources"]))
        self.assertEqual(self.store.queue_status()["available"], 0)
        queued = self.store.submit(fixture_config(steps=1), idempotency_key="waiting")["snapshot"]
        candidate = self.runtime.launch(queued["task_id"])
        self.assertIsNotNone(candidate)
        self.children.append((candidate, False))
        self.assertEqual(candidate.wait(timeout=30), 0)
        self.assertEqual(self.store.get(queued["task_id"])["run_state"], "queued")
        self.assertEqual(self.store.get(queued["task_id"])["process_resources"], [])
        assert_session_history(self, self.store, snapshot["task_id"])


if __name__ == "__main__":
    unittest.main()
