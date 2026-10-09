"""Real fork/lock lifetime regressions for the trusted diagnostic runtime."""

import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from harness_state import Conflict
from harness_runtime.broker import CounterBroker, WorkspaceGitBroker
from harness_runtime.control import Runtime, child_environment, owner_lock, service_lock
from harness_runtime.processes import ProcessOwner
from harness_runtime.service import QueueService, service_status
from harness_runtime.store import fixture_config


@unittest.skipUnless(sys.platform in ("linux", "darwin"), "POSIX fork and flock ownership")
class ControlLockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-control-locks-")
        self.addCleanup(self.temp.cleanup)
        self.children = set()
        self.addCleanup(self.reap_children)
        self.serial = 0

    def runtime(self):
        self.serial += 1
        runtime = Runtime(Path(self.temp.name) / str(self.serial))
        runtime.store.configure_queue(1)
        receipt = runtime.store.submit(fixture_config(steps=2, interval_ms=10), idempotency_key="run")
        return runtime, receipt

    def fork(self, action):
        pid = os.fork()
        if pid == 0:
            try:
                action()
            except BaseException:
                os._exit(91)
            os._exit(0)
        self.children.add(pid)
        return pid

    def wait_child(self, pid):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            waited, status = os.waitpid(pid, os.WNOHANG)
            if waited:
                self.children.remove(pid)
                return os.waitstatus_to_exitcode(status)
            time.sleep(0.005)
        self.fail("Owned test child did not exit before its deadline")

    def reap_children(self):
        # These are this test's unreaped fork children, never PIDs from storage.
        for pid in self.children:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)

    @staticmethod
    def exit_context(context, exceptional):
        if exceptional:
            error = RuntimeError("injected child unwind")
            context.__exit__(RuntimeError, error, None)
        else:
            context.__exit__(None, None, None)

    def test_child_unwind_preserves_live_counter_and_git_broker_ownership(self):
        for broker_class in (CounterBroker, WorkspaceGitBroker):
            for exceptional in (False, True):
                with self.subTest(broker=broker_class.__name__, exceptional=exceptional):
                    runtime, receipt = self.runtime()
                    task = receipt["snapshot"]["task_id"]
                    run = receipt["snapshot"]["run_id"]
                    context = owner_lock(runtime.directory, run)
                    with context as lease:
                        claim = runtime.store.claim(task, "original-owner", os.getpid())
                        owner = ProcessOwner(runtime.store, task, "original-owner", lambda: False,
                                             lease=lease, generation=claim["owner_generation"])
                        broker = broker_class(owner, lease)
                        update = runtime.store.process_update
                        observations = []

                        def inspect_running(*args, **kwargs):
                            result = update(*args, **kwargs)
                            if args[3] != "running":
                                return result
                            descriptor = broker.describe()

                            def child_exit():
                                self.assertFalse(lease.active)
                                with self.assertRaises(Conflict):
                                    broker.describe()
                                self.exit_context(context, exceptional)

                            self.assertEqual(self.wait_child(self.fork(child_exit)), 0)
                            self.assertTrue(lease.active)
                            before = runtime.store.get(task)
                            reopened = Runtime(runtime.directory)
                            self.assertEqual(reopened.status(task), before)
                            self.assertEqual(broker.describe(), descriptor)
                            self.assertTrue(descriptor["handle_retained"])
                            self.assertEqual(reopened.store.queue_status()["occupied"], 1)
                            with owner_lock(runtime.directory, run) as contender:
                                self.assertIsNone(contender)
                            observations.append(descriptor)
                            return result

                        with patch.object(runtime.store, "process_update", side_effect=inspect_running):
                            if broker_class is CounterBroker:
                                result = broker.run_counter(runtime.directory)
                            else:
                                result = broker.run_git([sys.executable, "-I", "-c", "print('git fixture')"],
                                                        cwd=runtime.directory, env=child_environment(),
                                                        timeout=5, output_limit=1024)
                        final = runtime.store.finish(task, owner.owner, result.returncode,
                                                     expected_generation=owner.generation)
                        self.assertEqual(final["run_state"], "finished")
                        self.assertEqual(len(observations), 1)
                        self.assertEqual(final["process_resources"][0]["resource_id"],
                                         observations[0]["resource_id"])
                        self.assertEqual(final["process_resources"][0]["state"], "exited")
                        self.assertEqual(runtime.store.queue_status()["occupied"], 0)
                    self.assertFalse(lease.active)
                    with owner_lock(runtime.directory, run) as next_lease:
                        self.assertTrue(next_lease.active)

    def test_child_unwind_preserves_service_lock_and_status(self):
        for exceptional in (False, True):
            with self.subTest(exceptional=exceptional):
                runtime, _ = self.runtime()
                context = service_lock(runtime.directory)
                with context as acquired:
                    self.assertTrue(acquired)
                    inode = (runtime.directory / "queue-service.lock").stat().st_ino
                    child = self.fork(lambda: self.exit_context(context, exceptional))
                    self.assertEqual(self.wait_child(child), 0)
                    self.assertTrue(service_status(runtime)["lock_held"])
                    for _ in range(2):
                        with service_lock(runtime.directory) as contender:
                            self.assertFalse(contender)
                    self.assertEqual((runtime.directory / "queue-service.lock").stat().st_ino, inode)
                with service_lock(runtime.directory) as acquired:
                    self.assertTrue(acquired)

    def test_parent_release_is_effective_while_fork_copy_remains_open(self):
        for kind in ("run", "service"):
            with self.subTest(kind=kind):
                runtime, receipt = self.runtime()

                def new_context():
                    return (owner_lock(runtime.directory, receipt["snapshot"]["run_id"])
                            if kind == "run" else service_lock(runtime.directory))

                read_fd, write_fd = os.pipe()
                try:
                    context = new_context()
                    with context as acquired:
                        self.assertTrue(acquired)

                        def wait_and_exit():
                            os.close(write_fd)
                            os.read(read_fd, 1)
                            self.exit_context(context, False)
                            os.close(read_fd)

                        child = self.fork(wait_and_exit)
                    # The child still holds its inherited descriptor here.
                    with new_context() as replacement:
                        self.assertTrue(replacement)
                        os.write(write_fd, b"x")
                        self.assertEqual(self.wait_child(child), 0)
                        with new_context() as contender:
                            self.assertFalse(contender)
                finally:
                    os.close(read_fd)
                    os.close(write_fd)

    def test_actual_owner_crash_reconciles_once_without_replay_or_capacity_release(self):
        for purpose in ("fixture", "workspace_git"):
            with self.subTest(purpose=purpose):
                runtime, receipt = self.runtime()
                task = receipt["snapshot"]["task_id"]
                run = receipt["snapshot"]["run_id"]

                def crash_after_admission():
                    with owner_lock(runtime.directory, run) as lease:
                        self.assertTrue(lease)
                        runtime.store.claim(task, "lost-owner", os.getpid())
                        runtime.store.process_admit(task, "lost-owner", purpose, "a" * 64,
                                                    expected_generation=1)
                        os._exit(74)

                self.assertEqual(self.wait_child(self.fork(crash_after_admission)), 74)
                before = runtime.store.get(task)
                queued = runtime.store.submit(fixture_config(), idempotency_key="blocked")["snapshot"]["task_id"]
                reopened = Runtime(runtime.directory)
                with patch("harness_runtime.control.subprocess.Popen") as spawn, \
                        patch("harness_runtime.processes.os.killpg") as send:
                    snapshot = reopened.status(task)
                    self.assertEqual(reopened.status(task), snapshot)
                    self.assertIsNone(reopened.launch(task))
                    QueueService(reopened).tick()
                    self.assertEqual(reopened.store.submit(fixture_config(steps=2, interval_ms=10),
                                                           idempotency_key="run"), receipt)
                    reopened.store.cancel(task, idempotency_key="late-cancel")
                    self.assertIsNone(reopened.store.claim(task, "replacement", os.getpid()))
                    spawn.assert_not_called()
                    send.assert_not_called()
                self.assertEqual(snapshot["run_state"], "interrupted")
                self.assertEqual(snapshot["reason_code"], "supervisor_owner_lost")
                resource = snapshot["process_resources"][0]
                self.assertEqual(resource["resource_id"], before["process_resources"][0]["resource_id"])
                self.assertEqual(resource["state"], "unknown")
                self.assertIsNone(resource["pid"])
                self.assertEqual(reopened.store.queue_status()["available"], 0)
                self.assertEqual(reopened.store.get(queued)["run_state"], "queued")
                events = reopened.store.events_after(task, {"stream": "task_control", "task_id": task,
                                                           "sequence": 0})["events"]
                self.assertEqual([event["type"] for event in events].count("run.interrupted"), 1)


if __name__ == "__main__":
    unittest.main()
