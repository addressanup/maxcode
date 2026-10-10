"""Read-only cleanup evidence on real, disposable worktrees and state."""

import base64
import hashlib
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

import harness_runtime
import jsonschema

from harness_state import StorageError
from harness_runtime.control import Runtime, child_environment
from harness_runtime.git_workspace import Git, workspace_request
from harness_runtime.store import fixture_config
from harness_runtime.supervisor import supervise
from harness_runtime.terminal_state import terminal_config
from harness_runtime.workspace_cleanup import CleanupPreview
from session_assertions import assert_session_history
from test_state import fixture


@unittest.skipUnless(sys.platform in ("linux", "darwin") and shutil.which("git", path=os.defpath),
                     "System Git and POSIX required")
class CleanupFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-cleanup-")
        self.root = Path(self.temp.name).resolve()
        self.repository = self.root / "source repo"
        self.repository.mkdir()
        self.git = Git()
        self.git.run(self.repository, "init", "-q")
        self.git.run(self.repository, "config", "user.name", "Fixture User")
        self.git.run(self.repository, "config", "user.email", "fixture@example.invalid")
        (self.repository / "file.txt").write_text("base\n")
        (self.repository / ".gitignore").write_text("*.cache\n")
        self.commit(self.repository)
        # URI punctuation must not alter the read-only SQLite connection mode.
        self.runtime = Runtime(self.root / "state ?#")
        self.store = self.runtime.store
        self.children = []

    def tearDown(self):
        for process in self.children:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=60)
        self.temp.cleanup()

    def commit(self, path):
        self.git.run(path, "add", "--all")
        self.git.run(path, "-c", "commit.gpgSign=false", "commit", "-qm", "fixture")

    def submit(self, key="first", repository=None, config=None, scope="direct_child"):
        return self.store.submit(config or fixture_config(steps=1, interval_ms=1), idempotency_key=key,
                                 workspace_request=workspace_request(str(repository or self.repository)),
                                 process_scope=scope)["snapshot"]["task_id"]

    def execute(self, **kwargs):
        task = self.submit(**kwargs)
        supervise(self.runtime, task)
        snapshot = self.store.get(task)
        self.assertEqual(snapshot["run_state"], "finished", snapshot)
        return task, Path(snapshot["workspace"]["plan"]["path"])

    def cli(self, *args, directory=None):
        completed = subprocess.run([sys.executable, "-m", "harness_runtime", "--state-dir",
                                    str(directory or self.runtime.directory), *args], env=child_environment(),
                                   capture_output=True, text=True, timeout=60)
        self.assertEqual(completed.stderr, "")
        response = json.loads(completed.stdout)
        schema = json.loads(Path(harness_runtime.__file__).with_name("diagnostic-cli.v1.schema.json").read_text())
        jsonschema.Draft202012Validator(schema).validate(response)
        return completed.returncode, response

    def preview(self, task):
        code, response = self.cli("workspace", "cleanup", task)
        self.assertEqual(code, 0, response)
        self.assertIsNone(response["operation_id"])
        return response["result"]["cleanup"]

    def codes(self, preview):
        return {item["code"] for item in preview["blockers"]}

    def database_contents(self):
        with self.store.database._transaction() as db:
            return list(db.iterdump())

    def files(self):
        # Include all Git metadata and source/worktree content, not SQLite's
        # transient WAL/shared-memory files or filesystem access times.
        result = {}
        for root in (self.repository, self.runtime.directory / "workspaces"):
            if root.exists():
                for path in root.rglob("*"):
                    if path.is_symlink():
                        result[str(path)] = ("symlink", os.readlink(path))
                    elif path.is_file():
                        result[str(path)] = (path.stat().st_ino, hashlib.sha256(path.read_bytes()).hexdigest())
        return result


