"""Qualify diagnostic cleanup across real clients, owners, queues and history."""

import base64
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path

from harness_state import Conflict
from harness_runtime.control import Runtime, child_environment, owner_lock
from harness_runtime.service import service_status
from harness_runtime.store import ACTIVE, TERMINAL
from harness_runtime.terminal_state import terminal_config
from legacy_runtime import remove_session_bindings
from session_assertions import assert_session_history
from test_state import fixture
from test_terminal_integration import input_arguments
from test_workspace_cleanup import CleanupFixture


class CleanupIntegrationTests(CleanupFixture):
    def setUp(self):
        super().setUp()
        self.gates, self.services, self.forwarders = [], [], []

    def tearDown(self):
        for gate in self.gates:
            gate.touch()
        for service in self.services:
            if service.poll() is None:
                service.terminate()
        for snapshot in self.store.list_tasks():
            if snapshot["run_state"] in ACTIVE or snapshot["run_state"] == "queued":
                self.store.cancel(snapshot["task_id"], idempotency_key="teardown-" + snapshot["task_id"])
        for child in self.children:
            try:
                child.wait(timeout=60)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
                self.fail("Retained test process did not finish after cancellation")
            finally:
                for stream in (child.stdout, child.stderr):
                    if stream is not None:
                        stream.close()
        for started, done in self.forwarders:
            if started.exists():
                self.proof(done)
        for snapshot in self.store.list_tasks():
            self.settled(snapshot["task_id"])
        self.temp.cleanup()

    def request(self, *arguments, code=0):
        actual, response = self.cli(*arguments)
        self.assertEqual(actual, code, response)
        return response["result"] if response["error"] is None else response["error"]

    def wait(self, task, predicate):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            snapshot = self.runtime.status(task)
            if predicate(snapshot):
                return snapshot
            time.sleep(.02)
        self.fail("Cleanup integration timed out: " + repr(snapshot))

    def settled(self, task):
        snapshot = self.wait(task, lambda s: s["run_state"] in TERMINAL)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            with owner_lock(self.runtime.directory, snapshot["run_id"]) as lease:
                if lease:
                    return snapshot
            time.sleep(.01)
        self.fail("Completed owner did not release its run lock")

    def launch(self, task):
        child = self.runtime.launch(task)
        self.assertIsNotNone(child)
        self.children.append(child)
        return child

    def service(self, capacity=1):
        child = subprocess.Popen([sys.executable, "-m", "harness_runtime", "--state-dir",
                                  str(self.runtime.directory), "service", "run", "--max-active", str(capacity)],
                                 env=child_environment(), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.children.append(child)
        self.services.append(child)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            self.assertIsNone(child.poll(), "Dispatch service exited during startup")
            status = service_status(self.runtime)
            if status["lock_held"] and status["queue"]["max_active"] == capacity:
                return child
            time.sleep(.02)
        self.fail("Dispatch service did not acquire its lock")

    def proof(self, path, child=None):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if path.exists():
                try:
                    return json.loads(path.read_text())
                except json.JSONDecodeError:
                    pass
            if child is not None:
                self.assertIsNone(child.poll(), "Worker exited before its checkpoint")
            time.sleep(.01)
        self.fail("Missing worker checkpoint: " + str(path))

    def worker(self, mode, task, plan=None):
        prefix = self.root / ("worker-%d" % len(self.children))
        proof, gate, done, effects = [Path(str(prefix) + suffix) for suffix in (".json", ".gate", ".done", ".effects")]
        self.gates.append(gate)
        spec = dict(mode=mode, directory=str(self.runtime.directory), task=task,
                    proof=str(proof), gate=str(gate), done=str(done), effects=str(effects),
                    plan=None if plan is None else plan["plan_id"])
        filename = "terminal_integration_worker.py" if mode == "workspace_ready" else "cleanup_integration_worker.py"
        child = subprocess.Popen([sys.executable, str(Path(__file__).with_name(filename)), json.dumps(spec)],
                                 env=child_environment(), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.children.append(child)
        if mode == "inflight_remove":
            self.forwarders.append((proof, done))
        return child, proof, gate, done, effects

    def apply(self, task, plan=None, code=0):
        plan = self.preview(task) if plan is None else plan
        result = self.request("workspace", "cleanup", task, "--apply", plan["plan_id"], code=code)
        return result.get("cleanup_apply", result)

    def source(self):
        return ({p.name: p.read_bytes() for p in self.repository.iterdir() if p.is_file()},
                (self.repository / ".git/index").read_bytes(), self.git.commit(self.repository, "HEAD"))

    def history(self):
        with self.store.database._transaction() as db:
            return {table: {tuple(row) for row in db.execute("SELECT * FROM " + table)}
                    for table in ("runtime_requests", "runtime_events", "snapshots", "artifacts")}

    def assert_history_retained(self, before):
        after = self.history()
        for table, rows in before.items():
            self.assertTrue(rows <= after[table], table)

    def test_cli_run_retry_and_saved_cursors_after_cleanup_preserve_original_history(self):
        (self.repository / "file.txt").write_text("staged source\n")
        self.git.run(self.repository, "add", "file.txt")
        (self.repository / "file.txt").write_text("unstaged source\n")
        (self.repository / "private.txt").write_text("private source\n")
        source = self.source()
        arguments = ["run", "--fixture", "counter", "--steps", "4", "--interval-ms", "1",
                     "--repository", str(self.repository), "--idempotency-key", "cli-counter"]
        submitted = self.request(*arguments, "--wait-seconds", "60", code=3)
        task = submitted["snapshot"]["task_id"]
        before = self.settled(task)
        first = self.request("attach", task, "--wait-seconds", "0")["replay"]
        self.assertEqual(base64.b64decode(first["output"]["data"]), b"tick 0001\ntick 0002\ntick 0003\ntick 0004\n")
        history = self.history()
        plan = self.preview(task)
        removed = self.apply(task, plan)
        replay = self.request("attach", task, "--wait-seconds", "0", "--cursor", json.dumps(first["control"]["cursor"]),
                              "--output-cursor", json.dumps(first["output"]["cursor"]))
        self.assertEqual([e["type"] for e in replay["replay"]["control"]["events"]],
                         ["workspace.cleanup_dispatching", "workspace.cleanup_removed"])
        self.assertEqual(replay["replay"]["output"]["data"], "")
        self.assertEqual(replay["snapshot"]["session"]["session_id"], before["session"]["session_id"])
        self.assertEqual(replay["snapshot"]["process_resources"], before["process_resources"])
        stable = self.database_contents()
        retry = self.request(*arguments)
        self.assertEqual(retry["receipt"], submitted["receipt"])
        self.assertEqual(self.apply(task, plan), removed)
        self.assertEqual(self.database_contents(), stable)
        self.assertFalse(Path(before["workspace"]["plan"]["path"]).exists())
        self.assertEqual(self.source(), source)
        self.assert_history_retained(history)
        assert_session_history(self, self.store, task)

    def test_terminal_replay_spans_cleanup_with_gaps_and_post_cleanup_input_receipts(self):
        task = self.submit(config=terminal_config(60, 70000))
        child = self.launch(task)
        active = self.wait(task, lambda s: s["run_state"] == "running" and s["output"]["observed_bytes"] >= 15)
        expected = bytearray(b"terminal ready\n")
        receipt = None
        for number in range(48):
            line = ("line-%02d:" % number).encode().ljust(767, b"x")
            args = input_arguments(active, line + b"\n", str(number))
            if number == 0:
                first_args = args
                receipt = self.request(*args)["receipt"]
            else:
                self.store.terminals.submit_input(task, base64.b64encode(line + b"\n").decode(),
                    run_id=active["run_id"], terminal_id=active["terminal"]["terminal_id"],
                    expected_generation=active["owner_generation"], idempotency_key=str(number))
            expected.extend(b"input " + line.hex().encode() + b"\n")
            self.wait(task, lambda s: s["terminal"]["inputs"][-1]["state"] == "written" and
                      s["output"]["observed_bytes"] == len(expected))
        self.request(*input_arguments(active, b"quit\n", "quit"))
        expected.extend(b"input " + b"quit".hex().encode() + b"\n")
        self.assertEqual(child.wait(timeout=60), 0)
        final = self.settled(task)
        history = self.history()
        page = self.request("attach", task, "--wait-seconds", "0")["replay"]
        self.assertTrue(page["control"]["has_more"])
        self.assertTrue(page["output"]["has_more"])
        retained = bytearray(base64.b64decode(page["output"]["data"]))
        events, gaps = list(page["control"]["events"]), list(page["output"]["gaps"])
        self.apply(task)
        for _ in range(10):
            page = self.request("attach", task, "--wait-seconds", "0", "--cursor", json.dumps(page["control"]["cursor"]),
                                "--output-cursor", json.dumps(page["output"]["cursor"]))["replay"]
            retained.extend(base64.b64decode(page["output"]["data"]))
            events.extend(page["control"]["events"])
            gaps.extend(page["output"]["gaps"])
            if not page["control"]["has_more"] and not page["output"]["has_more"]:
                break
        else:
            self.fail("Cleanup replay did not finish")
        self.assertEqual(retained, expected[:70000])
        self.assertEqual(gaps, [{"start": 70000, "end": len(expected)}])
        self.assertEqual(page["output"]["cursor"]["offset"], len(expected))
        current = self.store.get(task)
        self.assertEqual([e["sequence"] for e in events], list(range(1, current["cursor"]["sequence"] + 1)))
        self.assertEqual(len({e["event_id"] for e in events}), len(events))
        self.assertEqual([e["type"] for e in events[-2:]], ["workspace.cleanup_dispatching", "workspace.cleanup_removed"])
        stable = self.database_contents()
        self.assertEqual(self.request(*first_args)["receipt"], receipt)
        self.request(*input_arguments(active, b"changed\n", "0"), code=11)
        self.request(*input_arguments(active, b"new\n", "new"), code=11)
        self.assertEqual(self.database_contents(), stable)
        self.assertEqual(current["terminal"], final["terminal"])
        self.assertEqual(current["output"], final["output"])
        self.assert_history_retained(history)
        assert_session_history(self, Runtime(self.runtime.directory).store, task)

    def mixed_queue(self, scope):
        clean = self.submit(key="clean", scope=scope)
        self.assertEqual(self.launch(clean).wait(timeout=60), 0)
        (self.repository / "file.txt").write_text("source user work\n")
        source = self.source()
        active = self.submit(key="active", config=terminal_config(60), scope=scope)
        queued = self.submit(key="queued", scope=scope)
        service = self.service()
        running = self.wait(active, lambda s: s["run_state"] == "running" and s["output"]["observed_bytes"] >= 15)
        active_path = Path(running["workspace"]["plan"]["path"])
        (active_path / "file.txt").write_text("retained task edits\n")
        self.assertEqual(self.store.get(queued)["run_state"], "queued")
        self.assertIsNone(service.poll())
        service.kill()
        service.wait(timeout=10)
        replacement = self.service()
        self.apply(clean)
        self.assertIsNone(replacement.poll())
        current = self.request("status", active)["snapshot"]
        for field in ("run_id", "owner_token", "owner_generation", "supervisor_pid", "process_pid"):
            self.assertEqual(current[field], running[field])
        self.assertEqual(self.store.get(queued)["run_state"], "queued")
        self.assertEqual(self.store.queue_status()["occupied"], 1)
        self.request("cancel", active, "--idempotency-key", "stop", "--wait-seconds", "60", code=5)
        dirty = self.settled(active)
        finished = self.settled(queued)
        self.assertIn("worktree_changes", self.codes(self.preview(active)))
        self.apply(active, code=11)
        self.apply(queued)
        self.assertEqual((active_path / "file.txt").read_text(), "retained task edits\n")
        self.assertEqual(self.source(), source)
        self.assertEqual(self.store.queue_status()["occupied"], 0)
        for snapshot in (self.store.get(clean), dirty, finished):
            if scope == "linux_subreaper":
                self.assertEqual(snapshot["execution_scope"]["state"], "empty")
            assert_session_history(self, self.store, snapshot["task_id"])

    def test_cleanup_and_dirty_retention_coexist_with_restarted_mixed_queue(self):
        self.mixed_queue("direct_child")

    @unittest.skipUnless(sys.platform == "linux", "Linux subreaper integration")
    def test_linux_mixed_queue_cleanup_requires_confirmed_scope_completion(self):
        self.mixed_queue("linux_subreaper")

    def test_finished_and_removed_dependent_task_still_retains_its_source_workspace(self):
        parent, path = self.execute()
        child = self.submit(key="dependent", repository=path)
        self.assertEqual(self.launch(child).wait(timeout=60), 0)
        self.apply(parent, code=11)
        self.apply(child)
        self.runtime = Runtime(self.runtime.directory)
        self.store = self.runtime.store
        plan = self.preview(parent)
        self.assertEqual(plan["retention"]["blocking_task_ids"], [child])
        before = self.files(), self.database_contents()
        self.apply(parent, plan, code=11)
        self.assertEqual((self.files(), self.database_contents()), before)
        self.assertTrue(path.is_dir())
        for task in (parent, child):
            assert_session_history(self, self.store, task)

    def test_client_loss_after_success_returns_original_receipt_without_touching_recreated_path(self):
        task, path = self.execute()
        plan = self.preview(task)
        child, proof, _, _, effects = self.worker("ack", task, plan)
        receipt = self.proof(proof, child)
        self.assertEqual(receipt["state"], "removed")
        child.kill()
        out, err = child.communicate(timeout=60)
        self.assertEqual((out, err), (b"", b""))
        path.mkdir()
        (path / "valuable").write_text("new user files")
        before = self.files(), self.database_contents()
        self.assertEqual(self.apply(task, plan), receipt)
        self.assertEqual(self.apply(task, plan), receipt)
        self.assertEqual((self.files(), self.database_contents()), before)
        self.assertEqual(effects.read_text().splitlines(), ["worktree unlock", "worktree remove", "update-ref --no-deref"])
        assert_session_history(self, self.store, task)

    def test_git_child_finishes_after_client_death_while_reservations_and_unknown_receipt_survive(self):
        task, path = self.execute()
        plan = self.preview(task)
        snapshot = self.store.get(task)
        child, proof, gate, done, effects = self.worker("inflight_remove", task, plan)
        admitted = self.proof(proof, child)
        self.assertEqual(admitted["parent_pid"], child.pid)
        self.assertEqual(admitted["command"][-3:], ["worktree", "remove", str(path)])
        child.kill()
        child.wait(timeout=10)
        self.assertFalse(done.exists())
        self.assertEqual(self.store.get(task)["workspace"]["cleanup"]["state"], "dispatching")
        unknown = self.apply(task, plan, code=7)
        self.assertEqual(unknown["state"], "unknown")
        for target in (path, path / "nested", Path(snapshot["workspace"]["identity"]["git_dir"])):
            self.request("run", "--fixture", "counter", "--repository", str(target),
                         "--idempotency-key", "late-dependent", "--enqueue", code=11)
        document, artifacts = fixture()
        with self.assertRaises(Conflict):
            Runtime(self.runtime.directory).store.database.create(document, artifacts=artifacts, idempotency_key="late-import")
        self.assertTrue(path.is_dir())
        self.assertFalse(done.exists())
        gate.touch()
        self.assertEqual(self.proof(done)["returncode"], 0)
        child.communicate(timeout=60)
        self.assertFalse(path.exists())
        self.assertFalse(Path(snapshot["workspace"]["identity"]["git_dir"]).exists())
        # The admitted removal completed, but the dead client never deleted its
        # branch or committed success. Neither a retry nor service restart may.
        self.assertEqual(self.git.commit(self.repository, snapshot["workspace"]["plan"]["branch"]),
                         snapshot["workspace"]["plan"]["base_revision"])
        self.assertEqual(self.apply(task, plan, code=7), unknown)
        unrelated = self.submit(key="unrelated")
        service = self.service()
        self.settled(unrelated)
        service.terminate()
        service.wait(timeout=60)
        self.assertEqual(self.apply(task, plan, code=7), unknown)
        path.mkdir()
        (path / "valuable").write_text("recreated only after the child finished")
        before = self.files(), self.database_contents()
        self.assertEqual(self.apply(task, plan, code=7), unknown)
        self.assertEqual((self.files(), self.database_contents()), before)
        self.assertEqual(effects.read_text().splitlines(), ["worktree unlock", "worktree remove"])
        assert_session_history(self, self.store, task)

    def owner_loss(self, scope):
        self.store.configure_queue(1)
        task = self.submit(config=terminal_config(60), scope=scope)
        queued = self.submit(key="queued", scope=scope)
        child, proof, _, _, _ = self.worker("workspace_ready", task)
        ready = self.proof(proof, child)
        path = Path(ready["workspace"]["plan"]["path"])
        active = self.preview(task)
        self.apply(task, active, code=11)
        child.kill()
        child.communicate(timeout=60)
        original = self.database_contents()
        self.preview(task)
        self.assertEqual(self.database_contents(), original)
        interrupted = self.request("status", task)["snapshot"]
        self.assertEqual(interrupted["run_state"], "interrupted")
        service = self.service()
        status = self.request("service", "status")["service"]["queue"]
        self.assertEqual(status["occupied"], 1)
        self.assertEqual(status["available"], 0)
        self.apply(task, code=7)
        self.assertEqual(self.store.get(queued)["run_state"], "queued")
        self.assertEqual(self.store.get(queued)["process_resources"], [])
        self.assertTrue(path.is_dir())
        self.assertNotIn("cleanup", self.store.get(task)["workspace"])
        service.terminate()
        service.wait(timeout=60)
        assert_session_history(self, self.store, task)

    def test_real_workspace_owner_loss_blocks_cleanup_and_retains_queue_capacity(self):
        self.owner_loss("direct_child")

    @unittest.skipUnless(sys.platform == "linux", "Linux owner-loss scope integration")
    def test_linux_workspace_owner_loss_never_authorizes_cleanup_or_replacement(self):
        self.owner_loss("linux_subreaper")

    def test_legacy_upgrade_binding_and_cleanup_preserve_old_event_and_receipt_bytes(self):
        task, path = self.execute()
        with self.store.database._transaction(write=True) as db:
            remove_session_bindings(db)
            db.execute("UPDATE runtime_format SET version = 5")
        old = self.history()
        self.request("workspace", "cleanup", task, code=8)
        self.assertEqual(self.history(), old)
        self.request("status", task)
        self.runtime = Runtime(self.runtime.directory)
        self.store = self.runtime.store
        self.assertIsNone(self.store.get(task)["session"])
        plan = self.preview(task)
        baseline = self.store.get(task)["cursor"]["sequence"]
        binding = self.store.bind_session(task, expected_version=self.store.get(task)["state_version"], idempotency_key="bind")
        self.apply(task, plan, code=11)
        removed = self.apply(task)
        self.assertEqual(removed["state"], "removed")
        self.assertFalse(path.exists())
        self.assert_history_retained(old)
        self.assertEqual(self.store.bind_session(task, expected_version=binding["snapshot"]["state_version"] - 1,
                                                 idempotency_key="bind"), binding)
        assert_session_history(self, self.store, task, after=baseline)

    def test_overlapping_cleanup_clients_require_a_fresh_plan_for_the_second_workspace(self):
        first, first_path = self.execute()
        second, second_path = self.execute(key="second")
        plans = self.preview(first), self.preview(second)
        child, proof, gate, _, effects = self.worker("intent", first, plans[0])
        self.proof(proof, child)
        self.apply(second, plans[1], code=11)
        self.assertNotIn("cleanup", self.store.get(second)["workspace"])
        self.assertTrue(first_path.is_dir() and second_path.is_dir())
        gate.touch()
        out, err = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 0, err)
        self.assertEqual(json.loads(out)["result"]["cleanup_apply"]["state"], "removed")
        self.apply(second, plans[1], code=11)
        self.apply(second)
        self.assertFalse(first_path.exists() or second_path.exists())
        self.assertEqual(effects.read_text().splitlines(), ["worktree unlock", "worktree remove", "update-ref --no-deref"])
        for task in (first, second):
            assert_session_history(self, self.store, task)
