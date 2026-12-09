"""End-to-end tests for the human-friendly `maxcode` CLI."""

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness_runtime import codex_adapter, ux_cli
from harness_runtime.git_workspace import Git


class UxHelpersTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="maxcode-ux-helpers-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_detect_repository_finds_root_from_subdirectory(self):
        repo = self.root / "proj"
        sub = repo / "src" / "nested"
        sub.mkdir(parents=True)
        git = Git()
        git.run(repo, "init", "-q")
        self.assertEqual(ux_cli.detect_repository(sub), repo.resolve())
        outside = self.root / "not-a-repo"
        outside.mkdir()
        self.assertIsNone(ux_cli.detect_repository(outside))

    def test_detect_check_command_recognizes_common_projects(self):
        py_repo = self.root / "py"
        (py_repo / "tests").mkdir(parents=True)
        (py_repo / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
        with mock.patch("shutil.which", return_value=None):
            cmd = ux_cli.detect_check_command(py_repo)
        self.assertIsNotNone(cmd)
        self.assertIn("unittest", cmd)

        node_repo = self.root / "node"
        node_repo.mkdir()
        (node_repo / "package.json").write_text(
            json.dumps({"scripts": {"test": "vitest"}}), encoding="utf-8"
        )
        with mock.patch("shutil.which", side_effect=lambda x: "/usr/bin/npm" if x == "npm" else None):
            self.assertEqual(ux_cli.detect_check_command(node_repo), ["/usr/bin/npm", "test"])

        empty_repo = self.root / "empty"
        empty_repo.mkdir()
        self.assertIsNone(ux_cli.detect_check_command(empty_repo))

    def test_output_renderer_formats_codex_jsonl_and_claude_json(self):
        buf = io.StringIO()
        style = ux_cli._Style(buf)
        renderer = ux_cli._OutputRenderer("codex", style, buf)
        events = [
            {"type": "thread.started", "thread_id": "t-1"},
            {"type": "item.completed", "item": {"type": "command_execution", "command": "pytest", "exit_code": 0}},
            {"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "app.py"}]}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Fixed the parser bug."}},
            {"type": "turn.completed"},
        ]
        renderer.feed(("\n".join(json.dumps(e) for e in events) + "\n").encode("utf-8"))
        renderer.finish()
        out = buf.getvalue()
        self.assertIn("$ pytest (exit 0)", out)
        self.assertIn("app.py", out)
        self.assertIn("Fixed the parser bug.", out)
        self.assertNotIn("thread.started", out)

        cbuf = io.StringIO()
        crenderer = ux_cli._OutputRenderer("claude", ux_cli._Style(cbuf), cbuf)
        crenderer.feed(json.dumps({"type": "result", "is_error": False, "result": "All done."}).encode("utf-8"))
        crenderer.finish()
        self.assertIn("All done.", cbuf.getvalue())

    def test_resolve_engine_prefers_codex_then_claude_then_agent(self):
        with mock.patch.object(
            codex_adapter, "discover",
            return_value={"available": True, "compatible": True, "path": "/bin/codex", "version": "0.173.0"},
        ):
            chosen = ux_cli.resolve_engine("auto")
        self.assertEqual(chosen["engine"], "codex")

        with mock.patch.object(codex_adapter, "discover", return_value={"available": False}), \
                mock.patch.object(
                    ux_cli.claude_adapter, "discover",
                    return_value={"available": True, "path": "/bin/claude", "version": "2.1.332"},
                ):
            chosen = ux_cli.resolve_engine("auto")
        self.assertEqual(chosen["engine"], "claude")

        with mock.patch.object(codex_adapter, "discover", return_value={"available": False}), \
                mock.patch.object(ux_cli.claude_adapter, "discover", return_value={"available": False}), \
                mock.patch.object(ux_cli.credentials, "status", return_value={"profiles": []}):
            with self.assertRaises(ux_cli.UxError):
                ux_cli.resolve_engine("auto")


class UxEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="maxcode-ux-e2e-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.cred_root = self.root / "creds"
        self.cred_root.mkdir()
        self.repo = self.root / "my-app"
        self.repo.mkdir()
        git = Git()
        git.run(self.repo, "init", "-q")
        git.run(self.repo, "config", "user.name", "Test User")
        git.run(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "app.txt").write_text("broken\n", encoding="utf-8")
        git.run(self.repo, "add", "--all")
        git.run(self.repo, "-c", "commit.gpgSign=false", "commit", "-qm", "initial")

    def _stub_codex(self, edit_code: str) -> str:
        path = self.root / "codex"
        events = [
            {"type": "thread.started", "thread_id": "thread-ux"},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Updated app.txt."}},
            {"type": "turn.completed"},
        ]
        script = (
            "#!" + sys.executable + "\n"
            "import json, sys\n"
            "if '--version' in sys.argv:\n"
            "    print('codex-cli %s'); sys.exit(0)\n"
            "%s\n"
            "for ev in %r:\n"
            "    print(json.dumps(ev), flush=True)\n"
        ) % (codex_adapter.TESTED_VERSION, edit_code, events)
        path.write_text(script, encoding="utf-8")
        path.chmod(0o755)
        return str(path)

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

    def test_one_shot_prompt_verifies_and_applies_cleanly(self):
        binary = self._stub_codex("open('app.txt', 'w').write('fixed\\n')")
        discovered = {
            "available": True, "compatible": True, "path": binary,
            "version": codex_adapter.TESTED_VERSION, "error_code": None,
        }
        check_cmd = '%s -c "from pathlib import Path; assert Path(\'app.txt\').read_text() == \'fixed\\n\'"' % sys.executable
        with mock.patch.object(codex_adapter, "discover", return_value=discovered):
            code, out, err = self._run_ux([
                "--repo", str(self.repo),
                "--engine", "codex",
                "--check", check_cmd,
                "--yes",
                "Fix app.txt",
            ])
        self.assertEqual(code, 0, out + err)
        self.assertIn("Updated app.txt.", out)
        self.assertIn("tests passed", out)
        self.assertIn("Applied 1 file(s)", out)
        self.assertEqual((self.repo / "app.txt").read_text(encoding="utf-8"), "fixed\n")

        # tasks, status, and diff subcommands work with zero task ID argument (default to latest).
        code, tasks_out, _ = self._run_ux(["tasks"])
        self.assertEqual(code, 0)
        self.assertIn("Fix app.txt", tasks_out)

        code, status_out, _ = self._run_ux(["status"])
        self.assertEqual(code, 0)
        self.assertIn("accepted", status_out)

        code, diff_out, _ = self._run_ux(["diff"])
        self.assertEqual(code, 0)
        self.assertIn("+fixed", diff_out)

    def test_failed_verification_refuses_to_touch_user_repo(self):
        binary = self._stub_codex("open('app.txt', 'w').write('still-wrong\\n')")
        discovered = {
            "available": True, "compatible": True, "path": binary,
            "version": codex_adapter.TESTED_VERSION, "error_code": None,
        }
        check_cmd = '%s -c "from pathlib import Path; assert Path(\'app.txt\').read_text() == \'fixed\\n\'"' % sys.executable
        with mock.patch.object(codex_adapter, "discover", return_value=discovered):
            code, out, _ = self._run_ux([
                "--repo", str(self.repo),
                "--engine", "codex",
                "--check", check_cmd,
                "--yes",
                "Try fixing app.txt",
            ])
        self.assertEqual(code, 1)
        self.assertIn("Checks failed", out)
        # User repo stayed completely untouched!
        self.assertEqual((self.repo / "app.txt").read_text(encoding="utf-8"), "broken\n")

    def test_no_apply_wins_over_automatic_modes(self):
        binary = self._stub_codex("open('app.txt', 'w').write('worktree-only\\n')")
        discovered = {
            "available": True, "compatible": True, "path": binary,
            "version": codex_adapter.TESTED_VERSION,
        }
        with mock.patch.object(codex_adapter, "discover", return_value=discovered), \
                mock.patch.object(ux_cli, "pr_task", side_effect=AssertionError("unexpected PR")):
            for mode in ("--yes", "--pr"):
                for positionals in (["Keep the edit isolated"], ["parallel", "Keep the edit isolated"]):
                    with self.subTest(mode=mode, positionals=positionals):
                        code, out, err = self._run_ux([
                            "--repo", str(self.repo), "--engine", "codex",
                            "--check", '%s -c "pass"' % sys.executable,
                            mode, "--no-apply", *positionals,
                        ])
                        self.assertEqual(code, 0, out + err)
                        self.assertEqual((self.repo / "app.txt").read_text(), "broken\n")

    def test_unchanged_task_runs_explicit_check(self):
        binary = self._stub_codex("")
        discovered = {
            "available": True, "compatible": True, "path": binary,
            "version": codex_adapter.TESTED_VERSION,
        }
        with mock.patch.object(codex_adapter, "discover", return_value=discovered):
            code, out, err = self._run_ux([
                "--repo", str(self.repo), "--engine", "codex",
                "--check", '%s -c "raise SystemExit(23)"' % sys.executable,
                "Explain app.txt",
            ])
        self.assertEqual(code, 1, out + err)
        self.assertIn("exit 23", out)

    def test_automatic_actions_require_a_passed_check(self):
        binary = self._stub_codex("open('app.txt', 'w').write('unchecked\\n')")
        discovered = {
            "available": True, "compatible": True, "path": binary,
            "version": codex_adapter.TESTED_VERSION,
        }
        with mock.patch.object(codex_adapter, "discover", return_value=discovered), \
                mock.patch.object(ux_cli, "pr_task", side_effect=AssertionError("unexpected PR")):
            for mode in ("--yes", "--pr"):
                for positionals in (["Edit app"], ["parallel", "Edit app"]):
                    with self.subTest(mode=mode, positionals=positionals):
                        code, out, err = self._run_ux([
                            "--repo", str(self.repo), "--engine", "codex",
                            "--no-check", mode, *positionals,
                        ])
                        self.assertEqual(code, 1, out + err)
                        self.assertIn("No checks ran", out)
                        self.assertEqual((self.repo / "app.txt").read_text(), "broken\n")

    def test_repl_dry_run_uses_public_description_not_provider_context(self):
        binary = self._stub_codex(
            "if 'Publish the edit' in sys.argv[-1]: open('app.txt', 'w').write('reviewable\\n')"
        )
        discovered = {
            "available": True, "compatible": True, "path": binary,
            "version": codex_adapter.TESTED_VERSION,
        }
        (self.repo / "notes.txt").write_text("attachment-only-marker\n")
        answers = iter(["private-prior-turn-marker", "Publish the edit using @notes.txt", "/quit"])
        with mock.patch.object(codex_adapter, "discover", return_value=discovered), \
                mock.patch.object(ux_cli.shutil, "which", wraps=ux_cli.shutil.which) as which:
            code, out, err = self._run_ux([
                "--repo", str(self.repo), "--engine", "codex",
                "--check", '%s -c "pass"' % sys.executable,
                "--pr", "--dry-run", "--base", "staging", "--draft",
                "--branch", "preview-only", "--title", "Preview",
            ], prompt_fn=lambda _p: next(answers))
        self.assertEqual(code, 0, out + err)
        self.assertIn("PR Dry Run (nothing pushed)", out)
        self.assertIn("Branch: preview-only", out)
        self.assertIn("Title:  Preview", out)
        self.assertIn("Base:   staging", out)
        self.assertIn("Draft:  yes", out)
        body = out.split("## Summary", 1)[1]
        self.assertIn("Publish the edit using @notes.txt", body)
        self.assertNotIn("attachment-only-marker", body)
        self.assertNotIn("private-prior-turn-marker", body)
        self.assertNotIn(mock.call("gh"), which.call_args_list)
        self.assertEqual((self.repo / "app.txt").read_text(), "broken\n")

    def test_legacy_pr_body_does_not_reuse_task_prompt(self):
        snapshot = {"task_id": "task-legacy", "config": {"task": "private-legacy-marker"}}
        self.assertNotIn("private-legacy-marker", ux_cli._build_pr_body(snapshot, [], None))

    def test_interactive_repl_runs_task_and_applies_on_confirmation(self):
        binary = self._stub_codex("open('app.txt', 'w').write('repl-fixed\\n')")
        discovered = {
            "available": True, "compatible": True, "path": binary,
            "version": codex_adapter.TESTED_VERSION, "error_code": None,
        }
        answers = iter(["/doctor", "/check off", "Update app.txt", "y", "/tasks", "/quit"])
        with mock.patch.object(codex_adapter, "discover", return_value=discovered):
            code, out, err = self._run_ux(
                ["--repo", str(self.repo), "--engine", "codex"],
                prompt_fn=lambda _p: next(answers),
            )
        self.assertEqual(code, 0, out + err)
        self.assertIn("System Check", out)
        self.assertIn("Applied 1 file(s)", out)
        self.assertEqual((self.repo / "app.txt").read_text(encoding="utf-8"), "repl-fixed\n")

    def test_default_state_dir_used_when_flag_omitted(self):
        xdg_state = self.root / "xdg-state"
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg_state)}, clear=False):
            code = ux_cli.main(["tasks"], out=out, err=err, credential_root=self.cred_root)
        self.assertEqual(code, 0, out.getvalue() + err.getvalue())
        expected = xdg_state / "maxcode"
        self.assertTrue((expected / "state.sqlite3").is_file())
        self.assertEqual(expected.stat().st_mode & 0o777, 0o700)

        # Unset or empty XDG_STATE_HOME falls back to ~/.local/state/maxcode.
        for xdg_val in (None, ""):
            fake_home = self.root / ("home-unset" if xdg_val is None else "home-empty")
            fake_home.mkdir()
            env_patch = {"HOME": str(fake_home)}
            if xdg_val is not None:
                env_patch["XDG_STATE_HOME"] = xdg_val
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, env_patch, clear=False):
                if xdg_val is None:
                    os.environ.pop("XDG_STATE_HOME", None)
                code = ux_cli.main(["tasks"], out=out, err=err, credential_root=self.cred_root)
            self.assertEqual(code, 0, out.getvalue() + err.getvalue())
            fallback = fake_home / ".local" / "state" / "maxcode"
            self.assertTrue((fallback / "state.sqlite3").is_file())
            self.assertEqual(fallback.stat().st_mode & 0o777, 0o700)

        # Bare interactive invocation (`maxcode`) works without --state-dir.
        binary = self._stub_codex("")
        discovered = {
            "available": True, "compatible": True, "path": binary,
            "version": codex_adapter.TESTED_VERSION, "error_code": None,
        }
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg_state)}, clear=False), \
                mock.patch.object(codex_adapter, "discover", return_value=discovered):
            code = ux_cli.main(
                ["--repo", str(self.repo), "--engine", "codex"],
                out=out,
                err=err,
                prompt_fn=lambda _p: "/quit",
                credential_root=self.cred_root,
            )
        self.assertEqual(code, 0, out.getvalue() + err.getvalue())
        self.assertIn("maxcode", out.getvalue())

    def test_login_command_launches_active_engine_auth(self):
        import subprocess as _subprocess

        real_run = _subprocess.run
        calls = []

        def _fake_run(argv, *args, **kwargs):
            if argv and argv[0] == "/bin/claude":
                calls.append(list(argv))
                return mock.Mock(returncode=0)
            return real_run(argv, *args, **kwargs)

        claude_found = {"available": True, "path": "/bin/claude", "version": "2.1.339"}
        with mock.patch.object(ux_cli.claude_adapter, "discover", return_value=claude_found), \
                mock.patch("subprocess.run", side_effect=_fake_run):
            out, err = io.StringIO(), io.StringIO()
            code = ux_cli.main(
                ["--engine", "claude", "login"],
                out=out, err=err, credential_root=self.cred_root,
            )
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(calls, [["/bin/claude", "auth", "login"]])

        calls.clear()
        answers = iter(["/login", "1", "/quit"])
        with mock.patch.object(ux_cli.claude_adapter, "discover", return_value=claude_found), \
                mock.patch("subprocess.run", side_effect=_fake_run):
            code, out, err = self._run_ux(
                ["--repo", str(self.repo), "--engine", "claude"],
                prompt_fn=lambda _p: next(answers),
            )
        self.assertEqual(code, 0, out + err)
        self.assertEqual(calls, [["/bin/claude", "auth", "login"]])


if __name__ == "__main__":
    unittest.main()
