import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from legacy_runtime import remove_session_bindings
from session_assertions import assert_session_history

import harness_runtime
import jsonschema

from harness_state import Conflict, IdempotencyConflict, InvalidSnapshot, StorageError
from harness_runtime.control import Runtime, child_environment
from harness_runtime.verification import verify
from harness_runtime.git_workspace import Git, GitInterrupted, Workspaces, workspace_request
from harness_runtime.store import RUNTIME_FORMAT, TaskStore, fixture_config
from harness_runtime.supervisor import supervise

# Positive Python-process completion allowance, separate from Git's own limit.
PROCESS_TIMEOUT = 60


@unittest.skipUnless(sys.platform in ("linux", "darwin") and shutil.which("git", path=os.defpath), "System Git and POSIX required")
class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-workspaces-")
        self.root = Path(self.temp.name).resolve()
        self.repository = self.root / "source repo"
        self.repository.mkdir()
        self.git = Git()
        self.git.run(self.repository, "init", "-q")
        self.git.run(self.repository, "config", "user.name", "Fixture User")
        self.git.run(self.repository, "config", "user.email", "fixture@example.invalid")
        (self.repository / "file.txt").write_text("base\n")
        self.commit("initial")
        self.base = self.git.commit(self.repository, "HEAD")
        self.runtime = Runtime(self.root / "state")
        self.store = self.runtime.store
        self.children = []

    def tearDown(self):
        for process in self.children:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=PROCESS_TIMEOUT)
        self.temp.cleanup()

    def commit(self, message):
        self.git.run(self.repository, "add", "--all")
        self.git.run(self.repository, "-c", "commit.gpgSign=false", "commit", "-qm", message)

    def submit(self, key="create", base=None, repository=None):
        return self.store.submit(fixture_config(steps=1, interval_ms=1), idempotency_key=key,
                                 workspace_request=workspace_request(str(repository or self.repository), base))

    def execute(self, **kwargs):
        receipt = self.submit(**kwargs)
        task = receipt["snapshot"]["task_id"]
        supervise(self.runtime, task)
        return self.store.get(task)

    def cli(self, *args):
        completed = subprocess.run([sys.executable, "-m", "harness_runtime", "--state-dir",
                                    str(self.runtime.directory), *args], env=child_environment(),
                                   capture_output=True, text=True, timeout=PROCESS_TIMEOUT)
        self.assertEqual(completed.stderr, "", completed.stderr)
        response = json.loads(completed.stdout)
        schema = json.loads(Path(harness_runtime.__file__).with_name("diagnostic-cli.v1.schema.json").read_text())
        jsonschema.Draft202012Validator(schema).validate(response)
        return completed.returncode, response

    def test_dirty_source_is_recorded_and_untouched(self):
        (self.repository / "file.txt").write_text("staged user edit\n")
        self.git.run(self.repository, "add", "file.txt")
        (self.repository / "file.txt").write_text("unstaged user edit\n")
        (self.repository / "untracked.txt").write_text("private user work\n")
        before_status = self.git.status(self.repository)
        before_index = (self.repository / ".git/index").read_bytes()
        snapshot = self.execute()
        self.assertEqual(snapshot["run_state"], "finished")
        workspace = snapshot["workspace"]
        self.assertEqual(workspace["state"], "ready")
        self.assertEqual(workspace["plan"]["base_revision"], self.base)
        self.assertEqual(base64.b64decode(workspace["plan"]["source_status_base64"]), before_status)
        path = Path(workspace["plan"]["path"])
        self.assertEqual((path / "file.txt").read_text(), "base\n")
        self.assertFalse((path / "untracked.txt").exists())
        self.assertEqual((self.repository / "file.txt").read_text(), "unstaged user edit\n")
        self.assertEqual((self.repository / ".git/index").read_bytes(), before_index)
        self.assertEqual(self.git.status(self.repository), before_status)
        self.assertTrue((Path(workspace["identity"]["git_dir"]) / "locked").exists())
        self.assertEqual(snapshot["acceptance_state"], "unaccepted")

    def test_two_tasks_have_distinct_branches_and_worktrees(self):
        first = self.submit(key="first")["snapshot"]["task_id"]
        second = self.submit(key="second")["snapshot"]["task_id"]
        for task in (first, second):
            self.children.append(self.runtime.launch(task))
        for process in self.children:
            self.assertEqual(process.wait(timeout=PROCESS_TIMEOUT), 0)
        workspaces = [self.store.get(task)["workspace"] for task in (first, second)]
        self.assertTrue(all(item["state"] == "ready" for item in workspaces))
        self.assertNotEqual(workspaces[0]["plan"]["path"], workspaces[1]["plan"]["path"])
        self.assertNotEqual(workspaces[0]["plan"]["branch"], workspaces[1]["plan"]["branch"])
        paths = [Path(item["plan"]["path"]) for item in workspaces]
        (paths[0] / "file.txt").write_text("first task\n")
        self.assertEqual((paths[1] / "file.txt").read_text(), "base\n")
        self.assertEqual((self.repository / "file.txt").read_text(), "base\n")

    def test_explicit_base_and_duplicate_request_do_not_follow_later_head(self):
        (self.repository / "file.txt").write_text("later\n")
        self.commit("later")
        receipt = self.submit(base=self.base)
        task = receipt["snapshot"]["task_id"]
        supervise(self.runtime, task)
        first = self.store.get(task)
        self.assertEqual(Path(first["workspace"]["plan"]["path"]).joinpath("file.txt").read_text(), "base\n")
        self.assertEqual(self.submit(base=self.base), receipt)
        self.assertIsNone(self.runtime.launch(task))
        with self.assertRaises(IdempotencyConflict):
            self.submit(base=self.git.commit(self.repository, "HEAD"))
        self.assertEqual(len(self.store.list_tasks()), 1)

    def test_duplicate_supervisors_create_one_workspace(self):
        task = self.submit()["snapshot"]["task_id"]
        for _ in range(3):
            self.children.append(subprocess.Popen(
                [sys.executable, "-m", "harness_runtime.supervisor", "--state-dir", str(self.runtime.directory),
                 "--task-id", task], env=child_environment(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        for process in self.children:
            process.wait(timeout=PROCESS_TIMEOUT)
        self.assertEqual(self.store.get(task)["run_state"], "finished")
        listing = self.git.run(self.repository, "worktree", "list", "--porcelain", "-z")
        self.assertEqual(listing.count(b"worktree "), 2)
        events = self.store.events_after(task, {"stream": "task_control", "task_id": task, "sequence": 0})["events"]
        self.assertEqual(sum(event["type"] == "workspace.preparing" for event in events), 1)

    def test_queued_cancellation_creates_no_workspace_or_branch(self):
        task = self.submit()["snapshot"]["task_id"]
        self.store.cancel(task, idempotency_key="cancel")
        supervise(self.runtime, task)
        self.assertEqual(self.store.get(task)["run_state"], "cancelled")
        self.assertFalse((self.runtime.directory / "workspaces").exists())
        self.assertEqual(self.git.run(self.repository, "for-each-ref", "refs/heads/maxcode/"), b"")

    def test_cancel_after_preparation_retains_workspace_without_starting_fixture(self):
        task = self.submit()["snapshot"]["task_id"]
        ready = self.store.workspace_ready

        def cancel_after_ready(*args, **kwargs):
            ready(*args, **kwargs)
            self.store.cancel(task, idempotency_key="cancel-before-fixture")

        with patch.object(self.store, "workspace_ready", side_effect=cancel_after_ready):
            supervise(self.runtime, task)
        snapshot = self.store.get(task)
        self.assertEqual(snapshot["run_state"], "cancelled")
        self.assertEqual(snapshot["workspace"]["state"], "ready")
        self.assertTrue(Path(snapshot["workspace"]["plan"]["path"]).exists())
        self.assertIsNone(snapshot["process_pid"])
        self.assertEqual(snapshot["output"]["observed_bytes"], 0)

    def slow_preparation(self, phase):
        task = self.submit(key=phase)["snapshot"]["task_id"]
        marker = self.root / (phase + "-ready")
        script = """
import sys
from harness_runtime.control import Runtime
from harness_runtime.supervisor import supervise
from harness_runtime import processes
runtime = Runtime(sys.argv[1])
popen = processes.subprocess.Popen
def delayed_git(argv, **kwargs):
    creation = 'worktree' in argv and 'add' in argv
    preflight = '--version' in argv
    if (sys.argv[4] == 'creation' and creation) or (sys.argv[4] == 'preflight' and preflight):
        wrapper = "import pathlib,subprocess,sys,time; subprocess.run(sys.argv[2:],check=True); pathlib.Path(sys.argv[1]).write_text('ready'); time.sleep(30)"
        return popen([sys.executable, '-I', '-c', wrapper, sys.argv[3], *argv], **kwargs)
    return popen(argv, **kwargs)
processes.subprocess.Popen = delayed_git
supervise(runtime, sys.argv[2])
"""
        process = subprocess.Popen([sys.executable, "-c", script, str(self.runtime.directory), task,
                                    str(marker), phase], env=child_environment(),
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.children.append(process)
        deadline = time.monotonic() + PROCESS_TIMEOUT
        while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.025)
        self.assertTrue(marker.exists(), self.store.get(task))
        self.assertEqual(self.store.get(task)["process_resources"][-1]["state"], "running")
        return task, process

    def test_cancellation_stops_git_preflight_before_workspace_intent(self):
        task, process = self.slow_preparation("preflight")
        self.store.cancel(task, idempotency_key="cancel-preflight")
        self.assertEqual(process.wait(timeout=PROCESS_TIMEOUT), 0)
        snapshot = self.store.get(task)
        self.assertEqual(snapshot["run_state"], "cancelled")
        self.assertIsNone(snapshot["workspace"]["plan"])
        self.assertEqual(snapshot["process_resources"][-1]["state"], "exited")
        self.assertEqual(snapshot["process_resources"][-1]["reason_code"], "cancellation_requested")
        self.assertIsNone(snapshot["process_pid"])
        self.assertFalse((self.runtime.directory / "workspaces").exists())

    def test_cancellation_during_creation_retains_effects_for_inspection(self):
        task, process = self.slow_preparation("creation")
        self.store.cancel(task, idempotency_key="cancel-creation")
        self.assertEqual(process.wait(timeout=PROCESS_TIMEOUT), 0)
        snapshot = self.store.get(task)
        self.assertEqual(snapshot["run_state"], "cancelled")
        self.assertEqual(snapshot["workspace"]["state"], "interrupted")
        self.assertTrue(Path(snapshot["workspace"]["plan"]["path"]).is_dir())
        self.assertIsNone(snapshot["process_pid"])
        self.assertTrue(all(r["state"] == "exited" for r in snapshot["process_resources"]))
        self.assertEqual(snapshot["process_resources"][-1]["reason_code"], "cancellation_requested")
        self.assertIsNone(self.runtime.launch(task))
        self.assertEqual((self.repository / "file.txt").read_text(), "base\n")

    def test_supervisor_shutdown_stops_git_and_keeps_run_interrupted(self):
        task, process = self.slow_preparation("creation")
        process.terminate()
        self.assertEqual(process.wait(timeout=PROCESS_TIMEOUT), 0)
        snapshot = self.runtime.status(task)
        self.assertEqual(snapshot["run_state"], "interrupted")
        self.assertEqual(snapshot["workspace"]["state"], "interrupted")
        self.assertEqual(snapshot["process_resources"][-1]["state"], "exited")
        self.assertEqual(snapshot["process_resources"][-1]["reason_code"], "supervisor_shutdown")
        self.assertIsNone(snapshot["process_pid"])
        self.assertTrue(Path(snapshot["workspace"]["plan"]["path"]).is_dir())

    def test_worktree_intent_commits_before_git_mutation(self):
        task = self.submit()["snapshot"]["task_id"]
        original = self.store._event

        def reject_preparation(db, task_id, kind, resource_id=None):
            if kind == "workspace.preparing":
                raise StorageError("injected intent commit failure")
            return original(db, task_id, kind, resource_id)

        with patch.object(self.store, "_event", side_effect=reject_preparation):
            supervise(self.runtime, task)
        snapshot = self.store.get(task)
        self.assertEqual(snapshot["run_state"], "failed")
        self.assertIsNone(snapshot["workspace"]["plan"])
        self.assertEqual(self.git.run(self.repository, "for-each-ref", "refs/heads/maxcode/"), b"")
        self.assertEqual(list((self.runtime.directory / "workspaces").iterdir()), [])

    def test_crash_after_git_creation_preserves_intent_and_never_replays(self):
        task = self.submit()["snapshot"]["task_id"]
        script = """
import os, sys
from harness_runtime.control import Runtime
from harness_runtime.supervisor import supervise
runtime = Runtime(sys.argv[1])
runtime.store.workspace_ready = lambda *args, **kwargs: os._exit(73)
supervise(runtime, sys.argv[2])
"""
        process = subprocess.Popen([sys.executable, "-c", script, str(self.runtime.directory), task],
                                   env=child_environment(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.children.append(process)
        self.assertEqual(process.wait(timeout=PROCESS_TIMEOUT), 73)
        self.assertEqual(self.store.get(task)["workspace"]["state"], "preparing")
        snapshot = self.runtime.status(task)
        self.assertEqual(snapshot["run_state"], "interrupted")
        self.assertEqual(snapshot["workspace"]["state"], "interrupted")
        self.assertTrue(Path(snapshot["workspace"]["plan"]["path"]).exists())
        self.assertIsNone(snapshot["process_pid"])
        self.assertIsNone(self.runtime.launch(task))
        with self.assertRaises(Conflict):
            Workspaces(self.runtime).inspect(task)

    def test_generation_race_before_workspace_intent_prevents_creation(self):
        self.store.configure_queue(1)
        task = self.submit()["snapshot"]["task_id"]
        preparing = self.store.workspace_preparing

        def change_then_prepare(*args, **kwargs):
            with self.store.database._transaction(write=True) as db:
                db.execute("UPDATE runtime_tasks SET owner_generation = 2 WHERE task_id = ?", (task,))
            return preparing(*args, **kwargs)

        with patch.object(self.store, "workspace_preparing", side_effect=change_then_prepare):
            with self.assertRaises(Conflict):
                supervise(self.runtime, task)
        snapshot = self.runtime.status(task)
        self.assertEqual(snapshot["run_state"], "interrupted")
        self.assertIsNone(snapshot["workspace"]["plan"])
        self.assertIsNone(snapshot["process_pid"])
        self.assertEqual(self.store.queue_status()["occupied"], 1)
        self.assertEqual(self.git.run(self.repository, "for-each-ref", "refs/heads/maxcode/"), b"")
        self.assertEqual(list((self.runtime.directory / "workspaces").iterdir()), [])

    def test_generation_race_before_ready_retains_effects_without_fixture_launch(self):
        self.store.configure_queue(1)
        task = self.submit()["snapshot"]["task_id"]
        ready = self.store.workspace_ready

        def change_then_ready(*args, **kwargs):
            with self.store.database._transaction(write=True) as db:
                db.execute("UPDATE runtime_tasks SET owner_generation = 2 WHERE task_id = ?", (task,))
            return ready(*args, **kwargs)

        with patch.object(self.store, "workspace_ready", side_effect=change_then_ready):
            with self.assertRaises(Conflict):
                supervise(self.runtime, task)
        snapshot = self.runtime.status(task)
        self.assertEqual(snapshot["run_state"], "interrupted")
        self.assertEqual(snapshot["workspace"]["state"], "interrupted")
        self.assertTrue(Path(snapshot["workspace"]["plan"]["path"]).is_dir())
        self.assertIsNone(snapshot["process_pid"])
        self.assertTrue(all(r["purpose"] == "workspace_git" for r in snapshot["process_resources"]))
        self.assertEqual(self.store.queue_status()["occupied"], 1)
        self.assertIsNone(self.runtime.launch(task))

    def test_hooks_fsmonitor_and_workspace_python_shadowing_do_not_execute(self):
        marker = self.root / "unexpected-execution"
        payload = "import pathlib; pathlib.Path(%r).touch()\n" % str(marker)
        (self.repository / "sitecustomize.py").write_text(payload)
        package = self.repository / "harness_runtime"
        package.mkdir()
        (package / "__init__.py").write_text(payload)
        self.commit("untrusted project modules")
        hook = self.repository / ".git/hooks/post-checkout"
        hook.write_text("#!" + sys.executable + "\n" + payload)
        hook.chmod(0o755)
        self.git.run(self.repository, "config", "core.fsmonitor", str(hook))
        snapshot = self.execute()
        self.assertEqual(snapshot["run_state"], "finished")
        self.assertFalse(marker.exists())
        self.assertEqual(snapshot["output"]["observed_bytes"], 10)

    def test_external_filters_and_conditional_includes_are_rejected(self):
        for key, value in (("filter.fake.smudge", "false"), ("includeIf.onbranch:maxcode/*.path", "/missing"),
                           ("extensions.worktreeConfig", "true"), ("remote.origin.promisor", "true")):
            with self.subTest(key=key):
                self.git.run(self.repository, "config", key, value)
                snapshot = self.execute(key=key)
                self.assertEqual(snapshot["run_state"], "failed")
                self.assertEqual(snapshot["workspace"]["error_code"], "workspace_unsupported")
                self.assertIsNone(snapshot["workspace"]["plan"])
                self.assertIsNone(snapshot["process_pid"])
                self.git.run(self.repository, "config", "--unset", key)
        self.assertEqual(self.git.run(self.repository, "for-each-ref", "refs/heads/maxcode/"), b"")

    def test_submodule_tree_is_rejected_without_initialization(self):
        self.git.run(self.repository, "update-index", "--add", "--cacheinfo", "160000," + self.base + ",nested")
        self.git.run(self.repository, "-c", "commit.gpgSign=false", "commit", "-qm", "gitlink")
        snapshot = self.execute()
        self.assertEqual(snapshot["workspace"]["error_code"], "workspace_unsupported")
        self.assertFalse((self.runtime.directory / "workspaces").exists())

    def test_creation_failure_preserves_preexisting_branch(self):
        task = self.submit()["snapshot"]["task_id"]
        self.git.run(self.repository, "branch", "maxcode/" + task, self.base)
        supervise(self.runtime, task)
        snapshot = self.store.get(task)
        self.assertEqual(snapshot["run_state"], "failed")
        self.assertEqual(self.git.commit(self.repository, "maxcode/" + task), self.base)
        self.assertIsNone(snapshot["process_pid"])
        self.assertIsNone(self.runtime.launch(task))

    def test_diff_includes_staged_and_unstaged_changes_and_reports_untracked_paths(self):
        snapshot = self.execute()
        path = Path(snapshot["workspace"]["plan"]["path"])
        (path / "file.txt").write_text("staged edit\n")
        self.git.run(path, "add", "file.txt")
        (path / "file.txt").write_text("final edit\n")
        (path / "new file.txt").write_text("untracked data\n")
        report = Workspaces(self.runtime).diff(snapshot["task_id"])
        diff = base64.b64decode(report["diff"]["data"])
        self.assertIn(b"-base\n+final edit\n", diff)
        self.assertEqual(base64.b64decode(report["diff"]["untracked_paths_base64"]), b"new file.txt\0")
        self.assertFalse(report["diff"]["immutable_snapshot"])
        self.assertFalse(report["diff"]["untracked_content_included"])
        self.assertEqual((self.repository / "file.txt").read_text(), "base\n")

    def test_diff_disables_external_diff_and_text_conversion(self):
        (self.repository / ".gitattributes").write_text("*.txt diff=custom\n")
        self.commit("attributes")
        snapshot = self.execute()
        marker = self.root / "diff-helper-executed"
        helper = self.root / "helper"
        helper.write_text("#!" + sys.executable + "\nimport pathlib\npathlib.Path(%r).touch()\n" % str(marker))
        helper.chmod(0o755)
        self.git.run(self.repository, "config", "diff.external", str(helper))
        self.git.run(self.repository, "config", "diff.custom.textconv", str(helper))
        path = Path(snapshot["workspace"]["plan"]["path"])
        (path / "file.txt").write_text("changed\n")
        self.assertIn(b"+changed", base64.b64decode(Workspaces(self.runtime).diff(snapshot["task_id"])["diff"]["data"]))
        self.assertFalse(marker.exists())

    def test_moved_workspace_branch_or_git_link_is_rejected(self):
        snapshot = self.execute()
        task = snapshot["task_id"]
        path = Path(snapshot["workspace"]["plan"]["path"])
        moved = path.with_name(path.name + "-moved")
        path.rename(moved)
        path.symlink_to(self.repository, target_is_directory=True)
        with self.assertRaises(Conflict):
            Workspaces(self.runtime).inspect(task)
        path.unlink()
        moved.rename(path)
        self.git.run(path, "checkout", "--detach", "-q", self.base)
        with self.assertRaises(Conflict):
            Workspaces(self.runtime).inspect(task)

    def test_workspace_does_not_require_global_author_configuration(self):
        self.git.run(self.repository, "config", "--unset", "user.name")
        self.git.run(self.repository, "config", "--unset", "user.email")
        snapshot = self.execute()
        self.assertEqual(snapshot["workspace"]["state"], "ready")
        self.assertEqual(snapshot["run_state"], "finished")

    def test_git_output_and_deadline_limits_produce_no_partial_diff(self):
        with patch("harness_runtime.git_workspace.OUTPUT_LIMIT", 1):
            with self.assertRaises(GitInterrupted):
                self.git.run(self.repository, "status", "--porcelain=v1", "-z", "--branch")
        with patch("harness_runtime.git_workspace.GIT_TIMEOUT", 0):
            with self.assertRaises(GitInterrupted):
                self.git.run(self.repository, "--version")

    def test_format_one_migration_preserves_task_and_original_receipt(self):
        receipt = self.store.submit(fixture_config(), idempotency_key="legacy")
        old_receipt = dict(receipt, snapshot={k: v for k, v in receipt["snapshot"].items() if k not in ("session", "workspace", "owner_generation", "process_tracking", "process_resources", "execution_scope")})
        with self.store.database._transaction(write=True) as db:
            remove_session_bindings(db)
            for column in ("workspace", "owner_generation", "process_tracking", "process_resources", "execution_scope"):
                db.execute("ALTER TABLE runtime_tasks DROP COLUMN " + column)
            db.execute("DROP TABLE runtime_queue")
            db.execute("DROP INDEX runtime_queue_order")
            db.execute("UPDATE runtime_format SET version = 1")
            db.execute("UPDATE runtime_requests SET receipt = ? WHERE key = 'legacy'", (json.dumps(old_receipt),))
        migrated = TaskStore(self.runtime.directory / "state.sqlite3")
        self.assertEqual(migrated.submit(fixture_config(), idempotency_key="legacy"), old_receipt)
        self.assertIsNone(migrated.get(receipt["snapshot"]["task_id"])["workspace"])
        with migrated.database._transaction() as db:
            self.assertEqual(db.execute("SELECT version FROM runtime_format").fetchone()[0], RUNTIME_FORMAT)

    def test_cli_repository_task_and_diff_contract(self):
        code, response = self.cli("run", "--fixture", "counter", "--steps", "1", "--interval-ms", "1",
                                  "--repository", str(self.repository), "--idempotency-key", "cli", "--wait-seconds", "5")
        self.assertEqual(code, 3, response)
        task = response["result"]["snapshot"]["task_id"]
        code, inspected = self.cli("workspace", "inspect", task)
        self.assertEqual(code, 0, inspected)
        path = Path(inspected["result"]["workspace"]["plan"]["path"])
        (path / "file.txt").write_text("CLI edit\n")
        code, diff = self.cli("diff", task)
        self.assertEqual(code, 0, diff)
        self.assertIn(b"+CLI edit", base64.b64decode(diff["result"]["diff"]["data"]))
        self.assertTrue(path.exists())
        code, preview = self.cli("workspace", "cleanup", task)
        self.assertEqual(code, 0, preview)
        self.assertIn("worktree_changes", {item["code"] for item in preview["result"]["cleanup"]["blockers"]})
        self.assertTrue(preview["result"]["cleanup"]["retained"])
        self.assertEqual((path / "file.txt").read_text(), "CLI edit\n")
        assert_session_history(self, self.store, task)

    def test_purge_requires_a_removed_workspace(self):
        task = self.execute()["task_id"]
        snapshot = self.store.get(task)
        self.assertIsNone(snapshot["workspace"].get("cleanup"))
        with self.assertRaises(Conflict):
            self.store.purge(task, idempotency_key="purge-blocked")
        code, preview = self.cli("workspace", "cleanup", task)
        self.assertEqual(code, 0, preview)
        self.assertFalse(preview["result"]["cleanup"]["blockers"], preview)
        code, applied = self.cli("workspace", "cleanup", task, "--apply",
                                 preview["result"]["cleanup"]["plan_id"])
        self.assertEqual(code, 0, applied)
        self.assertEqual(applied["result"]["cleanup_apply"]["state"], "removed")
        receipt = self.store.purge(task, idempotency_key="purge-ok")
        self.assertTrue(receipt["snapshot"]["purged"])
        # The tombstone keeps the workspace plan and its removal record.
        workspace = receipt["snapshot"]["workspace"]
        self.assertEqual(workspace["cleanup"]["state"], "removed")
        self.assertIsNotNone(workspace["plan"])
        # Retained-content operations refuse the tombstone, not fall through.
        with self.assertRaises(Conflict):
            verify(self.runtime, task)

    def test_non_repository_and_invalid_base_never_start_fixture(self):
        snapshot = self.execute(repository=self.root)
        self.assertEqual(snapshot["run_state"], "failed")
        self.assertIsNone(snapshot["process_pid"])
        with self.assertRaises(InvalidSnapshot):
            workspace_request(str(self.repository), "--all")
        code, _ = self.cli("run", "--fixture", "counter", "--idempotency-key", "bad", "--base-revision", self.base)
        self.assertEqual(code, 2)

    def test_git_spawn_failure_retains_not_started_record(self):
        with patch("harness_runtime.processes.subprocess.Popen", side_effect=OSError("test spawn failure")):
            snapshot = self.execute()
        self.assertEqual(snapshot["run_state"], "failed")
        self.assertEqual(snapshot["workspace"]["error_code"], "workspace_failure")
        self.assertEqual(snapshot["process_resources"][0]["state"], "not_started")
        self.assertEqual(snapshot["process_resources"][0]["reason_code"], "process_launch_failed")
        self.assertIsNone(snapshot["process_pid"])
        self.assertIsNone(snapshot["workspace"]["plan"])


if __name__ == "__main__":
    unittest.main()
