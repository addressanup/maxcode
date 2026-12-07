"""Tests for #1 (Auto-fix `--until-pass`) and #6 (`maxcode pr` with verified proof)."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness_state import Conflict
from harness_runtime import codex_adapter, session_inference, ux_cli
from harness_runtime.control import Runtime
from harness_runtime.git_workspace import Git


class AutofixAndPrTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="maxcode-autofix-pr-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.cred_root = self.root / "creds"
        self.cred_root.mkdir()
        self.repo = self.root / "demo-repo"
        self.repo.mkdir()
        git = Git()
        git.run(self.repo, "init", "-q")
        git.run(self.repo, "config", "user.name", "Test Dev")
        git.run(self.repo, "config", "user.email", "dev@example.invalid")
        (self.repo / "calc.txt").write_text("init\n", encoding="utf-8")
        git.run(self.repo, "add", "--all")
        git.run(self.repo, "-c", "commit.gpgSign=false", "commit", "-qm", "initial")

    def _run_ux(self, argv, *, prompt_fn=None):
        out, err = io.StringIO(), io.StringIO()
        code = ux_cli.main(
            ["--state-dir", str(self.state), *argv],
            out=out,
            err=err,
            prompt_fn=prompt_fn or (lambda _q: "n"),
            credential_root=self.cred_root,
        )
        return code, out.getvalue(), err.getvalue()

    def _make_stateful_codex(self, body_python: str) -> str:
        path = self.root / "codex-stub"
        script = (
            "#!" + sys.executable + "\n"
            "import json, pathlib, sys\n"
            "if '--version' in sys.argv:\n"
            "    print('codex-cli %s'); sys.exit(0)\n"
            "prompt = sys.argv[-1]\n"
            "%s\n"
            "events = [\n"
            "    {'type': 'thread.started', 'thread_id': 'thread-auto'},\n"
            "    {'type': 'turn.started'},\n"
            "    {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': msg}},\n"
            "    {'type': 'turn.completed'},\n"
            "]\n"
            "for ev in events:\n"
            "    print(json.dumps(ev), flush=True)\n"
        ) % (codex_adapter.TESTED_VERSION, body_python)
        path.write_text(script, encoding="utf-8")
        path.chmod(0o755)
        return str(path)

    def test_until_pass_retries_in_same_worktree_and_applies_combined_fix(self):
        # Attempt 1 writes "step1\n" (fails check expecting "step1\nstep2\n").
        # Attempt 2 sees verification failure feedback + step1 already on disk, appends "step2\n".
        body = (
            "p = pathlib.Path('calc.txt')\n"
            "if 'Verification failure feedback' not in prompt:\n"
            "    p.write_text('step1\\n', encoding='utf-8')\n"
            "    msg = 'Attempt 1 wrote step1.'\n"
            "else:\n"
            "    assert p.read_text(encoding='utf-8') == 'step1\\n', p.read_text()\n"
            "    p.write_text(p.read_text(encoding='utf-8') + 'step2\\n', encoding='utf-8')\n"
            "    msg = 'Attempt 2 fixed the failure.'\n"
        )
        binary = self._make_stateful_codex(body)
        discovered = {
            "available": True, "compatible": True, "path": binary,
            "version": codex_adapter.TESTED_VERSION, "error_code": None,
        }
        check_cmd = (
            '%s -c "from pathlib import Path; text = Path(\'calc.txt\').read_text(); '
            'assert text == \'step1\\nstep2\\n\', f\'got {text!r}\'"' % sys.executable
        )
        with mock.patch.object(codex_adapter, "discover", return_value=discovered):
            code, out, err = self._run_ux([
                "--repo", str(self.repo),
                "--engine", "codex",
                "--check", check_cmd,
                "--until-pass",
                "--max-retries", "2",
                "--yes",
                "Make calc.txt contain step1 and step2",
            ])
        self.assertEqual(code, 0, out + err)
        self.assertIn("Attempt 1 wrote step1.", out)
        self.assertIn("sending failure output back to codex", out)
        self.assertIn("Attempt 2 fixed the failure.", out)
        self.assertIn("tests passed", out)
        self.assertIn("Applied 1 file(s)", out)
        self.assertEqual((self.repo / "calc.txt").read_text(encoding="utf-8"), "step1\nstep2\n")
        # Single task ID handled both attempts!
        runtime = Runtime(self.state)
        self.assertEqual(len(runtime.store.list_tasks()), 1)

    def test_until_pass_stops_after_max_retries_without_touching_repo(self):
        body = (
            "pathlib.Path('calc.txt').write_text('still-bad\\n', encoding='utf-8')\n"
            "msg = 'Tried again.'\n"
        )
        binary = self._make_stateful_codex(body)
        discovered = {
            "available": True, "compatible": True, "path": binary,
            "version": codex_adapter.TESTED_VERSION, "error_code": None,
        }
        check_cmd = '%s -c "import sys; print(\'expected ok\'); sys.exit(1)"' % sys.executable
        with mock.patch.object(codex_adapter, "discover", return_value=discovered):
            code, out, _ = self._run_ux([
                "--repo", str(self.repo),
                "--engine", "codex",
                "--check", check_cmd,
                "--max-retries", "1",
                "--yes",
                "Try fixing calc.txt",
            ])
        self.assertEqual(code, 1)
        self.assertIn("attempt 1/2", out)
        self.assertIn("attempt 2/2", out)
        self.assertEqual((self.repo / "calc.txt").read_text(encoding="utf-8"), "init\n")

    def test_until_pass_without_check_command_fails_helpfully(self):
        binary = self._make_stateful_codex("msg = 'ok'")
        discovered = {
            "available": True, "compatible": True, "path": binary,
            "version": codex_adapter.TESTED_VERSION, "error_code": None,
        }
        with mock.patch.object(codex_adapter, "discover", return_value=discovered):
            code, _out, err = self._run_ux([
                "--repo", str(self.repo),
                "--engine", "codex",
                "--no-check",
                "--until-pass",
                "Fix something",
            ])
        self.assertEqual(code, 1)
        self.assertIn("--until-pass needs a test check command", err)

    def test_pr_dry_run_preserves_dirty_user_tree_and_includes_proof(self):
        binary = self._make_stateful_codex(
            "pathlib.Path('calc.txt').write_text('verified-ok\\n', encoding='utf-8')\n"
            "msg = 'Fixed calc.'\n"
        )
        discovered = {
            "available": True, "compatible": True, "path": binary,
            "version": codex_adapter.TESTED_VERSION, "error_code": None,
        }
        check_cmd = (
            '%s -c "from pathlib import Path; assert Path(\'calc.txt\').read_text() == \'verified-ok\\n\'"'
            % sys.executable
        )
        with mock.patch.object(codex_adapter, "discover", return_value=discovered):
            code, out, err = self._run_ux([
                "--repo", str(self.repo),
                "--engine", "codex",
                "--check", check_cmd,
                "--no-apply",
                "Fix calculation bug",
            ])
        self.assertEqual(code, 0, out + err)

        # Put unrelated dirty edits in the user's live repo before running `maxcode pr`.
        (self.repo / "calc.txt").write_text("my-local-wip\n", encoding="utf-8")
        (self.repo / "wip.txt").write_text("do-not-touch\n", encoding="utf-8")

        pr_code, pr_out, pr_err = self._run_ux(["pr", "--dry-run", "--title", "Fix calculation bug"])
        self.assertEqual(pr_code, 0, pr_out + pr_err)
        self.assertIn("PR Dry Run (nothing pushed)", pr_out)
        self.assertIn("maxcode/fix-calculation-bug-", pr_out)
        self.assertIn("## Verification proof", pr_out)
        self.assertIn("**PASS**", pr_out)
        self.assertIn("Verified candidate `candidate-", pr_out)

        # User's local dirty repo and branch list stay completely untouched!
        self.assertEqual((self.repo / "calc.txt").read_text(encoding="utf-8"), "my-local-wip\n")
        self.assertEqual((self.repo / "wip.txt").read_text(encoding="utf-8"), "do-not-touch\n")
        branches = subprocess.run(
            ["git", "-C", str(self.repo), "branch", "--list", "maxcode/fix-*"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual(branches, "")

    def test_pr_pushes_branch_and_calls_gh_pr_create_without_touching_local_tree(self):
        # Set up a real local bare origin remote!
        bare = self.root / "origin.git"
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", str(bare)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "push", "-qu", "origin", "HEAD"], check=True)

        binary = self._make_stateful_codex(
            "pathlib.Path('calc.txt').write_text('pr-ready\\n', encoding='utf-8')\n"
            "msg = 'Ready for PR.'\n"
        )
        discovered = {
            "available": True, "compatible": True, "path": binary,
            "version": codex_adapter.TESTED_VERSION, "error_code": None,
        }
        check_cmd = (
            '%s -c "from pathlib import Path; assert Path(\'calc.txt\').read_text() == \'pr-ready\\n\'"'
            % sys.executable
        )
        with mock.patch.object(codex_adapter, "discover", return_value=discovered):
            code, out, err = self._run_ux([
                "--repo", str(self.repo),
                "--engine", "codex",
                "--check", check_cmd,
                "--no-apply",
                "Ship PR fix",
            ])
        self.assertEqual(code, 0, out + err)

        # Fake `gh` CLI capturing args and body file content.
        gh_log = self.root / "gh-call.json"
        fake_bin = self.root / "fake-bin"
        fake_bin.mkdir()
        fake_gh = fake_bin / "gh"
        fake_gh.write_text(
            "#!" + sys.executable + "\n"
            "import json, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "body = ''\n"
            "if '--body-file' in args:\n"
            "    body = pathlib.Path(args[args.index('--body-file') + 1]).read_text(encoding='utf-8')\n"
            "pathlib.Path(%r).write_text(json.dumps({'args': args, 'body': body}), encoding='utf-8')\n"
            "print('https://github.com/example/repo/pull/42')\n" % str(gh_log),
            encoding="utf-8",
        )
        fake_gh.chmod(0o755)

        with mock.patch.dict(os.environ, {"PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", "")}):
            pr_code, pr_out, pr_err = self._run_ux([
                "pr", "--branch", "maxcode/test-pr", "--base", "main", "--draft",
            ])
        self.assertEqual(pr_code, 0, pr_out + pr_err)
        self.assertIn("https://github.com/example/repo/pull/42", pr_out)

        gh_data = json.loads(gh_log.read_text(encoding="utf-8"))
        self.assertIn("--draft", gh_data["args"])
        self.assertIn("--base", gh_data["args"])
        self.assertIn("maxcode/test-pr", gh_data["args"])
        self.assertIn("**PASS**", gh_data["body"])

        # Confirm the branch actually landed on the bare origin remote with the committed fix!
        remote_show = subprocess.run(
            ["git", "--git-dir", str(bare), "show", "refs/heads/maxcode/test-pr:calc.txt"],
            capture_output=True, text=True, check=True,
        ).stdout
        self.assertEqual(remote_show, "pr-ready\n")
        # User's own working directory stayed untouched!
        self.assertEqual((self.repo / "calc.txt").read_text(encoding="utf-8"), "init\n")

    def test_append_user_message_and_retry_guards(self):
        runtime = Runtime(self.state)
        # Verify canonical session append_user_message commits cleanly.
        session = session_inference.create(
            runtime.store.database,
            session_id="session-retry-1",
            task_id="task-retry-1",
            run_id="run-retry-1",
            task_request="Fix it",
            instructions=[("system", "Be careful.")],
            model_id="gpt-6.1-sol",
        )
        updated = session_inference.append_user_message(
            runtime.store.database,
            session["session_id"],
            "Test failed: assert 1 == 2",
            idempotency_key="fb-1",
        )
        self.assertEqual(len(updated["conversation"]["messages"]), 2)
        self.assertEqual(updated["conversation"]["messages"][-1]["role"], "user")
        self.assertEqual(updated["state_version"], session["state_version"] + 1)

        # retry_for_fix refuses a task whose verification already passed.
        binary = self._make_stateful_codex("pathlib.Path('calc.txt').write_text('ok\\n'); msg='ok'")
        discovered = {
            "available": True, "compatible": True, "path": binary,
            "version": codex_adapter.TESTED_VERSION, "error_code": None,
        }
        check_cmd = '%s -c "from pathlib import Path; assert Path(\'calc.txt\').read_text() == \'ok\\n\'"' % sys.executable
        with mock.patch.object(codex_adapter, "discover", return_value=discovered):
            code, _, _ = self._run_ux([
                "--repo", str(self.repo), "--engine", "codex",
                "--check", check_cmd, "--no-apply", "Pass first try",
            ])
        self.assertEqual(code, 0)
        tid = runtime.store.list_tasks()[0]["task_id"]
        with self.assertRaises(Conflict):
            runtime.store.retry_for_fix(tid, "retry anyway", idempotency_key="bad-retry")


if __name__ == "__main__":
    unittest.main()
