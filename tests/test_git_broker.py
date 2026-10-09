"""Portable broker fault tests; real system Git is covered by test_workspaces."""

import os
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from harness_state import Conflict, StorageError
from harness_runtime.broker import CounterBroker, WorkspaceGitBroker
from harness_runtime.control import Runtime, owner_lock
from harness_runtime.git_workspace import Git, workspace_request
from harness_runtime.processes import ProcessLaunchFailed, ProcessOwner, ProcessStopped
from harness_runtime.store import TaskStore, fixture_config
from harness_runtime.supervisor import supervise


@unittest.skipUnless(sys.platform in ("linux", "darwin"), "POSIX Git broker")
class GitBrokerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-git-broker-")
        self.runtime = Runtime(self.temp.name)
        self.store = self.runtime.store
        self.store.configure_queue(1)
        record = self.store.submit(fixture_config(steps=1), idempotency_key="git",
                                   workspace_request=workspace_request(self.temp.name))["snapshot"]
        self.task = record["task_id"]
        self.lock = owner_lock(self.runtime.directory, record["run_id"])
        self.lease = self.lock.__enter__()
        self.store.claim(self.task, "git-owner", os.getpid())
        self.owner = ProcessOwner(self.store, self.task, "git-owner", lambda: False, lease=self.lease)
        self.broker = WorkspaceGitBroker(self.owner, self.lease)
        self.children = []

    def tearDown(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=10)
        if self.lock is not None:
            self.lock.__exit__(None, None, None)
        self.temp.cleanup()

    def release_lock(self):
        self.lock.__exit__(None, None, None)
        self.lock = None

    def change_generation(self):
        with self.store.database._transaction(write=True) as db:
            db.execute("UPDATE runtime_tasks SET owner_generation = 2 WHERE task_id = ?", (self.task,))

    def capture_spawn(self):
        popen = subprocess.Popen

        def spawn(*args, **kwargs):
            child = popen(*args, **kwargs)
            self.children.append(child)
            return child
        return patch("harness_runtime.broker.subprocess.Popen", side_effect=spawn)

    def run_command(self, script="pass", *, broker=None, timeout=5, output_limit=1024):
        # Deterministic stand-in for a command supplied by the trusted Git adapter.
        return (broker or self.broker).run_git(
            [sys.executable, "-I", "-c", script], cwd=self.runtime.directory,
            env={"PATH": os.defpath, "BROKER_TEST": "bounded"},
            timeout=timeout, output_limit=output_limit)

    def test_retains_handle_and_identity_with_separate_bounded_streams(self):
        observations = []
        update = self.store.process_update

        def inspect(task, owner, resource_id, state, **fields):
            if state == "running":
                descriptor = self.broker.describe()
                resource = TaskStore(self.runtime.directory / "state.sqlite3").get(self.task)["process_resources"][0]
                self.assertEqual(resource["state"], "launching")
                self.assertIsNone(resource["pid"])
                self.assertEqual(resource["purpose"], "workspace_git")
                self.assertEqual(descriptor["resource_id"], resource_id)
                self.assertEqual(descriptor["run_id"], resource["run_id"])
                self.assertEqual(descriptor["owner_generation"], 1)
                self.assertTrue(descriptor["handle_retained"])
                self.assertEqual(descriptor["recovery_class"], "retained_by_owner")
                self.assertEqual(descriptor["owner_loss"], "not_recoverable")
                observations.append(descriptor)
            return update(task, owner, resource_id, state, **fields)

        script = "import os,sys; print(os.environ.get('BROKER_TEST')); print('error',file=sys.stderr)"
        with self.capture_spawn(), patch.object(self.store, "process_update", side_effect=inspect):
            result = self.run_command(script)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"bounded\n", b"error\n"))
        resource = self.store.get(self.task)["process_resources"][0]
        self.assertEqual(resource["state"], "exited")
        self.assertEqual(resource["resource_id"], observations[0]["resource_id"])
        with patch("harness_runtime.broker.signal_child") as send:
            with self.assertRaises(Conflict):
                self.broker.signal(resource["resource_id"], signal.SIGTERM)
            send.assert_not_called()
        with self.assertRaises(Conflict), patch("harness_runtime.broker.subprocess.Popen") as spawn:
            self.run_command()
        spawn.assert_not_called()

    def test_each_command_has_its_own_resource_in_the_original_generation(self):
        self.run_command()
        second = WorkspaceGitBroker(self.owner, self.lease)
        self.run_command(broker=second)
        resources = self.store.get(self.task)["process_resources"]
        self.assertEqual(len({r["resource_id"] for r in resources}), 2)
        self.assertTrue(all(r["state"] == "exited" and r["owner_generation"] == 1 for r in resources))
        self.assertEqual(self.store.queue_status()["occupied"], 1)

    def test_new_command_and_counter_cannot_refresh_a_stale_owner(self):
        self.run_command()
        self.change_generation()
        with patch("harness_runtime.broker.subprocess.Popen") as spawn:
            for broker_class in (WorkspaceGitBroker, CounterBroker):
                with self.subTest(broker=broker_class), self.assertRaises(Conflict):
                    broker_class(self.owner, self.lease)
            spawn.assert_not_called()
        self.assertEqual(len(self.store.get(self.task)["process_resources"]), 1)
        self.assertEqual(self.store.queue_status()["occupied"], 1)

    def test_supervisor_preserves_claim_generation_before_constructing_owner(self):
        for use_workspace in (False, True):
            with self.subTest(workspace=use_workspace), tempfile.TemporaryDirectory() as directory:
                runtime = Runtime(directory)
                runtime.store.configure_queue(1)
                request = workspace_request(directory) if use_workspace else None
                task = runtime.store.submit(fixture_config(), idempotency_key="claim-race",
                                             workspace_request=request)["snapshot"]["task_id"]
                claim = runtime.store.claim

                def change_after_claim(*args):
                    record = claim(*args)
                    with runtime.store.database._transaction(write=True) as db:
                        db.execute("UPDATE runtime_tasks SET owner_generation = 2 WHERE task_id = ?", (task,))
                    return record

                with patch.object(runtime.store, "claim", side_effect=change_after_claim):
                    with patch("harness_runtime.broker.subprocess.Popen") as spawn:
                        with self.assertRaises(Conflict):
                            supervise(runtime, task)
                        spawn.assert_not_called()
                # The stale supervisor must not interrupt the changed claim.
                # Read directly: status() will legitimately reconcile after unlock.
                self.assertEqual(runtime.store.get(task)["run_state"], "starting")
                snapshot = runtime.status(task)
                self.assertEqual(snapshot["run_state"], "interrupted")
                self.assertEqual(snapshot["process_resources"], [])
                self.assertEqual(runtime.store.queue_status()["occupied"], 1)

    def test_missing_foreign_and_expired_leases_cannot_launch(self):
        other = self.store.submit(fixture_config(), idempotency_key="other")["snapshot"]
        with owner_lock(self.runtime.directory, other["run_id"]) as foreign:
            for lease in (None, foreign):
                with self.subTest(lease=lease), self.assertRaises(Conflict):
                    WorkspaceGitBroker(self.owner, lease)
        self.release_lock()
        with patch("harness_runtime.broker.subprocess.Popen") as spawn:
            with self.assertRaises(Conflict):
                self.run_command()
            spawn.assert_not_called()
        self.assertEqual(self.store.get(self.task)["process_resources"], [])

    def test_generation_race_at_admission_starts_nothing(self):
        admit = self.store.process_admit

        def change_then_admit(*args, **kwargs):
            self.change_generation()
            return admit(*args, **kwargs)

        with patch.object(self.store, "process_admit", side_effect=change_then_admit):
            with patch("harness_runtime.broker.subprocess.Popen") as spawn:
                with self.assertRaises(Conflict):
                    self.run_command()
                spawn.assert_not_called()
        self.assertEqual(self.store.get(self.task)["process_resources"], [])

    def test_cancellation_after_admission_prevents_spawn(self):
        admit = self.store.process_admit

        def cancel_after_admit(*args, **kwargs):
            resource_id = admit(*args, **kwargs)
            self.store.cancel(self.task, idempotency_key="stop")
            return resource_id

        with patch.object(self.store, "process_admit", side_effect=cancel_after_admit):
            with patch("harness_runtime.broker.subprocess.Popen") as spawn:
                with self.assertRaises(ProcessStopped) as stopped:
                    self.run_command()
                spawn.assert_not_called()
        self.assertTrue(stopped.exception.confirmed)
        self.assertEqual(self.store.get(self.task)["process_resources"][0]["state"], "not_started")
        self.store.cancel_preparation(self.task, self.owner.owner, expected_generation=1)
        self.assertEqual(self.store.queue_status()["occupied"], 0)

    def test_spawn_failure_is_definite_and_attempt_cannot_repeat(self):
        with patch("harness_runtime.broker.subprocess.Popen", side_effect=OSError("spawn fault")) as spawn:
            with self.assertRaises(ProcessLaunchFailed):
                self.run_command()
            with self.assertRaises(Conflict):
                self.run_command()
            self.assertEqual(spawn.call_count, 1)
        self.assertEqual(self.store.get(self.task)["process_resources"][0]["state"], "not_started")

    def test_failed_launch_record_cleans_real_handle_and_retains_capacity(self):
        with self.capture_spawn(), patch.object(self.store, "process_update", side_effect=StorageError("write fault")):
            with self.assertRaises(StorageError):
                self.run_command("import time; time.sleep(30)")
        self.assertIsNotNone(self.children[0].poll())
        self.release_lock()
        snapshot = self.runtime.status(self.task)
        self.assertEqual(snapshot["run_state"], "interrupted")
        self.assertEqual(snapshot["process_resources"][0]["state"], "unknown")
        self.assertEqual(self.store.queue_status()["occupied"], 1)
        self.assertIsNone(self.runtime.launch(self.task))

    def test_generation_race_at_exit_cannot_commit_completion(self):
        update = self.store.process_update

        def change_then_exit(*args, **kwargs):
            if args[3] == "exited":
                self.change_generation()
            return update(*args, **kwargs)

        with self.capture_spawn(), patch.object(self.store, "process_update", side_effect=change_then_exit):
            with self.assertRaises(Conflict):
                self.run_command()
        self.assertIsNotNone(self.children[0].poll())
        self.release_lock()
        self.assertEqual(self.runtime.status(self.task)["process_resources"][0]["state"], "unknown")
        self.assertEqual(self.store.queue_status()["occupied"], 1)

    def test_owner_loss_cleans_only_retained_handle_without_recovery(self):
        update = self.store.process_update

        def lose_owner(*args, **kwargs):
            update(*args, **kwargs)
            if args[3] == "running":
                self.store.interrupt(self.task)
                with patch("harness_runtime.broker.signal_child") as send:
                    with self.assertRaises(Conflict):
                        self.broker.signal(args[2], signal.SIGTERM)
                    send.assert_not_called()

        with self.capture_spawn(), patch.object(self.store, "process_update", side_effect=lose_owner):
            with self.assertRaises(Conflict):
                self.run_command("import time; time.sleep(30)")
        self.assertIsNotNone(self.children[0].poll())
        self.assertEqual(self.store.get(self.task)["process_resources"][0]["state"], "unknown")
        self.assertEqual(self.store.queue_status()["occupied"], 1)
        self.assertIsNone(self.runtime.launch(self.task))

    def test_output_and_deadline_bounds_stop_owned_commands(self):
        for script, timeout, reason in (
            ("print('x' * 2048)", 5, "process_output_limit_exceeded"),
            ("import time; time.sleep(30)", 0.02, "process_deadline_exceeded"),
        ):
            with self.subTest(reason=reason), self.capture_spawn():
                broker = WorkspaceGitBroker(self.owner, self.lease)
                with self.assertRaises(ProcessStopped) as stopped:
                    self.run_command(script, broker=broker, timeout=timeout)
                self.assertTrue(stopped.exception.confirmed)
                self.assertEqual(stopped.exception.reason, reason)
                self.assertIsNotNone(self.children[-1].poll())

    def test_workspace_intent_and_failure_reject_stale_generation(self):
        # Test the transaction fences independently of system Git availability.
        self.change_generation()
        before = self.store.get(self.task)
        writes = (
            lambda: self.store.workspace_preparing(self.task, self.owner.owner, {}, expected_generation=1),
            lambda: self.store.workspace_failed(self.task, self.owner.owner, "fault", "fault", expected_generation=1),
            lambda: self.store.workspace_failed(self.task, self.owner.owner, "fault", "fault",
                                                 uncertain=True, expected_generation=1),
        )
        for write in writes:
            with self.assertRaises(Conflict):
                write()
            self.assertEqual(self.store.get(self.task), before)
        self.assertEqual(self.store.queue_status()["occupied"], 1)

    def test_workspace_ready_rejects_stale_generation(self):
        self.store.workspace_preparing(self.task, self.owner.owner, {}, expected_generation=1)
        self.change_generation()
        before = self.store.get(self.task)
        with self.assertRaises(Conflict):
            self.store.workspace_ready(self.task, self.owner.owner, {}, expected_generation=1)
        self.assertEqual(self.store.get(self.task), before)

    def test_cancel_preparation_cannot_release_capacity_from_stale_generation(self):
        self.store.cancel(self.task, idempotency_key="cancel")
        self.change_generation()
        before = self.store.get(self.task)
        with self.assertRaises(Conflict):
            self.store.cancel_preparation(self.task, self.owner.owner, expected_generation=1)
        self.assertEqual(self.store.get(self.task), before)
        self.assertEqual(self.store.queue_status()["occupied"], 1)

    def test_git_adapter_uses_broker_and_sanitized_environment_for_every_command(self):
        brokers, commands = [], []
        run_git = WorkspaceGitBroker.run_git

        def fixture_command(broker, argv, **kwargs):
            brokers.append(broker)
            commands.append((argv, kwargs))
            script = "import os; print('git version 2.40.0' if os.environ.get('GIT_CONFIG_NOSYSTEM') == '1' else 'unsafe')"
            return run_git(broker, [sys.executable, "-I", "-c", script], **kwargs)

        with patch.object(WorkspaceGitBroker, "run_git", autospec=True, side_effect=fixture_command):
            with patch("harness_runtime.git_workspace.shutil.which", return_value="/usr/bin/git"):
                git = Git(self.owner)
                git.run(self.runtime.directory, "status", "--porcelain=v1")
                self.release_lock()
                with self.assertRaises(Conflict), patch("harness_runtime.broker.subprocess.Popen") as spawn:
                    git.run(self.runtime.directory, "status")
                spawn.assert_not_called()
        self.assertEqual(len(brokers), 2)
        self.assertIsNot(brokers[0], brokers[1])
        self.assertEqual(len(self.store.get(self.task)["process_resources"]), 2)
        for argv, options in commands:
            self.assertEqual(argv[0], "/usr/bin/git")
            self.assertIn("core.hooksPath=" + os.devnull, argv)
            self.assertEqual(options["env"]["GIT_ALLOW_PROTOCOL"], "")
            self.assertEqual(options["output_limit"], 2 * 1024 * 1024)
            self.assertEqual(options["timeout"], 30)


if __name__ == "__main__":
    unittest.main()
