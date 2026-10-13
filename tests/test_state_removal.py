"""P3 state removal: preview, blockers, owned-only deletion."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import harness_runtime
from harness_state import Conflict
from harness_runtime import credentials, state_removal
from harness_runtime.control import Runtime, service_lock
from harness_runtime.store import fixture_config

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_providers import invoke, valid_cli


@unittest.skipUnless(sys.platform in ("linux", "darwin"), "POSIX diagnostic runtime")
class StateRemovalTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.runtime = Runtime(self.directory.name)
        self.store = self.runtime.store
        self.config_root = tempfile.TemporaryDirectory()
        patcher = patch.object(harness_runtime.credentials, "config_directory",
                               return_value=Path(self.config_root.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        # state_removal bound the name at import time; patch it too.
        patcher = patch.object(harness_runtime.state_removal, "config_directory",
                               return_value=Path(self.config_root.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        os.makedirs(self.directory.name, exist_ok=True)
        self.directory.cleanup()
        self.config_root.cleanup()

    def _credential(self, store="file"):
        return credentials.add_key("openai", "sk-test-" + "x" * 32, store=store,
                                   root=self.config_root.name)

    def test_missing_directory_reports_nothing_to_remove(self):
        plan = state_removal.preview(self.directory.name + "/absent")
        self.assertFalse(plan["exists"])
        applied = state_removal.apply(self.directory.name + "/absent")
        self.assertEqual((applied["removed"], applied["reason"]), (False, "no_state_directory"))

    def test_preview_lists_owned_content_without_writing(self):
        task = self.store.submit(fixture_config(steps=1), idempotency_key="a")["snapshot"]["task_id"]
        self.store.cancel(task, idempotency_key="c")
        plan = state_removal.preview(self.directory.name)
        self.assertTrue(plan["exists"])
        self.assertEqual(plan["tasks"], 1)
        self.assertIn("state.sqlite3", plan["files"])
        self.assertEqual(plan["blockers"], [])
        self.assertTrue((self.runtime.directory / "state.sqlite3").exists())

    def test_active_and_held_work_block_removal(self):
        self.store.submit(fixture_config(steps=5), idempotency_key="a")
        plan = state_removal.preview(self.directory.name)
        self.assertIn("active_runs", {b["code"] for b in plan["blockers"]})
        with self.assertRaises(Conflict):
            state_removal.apply(self.directory.name)
        self.store.cancel(self.store.list_tasks()[0]["task_id"], idempotency_key="c")
        with service_lock(self.runtime.directory) as acquired:
            self.assertTrue(acquired)
            plan = state_removal.preview(self.directory.name)
            self.assertIn("lock_held", {b["code"] for b in plan["blockers"]})
            with self.assertRaises(Conflict):
                state_removal.apply(self.directory.name)
        self.assertTrue((self.runtime.directory / "state.sqlite3").exists())

    def test_apply_removes_owned_files_and_empty_directory(self):
        task = self.store.submit(fixture_config(steps=1), idempotency_key="a")["snapshot"]["task_id"]
        self.store.cancel(task, idempotency_key="c")
        backup = self.runtime.directory / "state.pre-format-9.sqlite3"
        backup.write_bytes(b"backup")
        result = state_removal.apply(self.directory.name)
        self.assertTrue(result["removed"])
        self.assertTrue(result["directory_removed"])
        self.assertIn("state.pre-format-9.sqlite3", result["removed_entries"])
        self.assertFalse(self.runtime.directory.exists())

    def test_foreign_files_are_preserved_and_reported(self):
        task = self.store.submit(fixture_config(steps=1), idempotency_key="a")["snapshot"]["task_id"]
        self.store.cancel(task, idempotency_key="c")
        foreign = self.runtime.directory / "keep-me.txt"
        foreign.write_text("user content")
        result = state_removal.apply(self.directory.name)
        self.assertTrue(result["removed"])
        self.assertFalse(result["directory_removed"])
        self.assertEqual(result["foreign"], ["keep-me.txt"])
        self.assertEqual(foreign.read_text(), "user content")

    def test_retained_workspaces_block_until_flagged(self):
        task = self.store.submit(fixture_config(steps=1), idempotency_key="a")["snapshot"]["task_id"]
        self.store.cancel(task, idempotency_key="c")
        workspace = self.runtime.directory / "workspaces" / "task-ws"
        workspace.mkdir(parents=True)
        (workspace / "work.txt").write_text("unintegrated")
        plan = state_removal.preview(self.directory.name)
        self.assertEqual(plan["workspaces"], ["task-ws"])
        self.assertIn("retained_workspaces", {b["code"] for b in plan["blockers"]})
        with self.assertRaises(Conflict):
            state_removal.apply(self.directory.name)
        self.assertTrue((workspace / "work.txt").exists())
        result = state_removal.apply(self.directory.name, remove_workspaces=True)
        self.assertTrue(result["removed"])
        self.assertIn("workspaces/task-ws", result["removed_entries"])
        self.assertFalse(self.runtime.directory.exists())

    def test_credentials_are_independent_and_fail_closed(self):
        self._credential()
        task = self.store.submit(fixture_config(steps=1), idempotency_key="a")["snapshot"]["task_id"]
        self.store.cancel(task, idempotency_key="c")
        plan = state_removal.preview(self.directory.name)
        self.assertEqual(plan["credential_profiles"], 1)
        result = state_removal.apply(self.directory.name)
        self.assertTrue(result["removed"])
        self.assertEqual(result["credentials_removed"], 0)
        self.assertEqual(len(credentials.status(root=self.config_root.name)["profiles"]), 1)
        # A fresh state dir for the credential-removal pass.
        state = tempfile.TemporaryDirectory()
        Runtime(state.name)
        result = state_removal.apply(state.name, remove_credentials=True)
        self.assertTrue(result["removed"])
        self.assertEqual(result["credentials_removed"], 1)
        # status() would recreate the empty store directory — check before it.
        self.assertFalse((Path(self.config_root.name) / "credentials").exists())
        self.assertEqual(credentials.status(root=self.config_root.name)["profiles"], [])
        state.cleanup()

    def test_cli_preview_and_apply_validate_against_schema(self):
        task = self.store.submit(fixture_config(steps=1), idempotency_key="a")["snapshot"]["task_id"]
        self.store.cancel(task, idempotency_key="c")
        code, response = invoke(["--state-dir", self.directory.name, "state", "remove"])
        valid_cli(response)
        self.assertEqual(code, 0)
        self.assertTrue(response["result"]["state_removal"]["exists"])
        code, response = invoke(["--state-dir", self.directory.name, "state", "remove", "--apply"])
        valid_cli(response)
        self.assertEqual(code, 0)
        self.assertTrue(response["result"]["state_removal"]["removed"])

    def test_cli_apply_blocked_by_active_run_exits_conflict(self):
        self.store.submit(fixture_config(steps=5), idempotency_key="a")
        code, response = invoke(["--state-dir", self.directory.name, "state", "remove", "--apply"])
        valid_cli(response)
        self.assertEqual(code, 11)
        self.assertIn("active_runs", response["error"]["message"])
        self.store.cancel(self.store.list_tasks()[0]["task_id"], idempotency_key="c")


if __name__ == "__main__":
    unittest.main()