class CleanupPreviewTests(CleanupFixture):
    def test_clean_preview_preserves_dirty_source_all_git_metadata_and_database(self):
        (self.repository / "file.txt").write_text("staged\n")
        self.git.run(self.repository, "add", "file.txt")
        (self.repository / "file.txt").write_text("unstaged\n")
        (self.repository / "private.txt").write_text("untracked\n")
        task, path = self.execute()
        self.execute(key="independent")
        before_db, before_files = self.database_contents(), self.files()
        result = self.preview(task)
        self.assertEqual(result["blockers"], [])
        self.assertEqual(result, self.preview(task))
        self.assertTrue(result["apply_supported"])
        self.assertFalse(result["immutable_snapshot"])
        self.assertEqual(result["removal_scope"]["worktree"], str(path))
        self.assertEqual(result["removal_scope"]["branch"], "refs/heads/maxcode/" + task)
        self.assertEqual(before_db, self.database_contents())
        self.assertEqual(before_files, self.files())
        assert_session_history(self, self.store, task)

    def test_staged_unstaged_untracked_and_ignored_bytes_are_preserved(self):
        task, path = self.execute()
        for label, name in (("unstaged", "file.txt"), ("staged", "file.txt"),
                            ("untracked", "new\nfile.txt"), ("ignored", "valuable.cache")):
            with self.subTest(label=label):
                target = path / name
                target.write_bytes((label + "\n").encode())
                if label == "staged":
                    self.git.run(path, "add", name)
                before = self.files()
                result = self.preview(task)
                self.assertIn("worktree_changes", self.codes(result))
                self.assertIn(os.fsencode(name), base64.b64decode(result["git"]["status_base64"]))
                self.assertEqual(self.files(), before)

    def test_hidden_index_flags_block_even_when_status_looks_clean(self):
        task, path = self.execute()
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag=flag):
                self.git.run(path, "update-index", "--" + flag, "file.txt")
                (path / "file.txt").write_text("hidden user edit\n")
                self.assertEqual(self.git.status(path), b"")
                result = self.preview(task)
                self.assertIn("index_flags", self.codes(result))
                self.assertEqual((path / "file.txt").read_text(), "hidden user edit\n")
                (path / "file.txt").write_text("base\n")
                self.git.run(path, "update-index", "--no-" + flag, "file.txt")

    def test_committed_task_work_changes_plan_and_blocks_removal(self):
        task, path = self.execute()
        original = self.preview(task)
        (path / "file.txt").write_text("valuable commit\n")
        self.commit(path)
        result = self.preview(task)
        self.assertIn("head_changed", self.codes(result))
        self.assertNotEqual(original["plan_id"], result["plan_id"])
        self.assertEqual(self.git.status(path), b"")
        self.assertEqual((path / "file.txt").read_text(), "valuable commit\n")

    def test_detached_or_switched_branch_is_an_inspection_blocker(self):
        task, path = self.execute()
        for args in (("checkout", "--detach", "-q"), ("checkout", "-qb", "user-branch")):
            self.git.run(path, *args)
            result = self.preview(task)
            self.assertIn("inspection_incomplete", self.codes(result))
            self.assertTrue(path.exists())

    def test_replaced_workspace_directory_or_git_link_is_blocked(self):
        task, path = self.execute()
        moved = path.with_name("moved")
        path.rename(moved)
        path.symlink_to(moved, target_is_directory=True)
        self.assertIn("inspection_incomplete", self.codes(self.preview(task)))
        path.unlink()
        moved.rename(path)
        git_link = (path / ".git").read_bytes()
        (path / ".git").unlink()
        (path / ".git").symlink_to(self.repository / ".git")
        self.assertIn("inspection_incomplete", self.codes(self.preview(task)))
        (path / ".git").unlink()
        (path / ".git").write_bytes(git_link)
        self.assertEqual(self.preview(task)["blockers"], [])

    def test_source_identity_replacement_is_blocked_and_not_touched(self):
        task, path = self.execute()
        original = self.repository.with_name("original source")
        self.repository.rename(original)
        self.repository.mkdir()
        (self.repository / "precious.txt").write_text("keep me")
        self.assertIn("inspection_incomplete", self.codes(self.preview(task)))
        self.assertEqual((self.repository / "precious.txt").read_text(), "keep me")
        self.assertTrue(path.exists())

    def test_symlink_resolution_failures_report_incomplete_evidence(self):
        task, path = self.execute()
        moved = path.with_name("retained")
        path.rename(moved)
        path.symlink_to(path.name, target_is_directory=True)
        self.assertIn("inspection_incomplete", self.codes(self.preview(task)))
        path.unlink()
        moved.rename(path)
        later = self.root / "later"
        self.submit(key="unresolved-reference", repository=later)
        later.symlink_to(later.name, target_is_directory=True)
        result = self.preview(task)
        self.assertIn("reference_scan_incomplete", self.codes(result))
        self.assertFalse(result["retention"]["scan_complete"])

    def test_missing_changed_or_symlinked_git_lock_blocks(self):
        task, path = self.execute()
        lock = Path(self.store.get(task)["workspace"]["identity"]["git_dir"]) / "locked"
        lock.unlink()
        self.assertIn("workspace_lock_changed", self.codes(self.preview(task)))
        lock.write_text("retained by user\n")
        self.assertIn("workspace_lock_changed", self.codes(self.preview(task)))
        lock.unlink()
        lock.symlink_to(path / "file.txt")
        self.assertIn("workspace_lock_changed", self.codes(self.preview(task)))
        self.assertEqual((path / "file.txt").read_text(), "base\n")

    def test_live_owner_and_queued_preparation_are_blocked_without_reconciliation(self):
        task = self.submit(config=fixture_config(steps=1000, interval_ms=30))
        queued = self.preview(task)
        self.assertIsNone(queued["removal_scope"])
        self.assertIn("workspace_not_ready", self.codes(queued))
        self.assertFalse(list(self.runtime.directory.glob("*.lock")))
        child = self.runtime.launch(task)
        self.children.append(child)
        deadline = time.monotonic() + 60
        while self.store.get(task)["run_state"] != "running" and time.monotonic() < deadline:
            self.assertIsNone(child.poll())
            time.sleep(0.02)
        result = self.preview(task)
        self.assertIn("run_active", self.codes(result))
        self.assertIn("ownership_unconfirmed", self.codes(result))
        self.assertEqual(self.store.get(task)["run_state"], "running")
        self.assertIsNone(child.poll())
        self.store.cancel(task, idempotency_key="stop")
        child.wait(timeout=60)
        self.assertEqual(self.preview(task)["blockers"], [])

    def test_lost_owner_stays_unreconciled_then_interrupted_capacity_is_retained(self):
        task = self.submit()
        self.store.configure_queue(1)
        # Exit the owner context after the real child was reaped, before the
        # final run transaction. No live child or stored PID is manipulated.
        with patch.object(self.store, "finish", side_effect=SystemExit(77)), self.assertRaises(SystemExit):
            supervise(self.runtime, task)
        before = self.database_contents()
        self.assertIn("run_active", self.codes(self.preview(task)))
        self.assertEqual(self.database_contents(), before)
        self.assertEqual(self.store.get(task)["run_state"], "running")
        self.runtime.status(task)
        result = self.preview(task)
        self.assertIn("ownership_unconfirmed", self.codes(result))
        self.assertEqual(self.store.queue_status()["available"], 0)

    def test_uncommitted_workspace_readiness_keeps_created_worktree_and_intent(self):
        task = self.submit()
        with patch.object(self.store, "workspace_ready", side_effect=SystemExit(77)), self.assertRaises(SystemExit):
            supervise(self.runtime, task)
        before_db, before_files = self.database_contents(), self.files()
        result = self.preview(task)
        self.assertIn("workspace_not_ready", self.codes(result))
        self.assertTrue(Path(result["removal_scope"]["worktree"]).is_dir())
        self.assertEqual(self.store.get(task)["workspace"]["state"], "preparing")
        self.assertEqual(self.database_contents(), before_db)
        self.assertEqual(self.files(), before_files)
        self.runtime.status(task)
        result = self.preview(task)
        self.assertTrue({"workspace_not_ready", "ownership_unconfirmed"} <= self.codes(result))
        self.assertEqual(self.store.get(task)["workspace"]["state"], "interrupted")
        self.assertEqual(self.files(), before_files)

    def test_legacy_tracking_and_unknown_scope_are_not_stop_proof(self):
        task, _ = self.execute()
        with self.store.database._transaction(write=True) as db:
            db.execute("UPDATE runtime_tasks SET process_tracking = 'legacy_untracked' WHERE task_id = ?", (task,))
        self.assertIn("scope_unconfirmed", self.codes(self.preview(task)))
        with self.store.database._transaction(write=True) as db:
            db.execute("UPDATE runtime_tasks SET process_tracking = 'linux_subreaper', execution_scope = ? WHERE task_id = ?",
                       (json.dumps({"mode": "linux_subreaper", "state": "unknown", "reason_code": "fixture"}), task))
        self.assertIn("scope_unconfirmed", self.codes(self.preview(task)))

    def test_another_task_source_reference_blocks_without_changing_either_task(self):
        task, path = self.execute()
        original = self.preview(task)
        other = self.submit(key="dependent", repository=path)
        before = self.database_contents()
        result = self.preview(task)
        self.assertIn("workspace_referenced", self.codes(result))
        self.assertEqual(result["retention"]["blocking_task_ids"], [other])
        self.assertNotEqual(original["plan_id"], result["plan_id"])
        self.assertEqual(before, self.database_contents())

    def test_imported_opaque_references_block_and_all_referenced_blobs_survive(self):
        task, _ = self.execute()
        document, artifacts = fixture()
        self.store.database.create(document, artifacts=artifacts, idempotency_key="import")
        before = self.database_contents()
        result = self.preview(task)
        self.assertIn("retention_unresolved", self.codes(result))
        self.assertEqual(result["retention"]["unresolved_session_ids"], [document["session_id"]])
        self.assertEqual(before, self.database_contents())
        for artifact in artifacts:
            self.assertEqual(self.store.database.get_artifact(document["session_id"], artifact.reference), artifact.data)

    def test_git_symbolic_reference_and_other_branch_checkout_are_retained(self):
        task, path = self.execute()
        branch = "refs/heads/maxcode/" + task
        self.git.run(path, "symbolic-ref", "refs/heads/retained-alias", branch)
        result = self.preview(task)
        self.assertIn("workspace_referenced", self.codes(result))
        self.assertIn(branch.encode(), base64.b64decode(result["git"]["references_base64"]))
        self.git.run(path, "symbolic-ref", "--delete", "refs/heads/retained-alias")
        other = self.root / "user-worktree"
        self.git.run(path, "worktree", "add", "--force", str(other), "maxcode/" + task)
        self.assertIn("workspace_referenced", self.codes(self.preview(task)))
        self.assertTrue((other / "file.txt").exists())

    def test_closed_terminal_is_observed_without_input_or_replay_mutations(self):
        task, _ = self.execute(config=terminal_config(lifetime_seconds=1))
        self.assertEqual(self.store.get(task)["terminal"]["state"], "closed")
        before = self.database_contents()
        self.assertEqual(self.preview(task)["blockers"], [])
        self.assertEqual(before, self.database_contents())
        # Inconsistent historical evidence must remain conservative as well.
        with self.store.database._transaction(write=True) as db:
            terminal = self.store.get(task)["terminal"]
            terminal["state"] = "unknown"
            db.execute("UPDATE runtime_tasks SET terminal = ? WHERE task_id = ?", (json.dumps(terminal), task))
        self.assertIn("terminal_unconfirmed", self.codes(self.preview(task)))

    def test_failed_preparation_and_cancelled_ready_workspaces_are_retained(self):
        failed = self.submit(repository=self.root / "missing-source")
        supervise(self.runtime, failed)
        self.assertEqual(self.store.get(failed)["run_state"], "failed")
        self.assertIn("workspace_not_ready", self.codes(self.preview(failed)))
        task = self.submit(key="cancel-prepared")
        ready = self.store.workspace_ready

        def cancel(*args, **kwargs):
            ready(*args, **kwargs)
            self.store.cancel(task, idempotency_key="cancel-before-counter")

        with patch.object(self.store, "workspace_ready", side_effect=cancel):
            supervise(self.runtime, task)
        self.assertEqual(self.store.get(task)["run_state"], "cancelled")
        self.assertEqual(self.preview(task)["blockers"], [])

    def test_reference_scan_limit_reports_incomplete_evidence(self):
        task, _ = self.execute()
        self.submit(key="second")
        self.submit(key="third")
        with patch("harness_runtime.workspace_cleanup.REFERENCE_LIMIT", 1):
            result = CleanupPreview(self.runtime).preview(task)["cleanup"]
        self.assertIn("reference_scan_incomplete", self.codes(result))
        self.assertFalse(result["retention"]["scan_complete"])

    def test_filesystem_and_reference_races_add_observation_blocker(self):
        task, path = self.execute()
        preview = CleanupPreview(self.runtime)
        inspect = preview._inspect_git
        calls = []

        def racing(snapshot):
            result = inspect(snapshot)
            if not calls:
                (path / "new.txt").write_text("racing edit")
                self.submit(key="racing-reference", repository=path)
            calls.append(True)
            return result

        with patch.object(preview, "_inspect_git", side_effect=racing):
            result = preview.preview(task)["cleanup"]
        self.assertTrue({"observations_changed", "worktree_changes", "workspace_referenced"} <= self.codes(result))
        self.assertEqual((path / "new.txt").read_text(), "racing edit")

    def test_read_only_access_cannot_write_launch_or_create_missing_state(self):
        task = self.submit()
        readonly = Runtime(self.runtime.directory, read_only=True)
        before = self.database_contents()
        with self.assertRaises(StorageError):
            readonly.store.cancel(task, idempotency_key="not-allowed")
        with self.assertRaises(StorageError):
            readonly.launch(task)
        with self.assertRaises(StorageError), readonly.store.database._transaction() as db:
            db.execute("UPDATE runtime_tasks SET state = 'cancelled'")
        self.assertEqual(readonly.status(task), self.store.get(task))
        self.assertFalse(list(self.runtime.directory.glob("*.lock")))
        self.assertEqual(before, self.database_contents())
        absent = self.root / "missing"
        self.assertEqual(self.cli("workspace", "cleanup", task, directory=absent)[0], 1)
        self.assertFalse(absent.exists())
        absent.mkdir(mode=0o700)
        self.assertEqual(self.cli("workspace", "cleanup", task, directory=absent)[0], 1)
        self.assertEqual(list(absent.iterdir()), [])

    def test_invalid_apply_rejected_before_state_access_and_no_workspace_is_unsupported(self):
        absent = self.root / "missing"
        self.assertEqual(self.cli("workspace", "cleanup", "task", "--apply", "anything", directory=absent)[0], 2)
        self.assertFalse(absent.exists())
        task = self.store.submit(fixture_config(), idempotency_key="no-workspace")["snapshot"]["task_id"]
        self.assertEqual(self.cli("workspace", "cleanup", task)[0], 8)
        code, response = self.cli("doctor")
        self.assertEqual(code, 0)
        self.assertTrue(response["result"]["capabilities"]["workspace_cleanup_preview"])
        self.assertTrue(response["result"]["capabilities"]["workspace_cleanup"])

    def test_old_runtime_and_canonical_formats_are_rejected_without_migration(self):
        task = self.submit()
        with self.store.database._transaction(write=True) as db:
            db.execute("ALTER TABLE runtime_tasks DROP COLUMN terminal")
            db.execute("UPDATE runtime_format SET version = 6")
        before = self.database_contents()
        self.assertEqual(self.cli("workspace", "cleanup", task)[0], 8)
        self.assertEqual(self.database_contents(), before)
        with self.store.database._transaction() as db:
            self.assertEqual(db.execute("SELECT version FROM runtime_format").fetchone()[0], 6)
        with self.store.database._transaction(write=True) as db:
            db.execute("PRAGMA user_version = 1")
        before = self.database_contents()
        self.assertEqual(self.cli("workspace", "cleanup", task)[0], 8)
        self.assertEqual(self.database_contents(), before)
        with self.store.database._transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)

    @unittest.skipUnless(sys.platform == "linux", "Linux subreaper evidence")
    def test_linux_confirmed_scope_allows_unblocked_preview(self):
        task = self.submit(scope="linux_subreaper")
        child = self.runtime.launch(task)
        self.children.append(child)
        self.assertEqual(child.wait(timeout=60), 0)
        self.assertEqual(self.store.get(task)["execution_scope"]["state"], "empty")
        self.assertEqual(self.preview(task)["blockers"], [])
