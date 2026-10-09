"""Declared diagnostic recovery contract across real process-crash boundaries."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from session_assertions import assert_session_history
from legacy_runtime import remove_session_bindings

from harness_state import Conflict
from harness_runtime.broker import CounterBroker, WorkspaceGitBroker
from harness_runtime.control import Runtime, child_environment, owner_lock
from harness_runtime.git_workspace import Git, workspace_request
from harness_runtime.linux_scope import LinuxScope
from harness_runtime.processes import ProcessOwner
from harness_runtime.service import QueueService
from harness_runtime.store import ACTIVE, fixture_config
from harness_runtime.supervisor import supervise


@unittest.skipUnless(sys.platform in ("linux", "darwin"), "POSIX diagnostic runtime")
class OwnerLossTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-owner-loss-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.serial = 0
        self.repository = None

    def source_repository(self):
        if self.repository is None:
            self.repository = self.root / "source repo"
            self.repository.mkdir()
            git = Git()
            git.run(self.repository, "init", "-q")
            (self.repository / "base.txt").write_text("retained source\n")
            git.run(self.repository, "add", "base.txt")
            git.run(self.repository, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "-c", "commit.gpgSign=false", "commit", "-qm", "initial")
        return self.repository

    @staticmethod
    def evidence(runtime, task):
        return (runtime.store.get(task), runtime.store.events_after(task,
                {"stream": "task_control", "task_id": task, "sequence": 0}, limit=1000),
                runtime.store.output_after(task, {"stream": "fixture_output", "task_id": task, "offset": 0}))

    def crash(self, kind, scope, checkpoint, phase, *, legacy=False):
        self.serial += 1
        runtime = Runtime(self.root / str(self.serial))
        runtime.store.configure_queue(1)
        config = fixture_config(steps=2, interval_ms=1)
        request = dict(idempotency_key="original", process_scope=scope,
                       workspace_request=workspace_request(str(self.source_repository())) if kind == "git" else None)
        receipt = runtime.store.submit(config, **request)
        task = receipt["snapshot"]["task_id"]
        after = 0
        if legacy:
            with runtime.store.database._transaction(write=True) as db:
                remove_session_bindings(db)
                db.execute("UPDATE runtime_format SET version = 5")
            runtime = Runtime(runtime.directory)
            receipt = runtime.store.submit(config, **request)
            before_binding = runtime.store.get(task)
            after = before_binding["cursor"]["sequence"]
            runtime.store.bind_session(task, expected_version=before_binding["state_version"],
                                       idempotency_key="bind")
        session = runtime.store.get(task)["session"]["session_id"]
        proof_path = runtime.directory / "crash.json"
        worker = subprocess.run([sys.executable, str(Path(__file__).with_name("owner_loss_worker.py")),
                                 str(runtime.directory), task, checkpoint, phase, str(proof_path)],
                                env=child_environment(), stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(worker.returncode, 77, worker.stderr.decode())
        self.assertEqual(worker.stderr, b"")
        proof = json.loads(proof_path.read_text())
        before = self.evidence(runtime, task)
        self.assertEqual(before[0], proof["before" if phase == "before" else "candidate"])
        self.assertEqual(proof["checkpoint"], checkpoint)
        self.assertEqual(proof["phase"], phase)
        self.assertEqual(len({p["resource_id"] for p in proof["launched"]}), len(proof["launched"]))
        for process in proof["launched"]:
            resource = next(r for r in before[0]["process_resources"] if r["resource_id"] == process["resource_id"])
            self.assertEqual(resource["purpose"], process["purpose"])
            self.assertIn(resource["pid"], (None, process["pid"]))
        self.assert_boundary(before[0], proof, kind, checkpoint, phase)
        self.assertEqual(before[0]["session"]["session_id"], session)
        assert_session_history(self, runtime.store, task, after=after)
        self.assert_recovery(runtime, task, before, receipt, config, request)
        self.assertEqual(runtime.store.get(task)["session"]["session_id"], session)
        assert_session_history(self, runtime.store, task, after=after)

    def assert_boundary(self, snapshot, proof, kind, checkpoint, phase):
        after = phase == "after"
        resources = snapshot["process_resources"]
        if checkpoint == "run.starting":
            self.assertEqual(snapshot["run_state"], "starting" if after else "queued")
            self.assertEqual(resources, [])
            self.assertEqual(proof["launched"], [])
        elif checkpoint == "process.admitted":
            self.assertEqual(len(resources), 1 if after else 0)
            if resources:
                self.assertEqual(resources[0]["state"], "launching")
            self.assertEqual(proof["launched"], [])
        elif checkpoint in ("spawned", "process.running"):
            self.assertEqual(len(resources), 1)
            self.assertEqual(len(proof["launched"]), 1)
            recorded = checkpoint == "process.running" and after
            self.assertEqual(resources[0]["state"], "running" if recorded else "launching")
            self.assertEqual(resources[0]["pid"], proof["launched"][0]["pid"] if recorded else None)
        elif checkpoint == "run.started":
            self.assertEqual(snapshot["run_state"], "running" if after else "starting")
            self.assertEqual(snapshot["process_pid"], resources[-1]["pid"] if after else None)
        elif checkpoint == "process.exited":
            self.assertEqual(resources[0]["state"], "exited" if after else "running")
            self.assertEqual(resources[0]["exit_code"], 0 if after else None)
            self.assertEqual(snapshot["run_state"], "starting" if kind == "git" else "running")
        elif checkpoint in ("workspace.preparing", "workspace.ready"):
            previous, committed = (("requested", "preparing") if checkpoint == "workspace.preparing" else
                                   ("preparing", "ready"))
            self.assertEqual(snapshot["workspace"]["state"], committed if after else previous)
            self.assertIsNone(snapshot["process_pid"])
            if checkpoint == "workspace.ready":
                self.assertTrue(Path(snapshot["workspace"]["plan"]["path"]).is_dir())
        elif checkpoint == "execution_scope.empty":
            self.assertEqual(snapshot["execution_scope"]["state"], "empty" if after else "active")
            self.assertTrue(resources)
            self.assertTrue(all(r["state"] == "exited" for r in resources))
        elif checkpoint == "run.finished":
            self.assertEqual(snapshot["run_state"], "finished" if after else "running")
            self.assertTrue(all(r["state"] == "exited" for r in resources))
        elif checkpoint == "run.interrupted":
            self.assertEqual(snapshot["run_state"], "interrupted" if after else "starting")
        else:
            self.fail("Unknown crash checkpoint")

    def assert_recovery(self, runtime, task, before, receipt, config, request):
        store = runtime.store
        original = before[0]
        workspace = original["workspace"]
        retained = (Path(workspace["plan"]["path"]) if workspace and workspace["plan"] and
                    Path(workspace["plan"]["path"]).exists() else None)
        expected_state = "interrupted" if original["run_state"] in ACTIVE else original["run_state"]
        with patch("harness_runtime.control.subprocess.Popen") as spawn, \
                patch("os.kill") as kill, patch("os.killpg") as killpg:
            reopened = Runtime(runtime.directory)
            snapshot = reopened.status(task)
            self.assertEqual(snapshot["run_state"], expected_state)
            for key in ("task_id", "run_id", "launch_id", "owner_token", "owner_generation", "output", "process_pid"):
                self.assertEqual(snapshot[key], original[key])
            if workspace is not None:
                if original["run_state"] in ACTIVE and workspace["state"] == "preparing":
                    self.assertEqual(snapshot["workspace"]["state"], "interrupted")
                    self.assertEqual(snapshot["workspace"]["error_code"], "supervisor_owner_lost")
                    for key in ("workspace_id", "request", "plan", "identity"):
                        self.assertEqual(snapshot["workspace"][key], workspace[key])
                else:
                    self.assertEqual(snapshot["workspace"], workspace)
            for prior, current in zip(original["process_resources"], snapshot["process_resources"]):
                if prior["state"] in ("exited", "not_started", "unknown"):
                    self.assertEqual(current, prior)
                else:
                    self.assertEqual(current["state"], "unknown")
                    for key in ("resource_id", "run_id", "owner_token", "owner_generation", "pid", "command_digest"):
                        self.assertEqual(current[key], prior[key])
            self.assertEqual(len(snapshot["process_resources"]), len(original["process_resources"]))
            prior_scope = original["execution_scope"]["state"]
            self.assertEqual(snapshot["execution_scope"]["state"],
                             "unknown" if expected_state == "interrupted" and prior_scope in ("pending", "active")
                             else prior_scope)
            stable = self.evidence(reopened, task)
            self.assertEqual(stable[2], before[2])
            self.assertEqual(stable[1]["events"][:len(before[1]["events"])], before[1]["events"])
            self.assertEqual([e["sequence"] for e in stable[1]["events"]],
                             list(range(1, len(stable[1]["events"]) + 1)))
            self.assertEqual(sum(e["type"] == "run.interrupted" for e in stable[1]["events"]),
                             1 if expected_state == "interrupted" else 0)
            self.assertEqual(reopened.status(task), snapshot)
            self.assertEqual(store.submit(config, **request), receipt)
            if expected_state != "queued":
                self.assertIsNone(reopened.launch(task))
                cancelled = store.cancel(task, idempotency_key="cancel")
                self.assertEqual(store.cancel(task, idempotency_key="cancel"), cancelled)
                self.assertEqual(self.evidence(reopened, task), stable)
            if expected_state == "interrupted":
                with owner_lock(runtime.directory, snapshot["run_id"]) as lease:
                    self.assertTrue(lease)
                    self.assertIsNone(store.claim(task, "replacement", os.getpid()))
                    owner = ProcessOwner(store, task, snapshot["owner_token"], lambda: False,
                                         lease=lease, generation=snapshot["owner_generation"])
                    for broker_class in (CounterBroker, WorkspaceGitBroker):
                        with self.assertRaises(Conflict):
                            broker_class(owner, lease)
                    if snapshot["execution_scope"]["mode"] == "linux_subreaper":
                        with self.assertRaises(Conflict):
                            LinuxScope(owner, dedicated_worker=True)
                queued = store.submit(fixture_config(steps=1, interval_ms=1),
                                      idempotency_key="next")["snapshot"]["task_id"]
                supervise(reopened, queued)
                QueueService(reopened).tick()
                self.assertEqual(store.get(queued)["run_state"], "queued")
                self.assertEqual(store.get(queued)["process_resources"], [])
                self.assertEqual(store.queue_status()["occupied"], 1)
                self.assertEqual(store.queue_status()["available"], 0)
                self.assertEqual(self.evidence(reopened, task), stable)
            spawn.assert_not_called()
            kill.assert_not_called()
            killpg.assert_not_called()
        if retained is not None:
            self.assertEqual((retained / "base.txt").read_text(), "retained source\n")
        if self.repository is not None:
            self.assertEqual((self.repository / "base.txt").read_text(), "retained source\n")
        if expected_state in ("queued", "finished"):
            self.assertEqual(store.queue_status()["occupied"], 0)
            self.assertEqual(store.queue_status()["available"], 1)
            # An uncommitted claim can safely retry. A committed completion
            # allows a distinct task; neither case replays an uncertain launch.
            next_task = (task if expected_state == "queued" else
                         store.submit(fixture_config(steps=1, interval_ms=1),
                                      idempotency_key="next")["snapshot"]["task_id"])
            # A Linux scope must run in its dedicated worker even when retrying
            # an uncommitted claim; use the same entry point as normal dispatch.
            completed = subprocess.run([sys.executable, "-m", "harness_runtime.supervisor",
                                        "--state-dir", str(runtime.directory), "--task-id", next_task],
                                       env=child_environment(), stdout=subprocess.DEVNULL,
                                       stderr=subprocess.PIPE, timeout=60)
            self.assertEqual(completed.returncode, 0, completed.stderr.decode())
            self.assertEqual(completed.stderr, b"")
            self.assertEqual(store.get(next_task)["run_state"], "finished")
            events = self.evidence(runtime, task)[1]["events"]
            self.assertEqual(sum(e["type"] == "run.starting" for e in events), 1)
            self.assertEqual(store.submit(config, **request), receipt)
            if expected_state == "finished":
                self.assertEqual(self.evidence(runtime, task), before)

    def matrix(self, kind, scope, *, legacy=False):
        checkpoints = ["run.starting", "process.admitted", "process.running", "run.started",
                       "process.exited", "run.interrupted", "run.finished"]
        if kind == "git":
            checkpoints += ["workspace.preparing", "workspace.ready"]
        if scope == "linux_subreaper":
            checkpoints.append("execution_scope.empty")
        for checkpoint in checkpoints:
            for phase in ("before", "after"):
                with self.subTest(kind=kind, scope=scope, checkpoint=checkpoint, phase=phase):
                    self.crash(kind, scope, checkpoint, phase, legacy=legacy)
        with self.subTest(kind=kind, scope=scope, checkpoint="spawned"):
            self.crash(kind, scope, "spawned", "after", legacy=legacy)

    def test_counter_crash_boundaries(self):
        self.matrix("counter", "direct_child")

    def test_git_crash_boundaries(self):
        self.matrix("git", "direct_child")

    def test_legacy_counter_session_crash_boundaries(self):
        self.matrix("counter", "direct_child", legacy=True)

    def test_legacy_git_session_crash_boundaries(self):
        self.matrix("git", "direct_child", legacy=True)

    @unittest.skipUnless(sys.platform == "linux", "Linux process scope")
    def test_linux_counter_crash_boundaries(self):
        self.matrix("counter", "linux_subreaper")

    @unittest.skipUnless(sys.platform == "linux", "Linux process scope")
    def test_linux_git_crash_boundaries(self):
        self.matrix("git", "linux_subreaper")

    @unittest.skipUnless(sys.platform == "linux", "Linux process scope")
    def test_legacy_linux_counter_session_crash_boundaries(self):
        self.matrix("counter", "linux_subreaper", legacy=True)

    @unittest.skipUnless(sys.platform == "linux", "Linux process scope")
    def test_legacy_linux_git_session_crash_boundaries(self):
        self.matrix("git", "linux_subreaper", legacy=True)


if __name__ == "__main__":
    unittest.main()
