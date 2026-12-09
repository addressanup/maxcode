"""End-to-end tests for Maxcode's Claude Code / Codex-style interactive UX."""

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness_runtime import claude_adapter, codex_adapter, credentials, providers, ux_cli, ux_ui
from harness_runtime.git_workspace import Git


class UxExperienceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="maxcode-ux-exp-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.cred_root = self.root / "creds"
        self.cred_root.mkdir()
        self.repo = self.root / "demo-repo"
        self.repo.mkdir()
        git = Git()
        git.run(self.repo, "init", "-q")
        git.run(self.repo, "config", "user.name", "Test User")
        git.run(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.repo / "AGENTS.md").write_text("Always keep code simple.\n", encoding="utf-8")
        git.run(self.repo, "add", "--all")
        git.run(self.repo, "-c", "commit.gpgSign=false", "commit", "-qm", "initial")

    def _run_ux(self, argv, *, prompt_fn=None):
        out, err = io.StringIO(), io.StringIO()
        code = ux_cli.main(
            ["--state-dir", str(self.state), *argv],
            out=out,
            err=err,
            prompt_fn=prompt_fn or (lambda _q: ""),
            credential_root=self.cred_root,
        )
        return code, out.getvalue(), err.getvalue()

    def _stub_claude_stream(self, reply: str = "Hello!", *, edit_code: str = "", log_path: Path | None = None) -> str:
        path = self.root / "claude"
        log_stmt = (
            "open(%r, 'a', encoding='utf-8').write(json.dumps(sys.argv) + '\\n')\n" % str(log_path)
            if log_path is not None
            else ""
        )
        script = (
            "#!" + sys.executable + "\n"
            "import json, sys\n"
            "if '--version' in sys.argv:\n"
            "    print('2.1.339 (Claude Code)'); sys.exit(0)\n"
            "%s"
            "%s"
            "print(json.dumps({'type':'system','subtype':'init','session_id':'s-1'}), flush=True)\n"
            "print(json.dumps({'type':'assistant','message':{'content':["
            "{'type':'tool_use','name':'Read','input':{'file_path':'app.py'}},"
            "{'type':'text','text':%r}"
            "]}}), flush=True)\n"
            "print(json.dumps({'type':'result','is_error':False,'result':%r,"
            "'total_cost_usd':0.0125,'usage':{'input_tokens':400,'output_tokens':100}}), flush=True)\n"
        ) % (log_stmt, edit_code, reply, reply)
        path.write_text(script, encoding="utf-8")
        path.chmod(0o755)
        return str(path)

    def test_preferences_persist_privately(self):
        prefs = ux_ui.load_preferences(self.cred_root)
        self.assertFalse(prefs["onboarded"])
        self.assertEqual(prefs["apply_mode"], "ask")

        saved = ux_ui.update_preferences(
            self.cred_root,
            onboarded=True,
            engine="claude",
            model="sonnet",
            apply_mode="auto",
        )
        self.assertTrue(saved["onboarded"])
        self.assertEqual(saved["model"], "sonnet")
        pref_file = ux_ui.preferences_path(self.cred_root)
        self.assertEqual(pref_file.stat().st_mode & 0o777, 0o600)

        reloaded = ux_ui.load_preferences(self.cred_root)
        self.assertEqual(reloaded["engine"], "claude")
        self.assertEqual(reloaded["model"], "sonnet")
        self.assertEqual(reloaded["apply_mode"], "auto")

    def test_onboarding_wizard_saves_api_key_and_persists_defaults(self):
        no_cli = {"available": False, "path": None, "version": None}
        no_local = {"reachable": False, "base_url": "http://127.0.0.1:11434", "models": []}
        # Step 1: pick Anthropic API key setup -> enter key -> Step 2: pick Auto-apply (2)
        answers = iter([
            "setup:anthropic:anthropic/claude-sonnet-4-6",
            "sk-ant-test-secret-1234567890",
            "2",
        ])
        with mock.patch.object(claude_adapter, "discover", return_value=no_cli), \
                mock.patch.object(codex_adapter, "discover", return_value=no_cli), \
                mock.patch.object(providers, "discover_local_models", return_value=no_local):
            code, out, err = self._run_ux(["setup"], prompt_fn=lambda _p: next(answers))

        self.assertEqual(code, 0, out + err)
        self.assertIn("Welcome to Maxcode", out)
        self.assertIn("Saved anthropic API key", out)
        self.assertIn("Setup complete!", out)

        prefs = ux_ui.load_preferences(self.cred_root)
        self.assertTrue(prefs["onboarded"])
        self.assertEqual(prefs["engine"], "agent")
        self.assertEqual(prefs["model"], "anthropic/claude-sonnet-4-6")
        self.assertEqual(prefs["apply_mode"], "auto")

        # Saved provider credential works immediately and can be removed with /logout.
        status = credentials.status(root=self.cred_root)
        self.assertEqual(len(status["profiles"]), 1)
        self.assertEqual(status["profiles"][0]["provider"], "anthropic")

        out_buf = io.StringIO()
        ux_cli.cmd_logout(
            ux_ui.Style(out_buf),
            out_buf,
            prompt_fn=lambda _p: "1",
            credential_root=self.cred_root,
        )
        self.assertIn("Removed anthropic", out_buf.getvalue())
        self.assertEqual(credentials.status(root=self.cred_root)["profiles"], [])

    def test_model_picker_forwards_claude_model_and_inline_api_key_setup(self):
        claude_bin = self._stub_claude_stream("Switched ok")
        claude_found = {"available": True, "path": claude_bin, "version": "2.1.339"}
        no_codex = {"available": False, "path": None, "version": None}
        no_local = {"reachable": False, "base_url": "http://127.0.0.1:11434", "models": []}

        # Pick Claude Code · sonnet via `maxcode model`
        with mock.patch.object(claude_adapter, "discover", return_value=claude_found), \
                mock.patch.object(codex_adapter, "discover", return_value=no_codex), \
                mock.patch.object(providers, "discover_local_models", return_value=no_local):
            code, out, err = self._run_ux(["model"], prompt_fn=lambda _p: "claude:sonnet")
        self.assertEqual(code, 0, out + err)
        self.assertIn("claude (2.1.339 · sonnet)", out)
        prefs = ux_ui.load_preferences(self.cred_root)
        self.assertEqual((prefs["engine"], prefs["model"]), ("claude", "sonnet"))

        # Pick a cloud model with missing key -> prompts inline, saves key, switches immediately!
        answers = iter(["gemini-2.5-pro", "AIza-test-key-1234567890"])
        with mock.patch.object(claude_adapter, "discover", return_value=claude_found), \
                mock.patch.object(codex_adapter, "discover", return_value=no_codex), \
                mock.patch.object(providers, "discover_local_models", return_value=no_local):
            code, out, err = self._run_ux(["model"], prompt_fn=lambda _p: next(answers))
        self.assertEqual(code, 0, out + err)
        self.assertIn("Saved gemini API key", out)
        self.assertIn("agent (gemini-2.5-pro)", out)
        self.assertEqual(ux_ui.load_preferences(self.cred_root)["model"], "gemini-2.5-pro")

    def test_repl_streaming_multiturn_at_files_and_slash_commands(self):
        argv_log = self.root / "claude-invocations.jsonl"
        claude_bin = self._stub_claude_stream("It sets VALUE to 1.", log_path=argv_log)
        claude_found = {"available": True, "path": claude_bin, "version": "2.1.339"}
        no_codex = {"available": False, "path": None, "version": None}

        # Pre-set a failing check command to prove pure Q&A (0 files changed) does NOT trigger checks!
        bad_check = '%s -c "import sys; sys.exit(1)"' % sys.executable

        answers = iter([
            "/",
            "/status",
            "/init",
            "/mode auto",
            "/mod",  # typo -> should suggest /mode or /model
            "What is in @app.py?",
            "And what value is it?",
            "/cost",
            "/compact",
            "/clear",
            "/diff",
            "/quit",
        ])
        with mock.patch.object(claude_adapter, "discover", return_value=claude_found), \
                mock.patch.object(codex_adapter, "discover", return_value=no_codex):
            code, out, err = self._run_ux(
                ["--repo", str(self.repo), "--engine", "claude", "--model", "sonnet", "--check", bad_check],
                prompt_fn=lambda _p: next(answers),
            )

        self.assertEqual(code, 0, out + err)
        # Welcome card + grouped help + status card + /init + /mode + typo suggestion
        self.assertIn("maxcode v", out)
        self.assertIn("Conversation", out)
        self.assertIn("Created maxcode.json", out)
        self.assertIn("AGENTS.md", out)
        self.assertIn("Edit mode set to auto-apply", out)
        self.assertIn("Did you mean", out)
        # Streaming tool activity and reply (printed once, not duplicated, no robotic 'No files were changed')
        self.assertIn("Read app.py", out)
        self.assertIn("It sets VALUE to 1.", out)
        self.assertNotIn("No files were changed.", out)
        # Cost, compact, clear, and clean working-tree /diff
        self.assertIn("Session usage", out)
        self.assertIn("$0.0250", out)
        self.assertIn("Compacted 2 turn(s)", out)
        self.assertIn("Conversation cleared.", out)
        self.assertIn("No changes recorded", out)

        # Verify actual Claude invocations got `--model sonnet`, `--output-format stream-json`,
        # `@app.py` contents on turn 1, and multi-turn conversation context on turn 2!
        invocations = [json.loads(line) for line in argv_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(invocations), 2)
        first_argv, second_argv = invocations
        self.assertEqual(first_argv[first_argv.index("--model") + 1], "sonnet")
        self.assertEqual(first_argv[first_argv.index("--output-format") + 1], "stream-json")
        self.assertIn("VALUE = 1", first_argv[first_argv.index("-p") + 1])
        second_prompt = second_argv[second_argv.index("-p") + 1]
        self.assertIn("Conversation context from earlier turns", second_prompt)
        self.assertIn("What is in @app.py?", second_prompt)
        self.assertIn("It sets VALUE to 1.", second_prompt)

    def test_claude_stream_json_renderer_handles_tools_and_deduplicates_result(self):
        buf = io.StringIO()
        renderer = ux_cli._OutputRenderer("claude", ux_ui.Style(buf), buf)
        events = [
            {"type": "system", "subtype": "init"},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Edit", "input": {"file_path": "/repo/src/auth.py"}},
                {"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q"}},
                {"type": "text", "text": "Fixed the auth bug."},
            ]}},
            {"type": "result", "is_error": False, "result": "Fixed the auth bug.", "total_cost_usd": 0.05},
        ]
        renderer.feed(("\n".join(json.dumps(e) for e in events) + "\n").encode("utf-8"))
        renderer.finish()
        rendered = buf.getvalue()
        self.assertIn("Edit auth.py", rendered)
        self.assertIn("$ pytest -q", rendered)
        self.assertEqual(rendered.count("Fixed the auth bug."), 1)
        self.assertAlmostEqual(renderer.result_usage["cost_usd"], 0.05)

    def test_open_provider_prefixes_and_chatgpt_plan_resolution(self):
        for model_id, expected_provider in (
            ("openai/gpt-5.4", "openai"),
            ("anthropic/claude-sonnet-4-6", "anthropic"),
            ("gemini/gemini-2.5-pro", "gemini"),
        ):
            prof = providers.profile(model_id)
            self.assertEqual(prof["provider"], expected_provider)

        # Verify ChatGPT plan credentials are accepted by resolve_engine for OpenAI profiles.
        fake_status = {
            "profiles": [
                {"id": "cred-11111111-1111-1111-1111-111111111111", "provider": "openai",
                 "mode": "chatgpt_plan", "available": True},
            ]
        }
        with mock.patch.object(credentials, "status", return_value=fake_status):
            chosen = ux_cli.resolve_engine("agent", model="gpt-6.1-sol", credential_root=self.cred_root)
        self.assertEqual(chosen["engine"], "agent")
        self.assertEqual(chosen["model"], "gpt-6.1-sol")
        self.assertEqual(chosen["credential"], "cred-11111111-1111-1111-1111-111111111111")


if __name__ == "__main__":
    unittest.main()
