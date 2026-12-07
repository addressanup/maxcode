"""End-to-end tests for `maxcode parallel` multi-task execution."""

from __future__ import annotations

import io
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness_runtime import codex_adapter, ux_cli


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Maxcode Parallel Test")
    _git(path, "config", "user.email", "parallel@maxcode.invalid")
    _git(path, "config", "commit.gpgSign", "false")
    (path / "shared.py").write_text("VALUE = 0\n", encoding="utf-8")
    (path / "solo.py").write_text("SOLO = 0\n", encoding="utf-8")
    (path / "alpha.py").write_text("ALPHA = 0\n", encoding="utf-8")
    (path / "beta.py").write_text("BETA = 0\n", encoding="utf-8")
    (path / "gamma.py").write_text("GAMMA = 0\n", encoding="utf-8")
    (path / "check.py").write_text(
        "import alpha, beta, gamma, shared, solo\n"
        "assert alpha.ALPHA >= 0\n"
        "assert beta.BETA >= 0\n"
        "assert gamma.GAMMA >= 0\n"
        "assert shared.VALUE >= 0\n"
        "assert solo.SOLO >= 0\n"
        "if getattr(beta, 'NEEDS_FIX', False):\n"
        "    raise AssertionError('beta still needs fix')\n"
        "print('all checks ok')\n",
        encoding="utf-8",
    )
    _git(path, "add", "--all")
    _git(path, "commit", "-m", "initial")
    return path


def _make_fake_codex(directory: Path) -> Path:
    script = directory / "codex"
    script.write_text(
        "#!%s\n"
        "import json, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if '--version' in args:\n"
        "    print('codex-cli %s')\n"
        "    raise SystemExit(0)\n"
        "prompt = args[-1]\n"
        "cwd = pathlib.Path.cwd()\n"
        "if 'TASK_ALPHA' in prompt:\n"
        "    (cwd / 'alpha.py').write_text('ALPHA = 1\\n', encoding='utf-8')\n"
        "elif 'TASK_BETA_RETRY' in prompt:\n"
        "    if 'Verification failure feedback' in prompt:\n"
        "        (cwd / 'beta.py').write_text('BETA = 2\\nNEEDS_FIX = False\\n', encoding='utf-8')\n"
        "    else:\n"
        "        (cwd / 'beta.py').write_text('BETA = 2\\nNEEDS_FIX = True\\n', encoding='utf-8')\n"
        "elif 'TASK_BETA' in prompt:\n"
        "    (cwd / 'beta.py').write_text('BETA = 2\\n', encoding='utf-8')\n"
        "elif 'TASK_GAMMA' in prompt:\n"
        "    (cwd / 'gamma.py').write_text('GAMMA = 3\\n', encoding='utf-8')\n"
        "elif 'TASK_SHARED_A' in prompt:\n"
        "    (cwd / 'shared.py').write_text('VALUE = 10\\n', encoding='utf-8')\n"
        "elif 'TASK_SHARED_B' in prompt:\n"
        "    (cwd / 'shared.py').write_text('VALUE = 20\\n', encoding='utf-8')\n"
        "elif 'TASK_SOLO' in prompt:\n"
        "    (cwd / 'solo.py').write_text('SOLO = 99\\n', encoding='utf-8')\n"
        "print(json.dumps({'type': 'thread.started', 'thread_id': 'thread-par'}))\n"
        "print(json.dumps({'type': 'turn.started'}))\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'done'}}))\n"
        "print(json.dumps({'type': 'turn.completed'}))\n"
        % (sys.executable, codex_adapter.TESTED_VERSION),
        encoding="utf-8",
    )
    os.chmod(script, stat.S_IRWXU)
    return script


class ParallelTasksTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="maxcode-par-test-")
        self.root = Path(self._tmp.name)
        self.repo = _init_repo(self.root / "repo")
        self.state = self.root / "state"
        self.cred = self.root / "creds"
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.fake_codex = _make_fake_codex(self.bin_dir)

    def tearDown(self):
        self._tmp.cleanup()

    def _run_cli(self, argv, *, prompt_answers=None):
        out = io.StringIO()
        err = io.StringIO()
        answers = iter(prompt_answers or [])

        def _prompt(msg: str) -> str:
            return next(answers, "q")

        fake_codex_info = {
            "available": True,
            "compatible": True,
            "path": str(self.fake_codex),
            "version": codex_adapter.TESTED_VERSION,
        }
        with mock.patch.object(codex_adapter, "discover", return_value=fake_codex_info):
            code = ux_cli.main(
                ["--state-dir", str(self.state), "--repo", str(self.repo), *argv],
                out=out,
                err=err,
                prompt_fn=_prompt,
                credential_root=self.cred,
            )
        return code, out.getvalue(), err.getvalue()

    def test_parallel_non_overlapping_tasks_run_verify_and_apply_all(self):
        check_cmd = "%s check.py" % sys.executable
        code, stdout, stderr = self._run_cli(
            [
                "parallel",
                "TASK_ALPHA",
                "TASK_BETA",
                "TASK_GAMMA",
                "--engine",
                "codex",
                "--concurrency",
                "3",
                "--check",
                check_cmd,
                "--yes",
            ]
        )
        self.assertEqual(code, 0, stderr + "\n" + stdout)
        self.assertIn("ALPHA = 1", (self.repo / "alpha.py").read_text(encoding="utf-8"))
        self.assertIn("BETA = 2", (self.repo / "beta.py").read_text(encoding="utf-8"))
        self.assertIn("GAMMA = 3", (self.repo / "gamma.py").read_text(encoding="utf-8"))

    def test_parallel_overlap_detection_skips_conflicting_and_allows_separate_prs(self):
        check_cmd = "%s check.py" % sys.executable
        code, stdout, stderr = self._run_cli(
            [
                "parallel",
                "TASK_SHARED_A",
                "TASK_SHARED_B",
                "TASK_SOLO",
                "--engine",
                "codex",
                "-j",
                "3",
                "--check",
                check_cmd,
                "--yes",
            ]
        )
        self.assertEqual(code, 0, stderr + "\n" + stdout)
        self.assertIn("Overlapping file edits detected", stdout)
        self.assertIn("shared.py", stdout)
        # Non-overlapping task applied cleanly; overlapping file stayed untouched.
        self.assertIn("SOLO = 99", (self.repo / "solo.py").read_text(encoding="utf-8"))
        self.assertEqual((self.repo / "shared.py").read_text(encoding="utf-8"), "VALUE = 0\n")

        # Separate PR dry runs work even for overlapping tasks because each uses its own temp worktree.
        code_pr, stdout_pr, stderr_pr = self._run_cli(
            [
                "parallel",
                "TASK_SHARED_A",
                "TASK_SHARED_B",
                "--engine",
                "codex",
                "--check",
                check_cmd,
                "--pr",
                "--dry-run",
            ]
        )
        self.assertEqual(code_pr, 0, stderr_pr + "\n" + stdout_pr)
        self.assertEqual(stdout_pr.count("PR Dry Run (nothing pushed)"), 2)
        self.assertEqual((self.repo / "shared.py").read_text(encoding="utf-8"), "VALUE = 0\n")

    def test_parallel_until_pass_retries_failing_task_independently(self):
        check_cmd = "%s check.py" % sys.executable
        code, stdout, stderr = self._run_cli(
            [
                "parallel",
                "TASK_ALPHA",
                "TASK_BETA_RETRY",
                "--engine",
                "codex",
                "--check",
                check_cmd,
                "--until-pass",
                "--max-retries",
                "2",
                "--yes",
            ]
        )
        self.assertEqual(code, 0, stderr + "\n" + stdout)
        self.assertIn("retrying", stdout)
        self.assertIn("ALPHA = 1", (self.repo / "alpha.py").read_text(encoding="utf-8"))
        self.assertIn("NEEDS_FIX = False", (self.repo / "beta.py").read_text(encoding="utf-8"))

    def test_parallel_from_file_concurrency_cap_and_interactive_pick(self):
        prompts_file = self.root / "tasks.txt"
        prompts_file.write_text(
            "# comment line\n\nTASK_ALPHA\nTASK_BETA\nTASK_GAMMA\n",
            encoding="utf-8",
        )
        check_cmd = "%s check.py" % sys.executable
        # Inspect task 1, apply it, then quit keeping tasks 2 and 3 in worktrees.
        code, stdout, stderr = self._run_cli(
            [
                "parallel",
                "--from-file",
                str(prompts_file),
                "--engine",
                "codex",
                "--concurrency",
                "2",
                "--check",
                check_cmd,
            ],
            prompt_answers=["1", "y", "q"],
        )
        self.assertEqual(code, 0, stderr + "\n" + stdout)
        self.assertIn("ALPHA = 1", (self.repo / "alpha.py").read_text(encoding="utf-8"))
        self.assertEqual((self.repo / "beta.py").read_text(encoding="utf-8"), "BETA = 0\n")
        self.assertEqual((self.repo / "gamma.py").read_text(encoding="utf-8"), "GAMMA = 0\n")


if __name__ == "__main__":
    unittest.main()
