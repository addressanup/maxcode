"""Destructive cleanup is tested only in disposable repositories."""

import json
import os
import sqlite3
import subprocess
import sys
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from harness_state import Conflict, StorageError
from harness_runtime.control import Runtime, child_environment, owner_lock
from harness_runtime.git_workspace import GitInterrupted, Workspaces
from harness_runtime.store import TaskStore, fixture_config
from harness_runtime.terminal_state import terminal_config
from harness_runtime.workspace_apply import CleanupApply, CleanupUnconfirmed
from harness_runtime.workspace_cleanup import CleanupPreview
from session_assertions import assert_session_history
from test_state import fixture
from test_workspace_cleanup import CleanupFixture


class CleanupApplyTests(CleanupFixture):
    def apply_cli(self, task, plan):
        return self.cli("workspace", "cleanup", task, "--apply", plan["plan_id"])

    def assert_retained(self, task, path):
        self.assertTrue(path.is_dir())
        branch = self.store.get(task)["workspace"]["plan"]["branch"]
        self.assertEqual(self.git.commit(self.repository, branch), self.git.commit(path, "HEAD"))

    def test_clean_apply_preserves_source_other_workspace_history_and_original_receipt(self):
        (self.repository / "file.txt").write_text("staged user work\n")
        self.git.run(self.repository, "add", "file.txt")
        (self.repository / "file.txt").write_text("unstaged user work\n")
        (self.repository / "private.txt").write_text("untracked user work\n")
        task, path = self.execute()
        other, other_path = self.execute(key="other")
        plan = self.preview(task)
        old = self.store.get(task)
        with self.store.database._transaction() as db:
            blobs = [tuple(r) for r in db.execute("SELECT * FROM artifacts")]
            receipts = [tuple(r) for r in db.execute("SELECT * FROM runtime_requests")]
            snapshots = [tuple(r) for r in db.execute("SELECT * FROM snapshots")]
        # Source content/index and another worktree must survive byte-for-byte.
        source = {p.name: p.read_bytes() for p in self.repository.iterdir() if p.is_file()}
        index = (self.repository / ".git/index").read_bytes()
        other_files = {str(p.relative_to(other_path)): p.read_bytes() for p in other_path.rglob("*") if p.is_file()}
        code, result = self.apply_cli(task, plan)
        self.assertEqual(code, 0, result)
        receipt = result["result"]["cleanup_apply"]
        self.assertEqual(receipt["state"], "removed")
        self.assertEqual(result["operation_id"], receipt["operation_id"])
        self.assertFalse(path.exists())
        self.assertFalse(Path(old["workspace"]["identity"]["git_dir"]).exists())
        self.assertEqual(self.git.run(self.repository, "for-each-ref", "refs/heads/maxcode/" + task), b"")
        self.assertEqual(source, {p.name: p.read_bytes() for p in self.repository.iterdir() if p.is_file()})
        self.assertEqual(index, (self.repository / ".git/index").read_bytes())
        self.assertEqual(other_files, {str(p.relative_to(other_path)): p.read_bytes() for p in other_path.rglob("*") if p.is_file()})
        self.assertEqual(self.store.get(other)["workspace"].get("cleanup"), None)
        with self.store.database._transaction() as db:
            self.assertTrue(set(blobs) <= {tuple(r) for r in db.execute("SELECT * FROM artifacts")})
            self.assertTrue(set(snapshots) <= {tuple(r) for r in db.execute("SELECT * FROM snapshots")})
            self.assertEqual(receipts, [tuple(r) for r in db.execute("SELECT * FROM runtime_requests")])
        assert_session_history(self, self.store, task)
        self.assertEqual(self.store.get(task)["run_state"], old["run_state"])
        self.assertEqual(self.store.get(task)["process_resources"], old["process_resources"])
        after = self.database_contents()
        # A recreated path and Git unavailability cannot turn a retry into a delete.
        path.mkdir()
        (path / "valuable").write_text("recreated user files")
        with patch("harness_runtime.workspace_cleanup.Workspaces", side_effect=AssertionError("Git must not run")):
            self.assertEqual(CleanupApply(self.runtime).apply(task, plan["plan_id"]), receipt)
        self.assertEqual(self.apply_cli(task, plan), (code, result))
        self.assertEqual((path / "valuable").read_text(), "recreated user files")
        self.assertEqual(after, self.database_contents())
        self.assertFalse(self.preview(task)["retained"])
        with self.assertRaises(Conflict):
            Workspaces(self.runtime).inspect(task)

    def test_dirty_ignored_empty_and_hidden_work_never_deletes(self):
        for index, kind in enumerate(("unstaged", "staged", "untracked", "ignored", "empty", "hidden")):
            with self.subTest(kind=kind):
                task, path = self.execute(key=str(index))
                original = self.preview(task)
                target = path / ("new" if kind == "untracked" else "precious.cache" if kind == "ignored" else "file.txt")
                if kind == "empty":
                    (path / "empty user directory").mkdir()
                else:
                    target.write_text("precious data\n")
                if kind == "staged":
                    self.git.run(path, "add", "file.txt")
                if kind == "hidden":
                    self.git.run(path, "update-index", "--assume-unchanged", "file.txt")
                changed = self.preview(task)
                self.assertNotEqual(original["plan_id"], changed["plan_id"])
                before = self.files(), self.database_contents()
                for plan in (original, changed):
                    self.assertEqual(self.apply_cli(task, plan)[0], 11)
                self.assertEqual(before, (self.files(), self.database_contents()))
                self.assert_retained(task, path)

    def test_content_bytes_and_aba_edit_invalidate_plan(self):
        task, path = self.execute()
        plan = self.preview(task)
        # Restoring content/status is insufficient: physical revision changed.
        target = path / "file.txt"
        target.write_text("edit\n")
        target.write_text("base\n")
        self.assertEqual(self.git.status(path), b"")
        self.assertNotEqual(self.preview(task)["plan_id"], plan["plan_id"])
        self.assertEqual(self.apply_cli(task, plan)[0], 11)
        self.assert_retained(task, path)
        (path / "dirty.cache").write_text("first\n")
        dirty = self.preview(task)
        (path / "dirty.cache").write_text("other\n")
        self.assertNotEqual(self.preview(task)["plan_id"], dirty["plan_id"])

    def test_revision_branch_and_private_history_are_retained(self):
        task, path = self.execute()
        plan = self.preview(task)
        (path / "file.txt").write_text("committed work\n")
        self.commit(path)
        revision = self.git.commit(path, "HEAD")
        self.assertEqual(self.apply_cli(task, plan)[0], 11)
        self.git.run(path, "reset", "--hard", self.store.get(task)["workspace"]["plan"]["base_revision"])
        reverted = self.preview(task)
        self.assertIn("private_git_state", self.codes(reverted))
        self.assertEqual(self.apply_cli(task, reverted)[0], 11)
        self.assertIn(revision.encode(), self.git.run(path, "reflog", "--format=%H"))
        self.assert_retained(task, path)

    def test_path_source_registration_and_lock_substitution_blocks_without_intent(self):
        for index, kind in enumerate(("path", "source", "git_link", "lock", "branch")):
            with self.subTest(kind=kind):
                task, path = self.execute(key=str(index))
                plan = self.preview(task)
                if kind in ("path", "source"):
                    target = path if kind == "path" else self.repository
                    moved = target.with_name(target.name + "-moved")
                    target.rename(moved)
                    target.symlink_to(moved, target_is_directory=True)
                elif kind == "git_link":
                    original = (path / ".git").read_bytes()
                    (path / ".git").unlink()
                    (path / ".git").symlink_to(self.repository / ".git")
                elif kind == "lock":
                    lock = Path(self.store.get(task)["workspace"]["identity"]["git_dir"]) / "locked"
                    lock.write_text("User retention\n")
                else:
                    self.git.run(path, "checkout", "--detach", "-q")
                self.assertEqual(self.apply_cli(task, plan)[0], 11)
                self.assertNotIn("cleanup", self.store.get(task)["workspace"])
                if kind in ("path", "source"):
                    target.unlink()
                    moved.rename(target)
                elif kind == "git_link":
                    (path / ".git").unlink()
                    (path / ".git").write_bytes(original)

    def test_retained_task_and_imported_blob_references_block(self):
        task, path = self.execute()
        plan = self.preview(task)
        self.submit(key="depends", repository=path)
        self.assertEqual(self.apply_cli(task, plan)[0], 11)
        self.assert_retained(task, path)
        # A separate database demonstrates the global opaque-import restriction.
        self.runtime = Runtime(self.root / "import-state")
        self.store = self.runtime.store
        task, path = self.execute(key="with-import")
        plan = self.preview(task)
        snapshot, artifacts = fixture()
        self.store.database.create(snapshot, artifacts=artifacts, idempotency_key="import")
        before = self.database_contents()
        self.assertEqual(self.apply_cli(task, plan)[0], 11)
        self.assertEqual(before, self.database_contents())
        self.assert_retained(task, path)

    def test_active_unknown_and_live_lock_block_apply(self):
        task = self.submit(config=fixture_config(steps=1000, interval_ms=20))
        queued = self.preview(task)
        self.assertEqual(self.apply_cli(task, queued)[0], 11)
        child = self.runtime.launch(task)
        self.children.append(child)
        deadline = time.monotonic() + 60
        while self.store.get(task)["run_state"] != "running" and time.monotonic() < deadline:
            self.assertIsNone(child.poll())
            time.sleep(0.02)
        active = self.preview(task)
        self.assertEqual(self.apply_cli(task, active)[0], 11)
        self.store.cancel(task, idempotency_key="stop")
        child.wait(timeout=60)
        plan = self.preview(task)
        with owner_lock(self.runtime.directory, self.store.get(task)["run_id"]):
            self.assertEqual(self.apply_cli(task, plan)[0], 11)
        with self.store.database._transaction(write=True) as db:
            db.execute("UPDATE runtime_tasks SET state = 'interrupted' WHERE task_id = ?", (task,))
        unknown = self.preview(task)
        self.assertEqual(self.apply_cli(task, unknown)[0], 7)
        self.assertNotIn("cleanup", self.store.get(task)["workspace"])

    def test_intent_commit_failure_has_no_git_effect_or_checkpoint(self):
        task, path = self.execute()
        plan = self.preview(task)
        before = self.database_contents(), self.files()
        with patch.object(self.store, "_event", side_effect=StorageError("intent commit failed")), self.assertRaises(StorageError):
            CleanupApply(self.runtime).apply(task, plan["plan_id"])
        self.assertEqual(before, (self.database_contents(), self.files()))
        self.assert_retained(task, path)

    def test_crash_after_intent_never_starts_effects_on_retry(self):
        task, path = self.execute()
        plan = self.preview(task)
        with patch.object(CleanupApply, "_execute", side_effect=SystemExit(77)), self.assertRaises(SystemExit):
            CleanupApply(self.runtime).apply(task, plan["plan_id"])
        self.assertEqual(self.store.get(task)["workspace"]["cleanup"]["state"], "dispatching")
        before = self.files()
        code, result = self.apply_cli(task, plan)
        self.assertEqual(code, 7, result)
        self.assertEqual(result["result"]["cleanup_apply"]["state"], "unknown")
        self.assertIsNone(self.preview(task)["retained"])
        self.assertEqual(self.files(), before)
        self.assertEqual(self.apply_cli(task, plan), (code, result))
        self.assert_retained(task, path)
        assert_session_history(self, self.store, task)

    def test_every_effect_crash_window_and_failed_outcome_never_replay(self):
        for index, boundary in enumerate(("before_unlock", "after_unlock", "after_remove", "after_ref", "outcome_commit")):
            with self.subTest(boundary=boundary):
                task, path = self.execute(key=str(index))
                plan = self.preview(task)
                manager = CleanupApply(self.runtime)
                effect = manager._effect
                calls = []
                def crash(preview, lease, snapshot, *args):
                    calls.append(args)
                    if boundary == "before_unlock":
                        raise SystemExit(78)
                    result = effect(preview, lease, snapshot, *args)
                    if ((boundary == "after_unlock" and args[:2] == ("worktree", "unlock")) or
                            (boundary == "after_remove" and args[:2] == ("worktree", "remove")) or
                            (boundary == "after_ref" and args[0] == "update-ref")):
                        raise SystemExit(78)
                    return result
                event = self.store._event
                def fail_outcome(db, task_id, kind, *args, **kwargs):
                    if boundary == "outcome_commit" and kind == "workspace.cleanup_removed":
                        raise SystemExit(79)
                    return event(db, task_id, kind, *args, **kwargs)
                with patch.object(manager, "_effect", side_effect=crash), patch.object(self.store, "_event", side_effect=fail_outcome), self.assertRaises(SystemExit):
                    manager.apply(task, plan["plan_id"])
                self.assertEqual(self.store.get(task)["workspace"]["cleanup"]["state"], "dispatching")
                before = self.files()
                with patch.object(CleanupApply, "_effect", side_effect=AssertionError("must not repeat")):
                    record = manager.apply(task, plan["plan_id"])
                    self.assertEqual(record["state"], "unknown")
                    self.assertEqual(manager.apply(task, plan["plan_id"]), record)
                self.assertEqual(before, self.files())
                self.assertEqual(len(calls), {"before_unlock":1,"after_unlock":1,"after_remove":2,"after_ref":3,"outcome_commit":3}[boundary])
                self.assertEqual(path.exists(), boundary in ("before_unlock", "after_unlock"))
                assert_session_history(self, self.store, task)

    def test_bounded_git_failure_is_unknown_and_not_retried(self):
        task, path = self.execute()
        plan = self.preview(task)
        with patch.object(CleanupApply, "_effect", side_effect=GitInterrupted("Git timed out")) as effect:
            record = CleanupApply(self.runtime).apply(task, plan["plan_id"])
            self.assertEqual(record["state"], "unknown")
            self.assertEqual(CleanupApply(self.runtime).apply(task, plan["plan_id"]), record)
            self.assertEqual(effect.call_count, 1)
        self.assert_retained(task, path)

    def test_reference_resolution_change_between_intent_and_effect_is_preserved(self):
        task, path = self.execute()
        alias = self.root / "later-source"
        self.submit(key="racing-reference", repository=alias)
        plan = self.preview(task)
        manager = CleanupApply(self.runtime)
        execute = manager._execute
        def reference(*args):
            alias.symlink_to(path, target_is_directory=True)
            return execute(*args)
        with patch.object(manager, "_execute", side_effect=reference):
            result = manager.apply(task, plan["plan_id"])
        self.assertEqual(result["state"], "unknown")
        self.assert_retained(task, path)
        self.assertTrue((Path(self.store.get(task)["workspace"]["identity"]["git_dir"]) / "locked").exists())

    def test_edit_after_unlock_is_preserved(self):
        task, path = self.execute()
        plan = self.preview(task)
        manager = CleanupApply(self.runtime)
        effect = manager._effect
        def edit(preview, lease, snapshot, *args):
            result = effect(preview, lease, snapshot, *args)
            if args[:2] == ("worktree", "unlock"):
                (path / "precious.cache").write_text("edit after unlock\n")
            return result
        with patch.object(manager, "_effect", side_effect=edit):
            result = manager.apply(task, plan["plan_id"])
        self.assertEqual(result["state"], "unknown")
        self.assertEqual((path / "precious.cache").read_text(), "edit after unlock\n")
        self.assert_retained(task, path)

    def test_branch_compare_and_delete_rejects_revision_race(self):
        task, path = self.execute()
        plan = self.preview(task)
        manager = CleanupApply(self.runtime)
        effect = manager._effect
        # Create an unrelated commit before preview so other-ref evidence is stable.
        (self.repository / "file.txt").write_text("later source commit\n")
        self.commit(self.repository)
        revision = self.git.commit(self.repository, "HEAD")
        plan = self.preview(task)
        def change_ref(preview, lease, snapshot, *args):
            if args[0] == "update-ref":
                self.git.run(self.repository, "update-ref", "refs/heads/maxcode/" + task, revision)
            return effect(preview, lease, snapshot, *args)
        with patch.object(manager, "_effect", side_effect=change_ref):
            result = manager.apply(task, plan["plan_id"])
        self.assertEqual(result["state"], "unknown")
        self.assertFalse(path.exists())
        self.assertEqual(self.git.commit(self.repository, "refs/heads/maxcode/" + task), revision)

    def test_format_seven_migration_preserves_rows_and_is_atomic(self):
        task, path = self.execute()
        with self.store.database._transaction(write=True) as db:
            db.execute("ALTER TABLE runtime_tasks DROP COLUMN resource_limits")
            db.execute("ALTER TABLE runtime_tasks DROP COLUMN sandbox")
            db.execute("ALTER TABLE runtime_tasks DROP COLUMN candidate")
            db.execute("ALTER TABLE runtime_tasks DROP COLUMN acceptance")
            db.execute("ALTER TABLE runtime_tasks DROP COLUMN purged")
            db.execute("UPDATE runtime_format SET version = 7")
        before = self.database_contents()
        self.assertEqual(self.cli("workspace", "cleanup", task)[0], 8)
        self.assertEqual(self.cli("workspace", "cleanup", task, "--apply", "cleanup-v2-" + "0"*64)[0], 8)
        self.assertEqual(before, self.database_contents())
        with self.store.database._transaction(write=True) as db:
            db.execute("CREATE TRIGGER refuse_upgrade BEFORE UPDATE ON runtime_format BEGIN SELECT RAISE(ABORT, 'blocked'); END")
        blocked = self.database_contents()
        with self.assertRaises(StorageError):
            TaskStore(self.store.database.path)
        self.assertEqual(blocked, self.database_contents())
        with self.store.database._transaction(write=True) as db:
            db.execute("DROP TRIGGER refuse_upgrade")
        TaskStore(self.store.database.path)
        # Formats 9–14 add only the empty limits, sandbox, candidate,
        # acceptance and purged columns; every other row is unchanged.
        with sqlite3.connect(str(self.store.database.path)) as source, sqlite3.connect(":memory:") as copy:
            source.backup(copy)
            self.assertEqual(copy.execute("SELECT COUNT(*) FROM runtime_tasks WHERE resource_limits IS NOT NULL")
                             .fetchone()[0], 0)
            self.assertEqual(copy.execute("SELECT COUNT(*) FROM runtime_tasks WHERE sandbox IS NOT NULL")
                             .fetchone()[0], 0)
            copy.execute("ALTER TABLE runtime_tasks DROP COLUMN resource_limits")
            copy.execute("ALTER TABLE runtime_tasks DROP COLUMN sandbox")
            copy.execute("ALTER TABLE runtime_tasks DROP COLUMN candidate")
            copy.execute("ALTER TABLE runtime_tasks DROP COLUMN acceptance")
            copy.execute("ALTER TABLE runtime_tasks DROP COLUMN purged")
            after = list(copy.iterdump())
        self.assertEqual([x for x in before if not x.startswith('INSERT INTO "runtime_format"')],
                         [x for x in after if not x.startswith('INSERT INTO "runtime_format"')])
        assert_session_history(self, self.store, task)
        self.assert_retained(task, path)

    def test_missing_state_invalid_old_ids_and_different_attempt_have_no_effects(self):
        missing = self.root / "absent"
        self.assertEqual(self.cli("workspace", "cleanup", "task", "--apply", "cleanup-v2-" + "0"*64, directory=missing)[0], 1)
        self.assertFalse(missing.exists())
        task, path = self.execute()
        before = self.database_contents(), self.files()
        self.assertEqual(self.cli("workspace", "cleanup", task, "--apply", "cleanup-preview-v1-" + "0"*64)[0], 2)
        self.assertEqual(before, (self.database_contents(), self.files()))
        plan = self.preview(task)
        self.assertEqual(self.apply_cli(task, plan)[0], 0)
        self.assertEqual(self.cli("workspace", "cleanup", task, "--apply", "cleanup-v2-" + "0"*64)[0], 11)

    def test_commit_failures_before_effect_and_after_removal_preserve_uncertainty(self):
        for index, failures in enumerate(({1}, {2}, {2, 3})):
            with self.subTest(failures=failures):
                task, path = self.execute(key=str(index))
                plan = self.preview(task)
                transaction = self.store.database._transaction
                writes = 0
                @contextmanager
                def fail_commit(write=False):
                    nonlocal writes
                    if write:
                        writes += 1
                    this_write = writes if write else None
                    with transaction(write=write) as db:
                        yield db
                        if this_write in failures:
                            raise StorageError("injected commit failure")
                manager = CleanupApply(self.runtime)
                with patch.object(self.store.database, "_transaction", side_effect=fail_commit):
                    if failures in ({1}, {2, 3}):
                        with self.assertRaises(StorageError):
                            manager.apply(task, plan["plan_id"])
                    else:
                        self.assertEqual(manager.apply(task, plan["plan_id"])["state"], "unknown")
                if 1 in failures:
                    self.assertNotIn("cleanup", self.store.get(task)["workspace"])
                    self.assert_retained(task, path)
                else:
                    self.assertFalse(path.exists())
                    with patch.object(CleanupApply, "_effect", side_effect=AssertionError("no retry")):
                        self.assertEqual(manager.apply(task, plan["plan_id"])["state"], "unknown")
                assert_session_history(self, self.store, task)

    def test_hard_process_exit_at_real_effect_boundaries_and_acknowledgment_loss(self):
        script = '''
import json, os, sys
from harness_runtime.control import Runtime
from harness_runtime.workspace_apply import CleanupApply
state, task, plan, stop, log = sys.argv[1:]
manager = CleanupApply(Runtime(state))
effect = manager._effect
def tracked(preview, lease, snapshot, *args):
    label = args[1] if args[0] == "worktree" else "ref"
    with open(log, "a") as stream:
        stream.write(label + "\\n")
        stream.flush()
        os.fsync(stream.fileno())
    if stop == "before_unlock":
        os._exit(77)
    result = effect(preview, lease, snapshot, *args)
    if stop == "after_" + label:
        os._exit(77)
    return result
manager._effect = tracked
result = manager.apply(task, plan)
if stop == "ack":
    os._exit(77)
print(json.dumps(result))
'''
        for index, boundary in enumerate(("before_unlock", "after_unlock", "after_remove", "after_ref", "ack")):
            with self.subTest(boundary=boundary):
                task, path = self.execute(key=str(index))
                plan = self.preview(task)
                log = self.root / (boundary + ".log")
                child = subprocess.run([sys.executable, "-c", script, str(self.runtime.directory), task,
                                        plan["plan_id"], boundary, str(log)], env=child_environment(),
                                       capture_output=True, timeout=60)
                self.assertEqual(child.returncode, 77, child.stderr)
                before = self.files(), log.read_bytes()
                code, response = self.apply_cli(task, plan)
                self.assertEqual(code, 0 if boundary == "ack" else 7, response)
                self.assertEqual(self.apply_cli(task, plan), (code, response))
                self.assertEqual(before, (self.files(), log.read_bytes()))
                self.assertEqual(log.read_text().splitlines(), ["unlock"] if boundary in ("before_unlock", "after_unlock")
                                 else ["unlock", "remove"] if boundary == "after_remove" else ["unlock", "remove", "ref"])
                self.assertEqual(path.exists(), boundary in ("before_unlock", "after_unlock"))
                assert_session_history(self, self.store, task)

    def test_concurrent_request_cannot_dispatch_twice(self):
        task, path = self.execute()
        plan = self.preview(task)
        ready, release, log = (self.root / name for name in ("ready", "release", "effects"))
        script = '''
import json, sys, time
from pathlib import Path
from harness_runtime.control import Runtime
from harness_runtime.workspace_apply import CleanupApply
state, task, plan, ready, release, log = sys.argv[1:]
manager = CleanupApply(Runtime(state))
execute, effect = manager._execute, manager._effect
def paused(*args):
    Path(ready).touch()
    deadline = time.monotonic() + 30
    while not Path(release).exists():
        if time.monotonic() > deadline:
            raise RuntimeError("test release timed out")
        time.sleep(.01)
    return execute(*args)
def tracked(preview, lease, snapshot, *args):
    with open(log, "a") as stream:
        stream.write(args[0] + " " + args[1] + "\\n")
    return effect(preview, lease, snapshot, *args)
manager._execute, manager._effect = paused, tracked
print(json.dumps(manager.apply(task, plan)))
'''
        child = subprocess.Popen([sys.executable, "-c", script, str(self.runtime.directory), task, plan["plan_id"],
                                  str(ready), str(release), str(log)], env=child_environment(),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.children.append(child)
        deadline = time.monotonic() + 60
        try:
            while not ready.exists() and time.monotonic() < deadline:
                self.assertIsNone(child.poll())
                time.sleep(.01)
            self.assertTrue(ready.exists())
            self.assertEqual(self.apply_cli(task, plan)[0], 11)
            self.assert_retained(task, path)
        finally:
            release.touch()
            out, err = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 0, err)
        receipt = json.loads(out)
        self.assertEqual(receipt["state"], "removed")
        self.assertEqual(CleanupApply(self.runtime).apply(task, plan["plan_id"]), receipt)
        self.assertEqual(log.read_text().splitlines(), ["worktree unlock", "worktree remove", "update-ref --no-deref"])

    def test_effect_requires_live_lease_and_fork_cannot_inherit_authority(self):
        task, path = self.execute()
        plan = self.preview(task)
        snapshot = self.store.get(task)
        manager, preview = CleanupApply(self.runtime), CleanupPreview(self.runtime)
        with owner_lock(self.runtime.directory, snapshot["run_id"]) as lease:
            child = os.fork()
            if child == 0:
                try:
                    manager._effect(preview, lease, snapshot, "worktree", "unlock", str(path))
                except CleanupUnconfirmed:
                    os._exit(0)
                os._exit(1)
            _, status = os.waitpid(child, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
        with self.assertRaises(CleanupUnconfirmed):
            manager._effect(preview, lease, snapshot, "worktree", "unlock", str(path))
        self.assertEqual(plan, self.preview(task))

    def test_content_scan_bounds_special_files_and_private_metadata_block(self):
        task, path = self.execute()
        clean = self.preview(task)
        fifo = path / "fifo"
        os.mkfifo(fifo)
        blocked = self.preview(task)
        self.assertIn("content_unconfirmed", self.codes(blocked))
        self.assertEqual(self.apply_cli(task, blocked)[0], 11)
        fifo.unlink()
        with patch("harness_runtime.workspace_content.BYTE_LIMIT", 1):
            blocked = CleanupPreview(self.runtime).preview(task)["cleanup"]
        self.assertIn("content_unconfirmed", self.codes(blocked))
        if sys.platform == "darwin":
            subprocess.run(["/usr/bin/xattr", "-w", "user.maxcode", "retained metadata", str(path / "file.txt")], check=True)
        else:
            os.setxattr(path / "file.txt", "user.maxcode", b"retained metadata", follow_symlinks=False)
        blocked = self.preview(task)
        self.assertIn("content_unconfirmed", self.codes(blocked))
        self.assertEqual(self.apply_cli(task, blocked)[0], 11)
        if sys.platform == "darwin":
            value = subprocess.check_output(["/usr/bin/xattr", "-p", "user.maxcode", str(path / "file.txt")])
            self.assertEqual(value.rstrip(b"\n"), b"retained metadata")
            subprocess.run(["/usr/bin/xattr", "-d", "user.maxcode", str(path / "file.txt")], check=True)
        else:
            self.assertEqual(os.getxattr(path / "file.txt", "user.maxcode"), b"retained metadata")
            os.removexattr(path / "file.txt", "user.maxcode")
        nested = path / "deep" / "child"
        nested.mkdir(parents=True)
        with patch("harness_runtime.workspace_content.DEPTH_LIMIT", 1):
            blocked = CleanupPreview(self.runtime).preview(task)["cleanup"]
        self.assertIn("content_unconfirmed", self.codes(blocked))
        nested.rmdir()
        nested.parent.rmdir()
        private = Path(self.store.get(task)["workspace"]["identity"]["git_dir"]) / "private-user-data"
        private.write_text("keep this worktree metadata\n")
        blocked = self.preview(task)
        self.assertIn("private_git_state", self.codes(blocked))
        self.assertEqual(self.apply_cli(task, clean)[0], 11)
        self.assertEqual(self.apply_cli(task, blocked)[0], 11)
        self.assertEqual(private.read_text(), "keep this worktree metadata\n")

    def test_final_transaction_excludes_new_retained_references_until_outcome(self):
        task, path = self.execute()
        plan = self.preview(task)
        started, observed = self.root / "writer-started", self.root / "writer-observed"
        script = '''
import json, sys
from pathlib import Path
from harness_runtime.control import Runtime
from harness_runtime.git_workspace import workspace_request
from harness_runtime.store import fixture_config
from harness_state import Conflict
state, task, path, started, observed = sys.argv[1:]
Path(started).touch()
runtime = Runtime(state)
before = runtime.store.get(task)["workspace"]["cleanup"]["state"]
try:
    runtime.store.submit(fixture_config(), idempotency_key="concurrent-retention", workspace_request=workspace_request(path))
except Conflict:
    Path(observed).write_text(before + ":blocked")
else:
    Path(observed).write_text("unexpected admission")
'''
        manager = CleanupApply(self.runtime)
        effect = manager._effect
        children = []
        def concurrent(preview, lease, snapshot, *args):
            if args[:2] == ("worktree", "unlock"):
                child = subprocess.Popen([sys.executable, "-c", script, str(self.runtime.directory), task, str(path),
                                          str(started), str(observed)], env=child_environment(),
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self.children.append(child)
                children.append(child)
                deadline = time.monotonic() + 60
                while not started.exists() and time.monotonic() < deadline:
                    self.assertIsNone(child.poll())
                    time.sleep(.01)
                self.assertTrue(started.exists())
                self.assertFalse(observed.exists())
                # WAL readers still see the committed intent while this writer
                # cannot insert a new retained reference into our effect window.
                self.assertEqual(self.store.get(task)["workspace"]["cleanup"]["state"], "dispatching")
            return effect(preview, lease, snapshot, *args)
        with patch.object(manager, "_effect", side_effect=concurrent):
            record = manager.apply(task, plan["plan_id"])
        self.assertEqual(record["state"], "removed")
        out, err = children[0].communicate(timeout=60)
        self.assertEqual(children[0].returncode, 0, err)
        self.assertEqual(out, b"")
        self.assertEqual(observed.read_text(), "removed:blocked")

    def test_closed_terminal_can_cleanup_without_losing_output_or_input_receipts(self):
        task = self.submit(config=terminal_config(lifetime_seconds=1))
        child = self.runtime.launch(task)
        self.children.append(child)
        self.assertEqual(child.wait(timeout=60), 0)
        state = self.store.get(task)
        self.assertEqual(state["terminal"]["state"], "closed")
        plan = self.preview(task)
        self.assertEqual(self.apply_cli(task, plan)[0], 0)
        self.assertEqual(self.store.get(task)["terminal"], state["terminal"])
        self.assertEqual(self.store.get(task)["output"], state["output"])
        assert_session_history(self, self.store, task)

    @unittest.skipUnless(sys.platform == "linux", "Linux subreaper evidence")
    def test_confirmed_linux_scope_cleanup_and_unknown_scope_retention(self):
        task = self.submit(scope="linux_subreaper")
        child = self.runtime.launch(task)
        self.children.append(child)
        self.assertEqual(child.wait(timeout=60), 0)
        plan = self.preview(task)
        self.assertEqual(self.apply_cli(task, plan)[0], 0)
        assert_session_history(self, self.store, task)
        task = self.submit(key="unknown", scope="linux_subreaper")
        child = self.runtime.launch(task)
        self.children.append(child)
        self.assertEqual(child.wait(timeout=60), 0)
        with self.store.database._transaction(write=True) as db:
            scope = {"mode":"linux_subreaper", "state":"unknown", "reason_code":"test_unknown_scope"}
            db.execute("UPDATE runtime_tasks SET execution_scope = ? WHERE task_id = ?", (json.dumps(scope), task))
        plan = self.preview(task)
        self.assertEqual(self.apply_cli(task, plan)[0], 7)
        self.assertTrue(Path(self.store.get(task)["workspace"]["plan"]["path"]).exists())

    def test_symbolic_reference_and_other_worktree_dependence_block_apply(self):
        task, path = self.execute()
        plan = self.preview(task)
        branch = "refs/heads/maxcode/" + task
        self.git.run(self.repository, "symbolic-ref", "refs/heads/keep-task", branch)
        self.assertEqual(self.apply_cli(task, plan)[0], 11)
        self.assertEqual(self.apply_cli(task, self.preview(task))[0], 11)
        self.git.run(self.repository, "symbolic-ref", "--delete", "refs/heads/keep-task")
        other_path = self.root / "other-checkout"
        self.git.run(self.repository, "worktree", "add", "--force", str(other_path), branch.removeprefix("refs/heads/"))
        self.assertEqual(self.apply_cli(task, self.preview(task))[0], 11)
        self.assertTrue(other_path.exists())
        self.assert_retained(task, path)

    def test_durable_reservations_block_new_dependencies_and_uncertain_imports(self):
        task, path = self.execute()
        plan = self.preview(task)
        with patch.object(CleanupApply, "_execute", side_effect=SystemExit(77)), self.assertRaises(SystemExit):
            CleanupApply(self.runtime).apply(task, plan["plan_id"])
        snapshot, artifacts = fixture()
        for state in ("dispatching", "unknown"):
            self.assertEqual(self.store.get(task)["workspace"]["cleanup"]["state"], state)
            before = self.database_contents()
            for source in (path, path / "nested", Path(self.store.get(task)["workspace"]["identity"]["git_dir"])):
                with self.assertRaises(Conflict):
                    self.submit(key="dependent", repository=source)
            with self.assertRaises(Conflict):
                self.store.database.create(snapshot, artifacts=artifacts, idempotency_key="opaque-import")
            self.assertEqual(self.database_contents(), before)
            CleanupApply(self.runtime).apply(task, plan["plan_id"])
        # Unrelated ordinary work is still admissible.
        self.submit(key="unrelated")
        self.runtime = Runtime(self.root / "completed-state")
        self.store = self.runtime.store
        task, path = self.execute(key="removed")
        self.assertEqual(self.apply_cli(task, self.preview(task))[0], 0)
        # A completed reservation protects recreated paths from accidental use.
        path.mkdir()
        with self.assertRaises(Conflict):
            self.submit(key="removed-dependent", repository=path)
        self.store.database.create(snapshot, artifacts=artifacts, idempotency_key="import-after-completion")

    def test_case_aliased_retained_sources_and_cleanup_reservations_are_blocked(self):
        task, path = self.execute()
        plan = self.preview(task)
        alias = path.with_name(path.name.upper())
        if alias.exists():
            self.assertTrue(path.samefile(alias))
        self.submit(key="case-dependent", repository=alias)
        blocked = self.preview(task)
        self.assertIn("workspace_referenced", self.codes(blocked))
        self.assertEqual(self.apply_cli(task, plan)[0], 11)
        self.assertEqual(self.apply_cli(task, blocked)[0], 11)
        self.assert_retained(task, path)
        # A separate database has no retained dependency, so admit its intent
        # and test the durable reservation against case variants after death.
        self.runtime = Runtime(self.root / "case-state")
        self.store = self.runtime.store
        task, path = self.execute(key="reserved")
        plan = self.preview(task)
        with patch.object(CleanupApply, "_execute", side_effect=SystemExit(77)), self.assertRaises(SystemExit):
            CleanupApply(self.runtime).apply(task, plan["plan_id"])
        for source in (path.with_name(path.name.upper()), path.with_name(path.name.upper()) / "child"):
            with self.assertRaises(Conflict):
                self.submit(key="case-reserved", repository=source)
        self.assert_retained(task, path)
