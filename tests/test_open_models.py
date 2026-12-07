"""Tests for open model providers: Gemini, OpenRouter, Ollama / Apple Silicon MLX, and model escalation."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

import jsonschema

import harness_runtime
from harness_runtime import credentials, providers, session_inference, supervisor, ux_cli
from harness_runtime.cli import main as harness_main
from harness_runtime.control import Runtime
from harness_state import InvalidSnapshot, NotFound
from harness_state.store import SessionStore


def _validator():
    schema = json.loads(
        Path(harness_runtime.__file__).with_name("diagnostic-cli.v1.schema.json").read_text()
    )
    return jsonschema.Draft202012Validator(schema)


class _MultiProviderStub(BaseHTTPRequestHandler):
    calls: list = []
    handler_fn = None

    def do_GET(self):
        headers = {k.lower(): v for k, v in self.headers.items()}
        _MultiProviderStub.calls.append(("GET", self.path, headers, b""))
        self._respond("GET", self.path, headers, b"")

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        headers = {k.lower(): v for k, v in self.headers.items()}
        _MultiProviderStub.calls.append(("POST", self.path, headers, body))
        self._respond("POST", self.path, headers, body)

    def _respond(self, method, path, headers, body):
        status, payload = _MultiProviderStub.handler_fn(method, path, headers, body)
        raw = json.dumps(payload).encode("utf-8") if isinstance(payload, (dict, list)) else payload
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


class OpenModelsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="maxcode-models-test-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.cred_root = self.root / "creds"
        _MultiProviderStub.calls = []
        _MultiProviderStub.handler_fn = lambda m, p, h, b: (404, {"error": {"message": "unrouted"}})
        self.server = HTTPServer(("127.0.0.1", 0), _MultiProviderStub)
        self.base = "http://127.0.0.1:%d" % self.server.server_port
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def _invocation(self):
        return {
            "instructions": "Be concise.",
            "items": [
                {"role": "user", "content": [{"type": "text", "text": "check status"}]},
                {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_call", "id": "call-1", "name": "read_file", "input": {"path": "a.py"}},
                    ],
                },
                {
                    "type": "tool_result",
                    "call_id": "call-1",
                    "content": [{"type": "text", "text": "VALUE = 1"}],
                },
            ],
            "tools": [
                {
                    "name": "read_file",
                    "description": "Read a file",
                    "parameters": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                }
            ],
        }

    def test_gemini_complete_count_tokens_probe_and_header_auth(self):
        cred = credentials.add_key("gemini", "gem-secret-1234", store="file", root=self.cred_root)["id"]

        def _handle(method, path, headers, body):
            if method == "GET" and path == "/v1beta/models":
                return 200, {"models": [{"name": "models/gemini-2.5-pro"}, {"name": "models/gemini-2.5-flash"}]}
            if path.endswith(":countTokens"):
                return 200, {"totalTokens": 42}
            if path.endswith(":generateContent"):
                return 200, {
                    "responseId": "gem-resp-1",
                    "modelVersion": "gemini-2.5-pro",
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {"text": "Reading next."},
                                    {"functionCall": {"name": "read_file", "args": {"path": "b.py"}}},
                                ],
                            },
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 42,
                        "cachedContentTokenCount": 10,
                        "candidatesTokenCount": 15,
                    },
                }
            return 404, {"error": {"message": "not found"}}

        _MultiProviderStub.handler_fn = _handle

        probed = providers.probe(cred, base_url=self.base, root=self.cred_root)
        self.assertEqual(probed["provider"], "gemini")
        self.assertEqual(probed["models"], ["gemini-2.5-flash", "gemini-2.5-pro"])

        counted = providers.count_tokens(
            "gemini-2.5-pro", self._invocation(), cred, base_url=self.base, root=self.cred_root
        )
        self.assertEqual(counted, 42)

        res = providers.complete(
            "gemini-2.5-pro", self._invocation(), cred, base_url=self.base, root=self.cred_root
        )
        self.assertEqual(res["provider"], "gemini")
        self.assertEqual(res["stop_reason"], "tool_calls")
        self.assertEqual([b["type"] for b in res["blocks"]], ["text", "tool_call"])
        self.assertEqual(res["blocks"][1]["name"], "read_file")
        self.assertEqual(res["usage"]["cached_input_tokens"], 10)
        # API key stays in header, never in URL or response.
        for _, path, headers, _ in _MultiProviderStub.calls:
            self.assertNotIn("gem-secret-1234", path)
            self.assertEqual(headers.get("x-goog-api-key"), "gem-secret-1234")
        # Sent payload sanitized additionalProperties and mapped functionResponse name.
        sent_body = json.loads(_MultiProviderStub.calls[-1][3])
        decl_params = sent_body["tools"][0]["functionDeclarations"][0]["parameters"]
        self.assertNotIn("additionalProperties", decl_params)
        self.assertEqual(
            sent_body["contents"][-1]["parts"][0]["functionResponse"]["name"], "read_file"
        )

    def test_openrouter_dynamic_profile_complete_estimate_and_probe(self):
        cred = credentials.add_key("openrouter", "or-secret-5678", store="file", root=self.cred_root)["id"]

        def _handle(method, path, headers, body):
            if method == "GET" and path == "/v1/models":
                return 200, {"data": [{"id": "anthropic/claude-sonnet-4"}, {"id": "deepseek/deepseek-r1"}]}
            if method == "POST" and path == "/v1/chat/completions":
                sent = json.loads(body)
                return 200, {
                    "id": "or-chat-1",
                    "model": sent["model"],
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "Checking.",
                                "tool_calls": [
                                    {
                                        "id": "tc-1",
                                        "type": "function",
                                        "function": {
                                            "name": "read_file",
                                            "arguments": '{"path": "a.py"}',
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 55, "completion_tokens": 12},
                }
            return 404, {"error": {"message": "not found"}}

        _MultiProviderStub.handler_fn = _handle

        probed = providers.probe(cred, base_url=self.base, root=self.cred_root)
        self.assertEqual(probed["models"], ["anthropic/claude-sonnet-4", "deepseek/deepseek-r1"])

        model_id = "openrouter/anthropic/claude-sonnet-4"
        est = providers.count_tokens(model_id, self._invocation(), cred, root=self.cred_root)
        self.assertGreater(est, 0)

        res = providers.complete(
            model_id, self._invocation(), cred, base_url=self.base, root=self.cred_root
        )
        self.assertEqual(res["provider"], "openrouter")
        self.assertEqual(res["model"], "anthropic/claude-sonnet-4")
        self.assertEqual(res["stop_reason"], "tool_calls")
        self.assertEqual(res["blocks"][1]["name"], "read_file")

        with self.assertRaises(NotFound):
            providers.profile("openrouter/")
        with self.assertRaises(NotFound):
            providers.profile("totally-unknown-model")

    def test_ollama_and_mlx_local_profiles_with_stored_base_url_and_tags_fallback(self):
        # Stored base_url inside local credential routes without passing base_url explicitly!
        cred_meta = credentials.ensure_local_profile(base_url=self.base, root=self.cred_root)
        cred_again = credentials.ensure_local_profile(base_url=self.base, root=self.cred_root)
        self.assertEqual(cred_meta["id"], cred_again["id"])
        self.assertEqual(cred_meta["mode"], "local")

        def _handle(method, path, headers, body):
            if method == "GET" and path == "/v1/models":
                return 404, {"error": "not implemented"}
            if method == "GET" and path == "/api/tags":
                return 200, {"models": [{"name": "qwen2.5-coder:14b"}, {"name": "deepseek-r1:14b"}]}
            if method == "POST" and path == "/v1/chat/completions":
                sent = json.loads(body)
                return 200, {
                    "id": "ollama-1",
                    "model": sent["model"],
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": "Fixed locally.",
                                # Ollama sometimes returns function arguments as a dict directly.
                                "tool_calls": [
                                    {
                                        "id": "call-local",
                                        "type": "function",
                                        "function": {"name": "read_file", "arguments": {"path": "x.py"}},
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 9},
                }
            return 404, {}

        _MultiProviderStub.handler_fn = _handle

        probed = providers.probe(cred_meta["id"], root=self.cred_root)
        self.assertEqual(probed["models"], ["deepseek-r1:14b", "qwen2.5-coder:14b"])

        discovered = providers.discover_local_models(self.base)
        self.assertTrue(discovered["reachable"])
        self.assertEqual(discovered["models"], ["deepseek-r1:14b", "qwen2.5-coder:14b"])

        res = providers.complete(
            "ollama/qwen2.5-coder:14b", self._invocation(), cred_meta["id"], root=self.cred_root
        )
        self.assertEqual(res["provider"], "ollama")
        self.assertEqual(res["credential_mode"], "local")
        self.assertEqual(res["stop_reason"], "tool_calls")
        self.assertEqual(res["blocks"][1]["arguments"], '{"path": "x.py"}')

        mlx_prof = providers.profile("mlx/mlx-community/Qwen2.5-Coder-32B")
        self.assertEqual(mlx_prof["provider"], "ollama")
        self.assertEqual(mlx_prof["default_base_url"], providers.MLX_BASE_URL)

        with self.assertRaises(InvalidSnapshot):
            credentials.add_local("ollama", base_url="ftp://bad", root=self.cred_root)

    def test_cross_provider_mid_session_swap_ollama_to_gemini(self):
        ollama_cred = credentials.ensure_local_profile(base_url=self.base, root=self.cred_root)["id"]
        gemini_cred = credentials.add_key("gemini", "gem-swap-key", store="file", root=self.cred_root)["id"]

        def _handle(method, path, headers, body):
            if path == "/v1/chat/completions":
                return 200, {
                    "id": "o-1",
                    "model": "qwen2.5-coder:14b",
                    "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "draft done"}}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 5},
                }
            if path.endswith(":countTokens"):
                return 200, {"totalTokens": 35}
            if path.endswith(":generateContent"):
                return 200, {
                    "responseId": "g-1",
                    "modelVersion": "gemini-2.5-pro",
                    "candidates": [
                        {"finishReason": "STOP", "content": {"role": "model", "parts": [{"text": "polished on gemini"}]}}
                    ],
                    "usageMetadata": {"promptTokenCount": 35, "candidatesTokenCount": 6},
                }
            return 404, {}

        _MultiProviderStub.handler_fn = _handle

        store = SessionStore(self.root / "sessions.sqlite3")
        created = session_inference.create(
            store,
            session_id="sess-open-swap",
            task_id="task-swap-1",
            run_id="run-swap-1",
            task_request="Write hello world",
            instructions=[("system", "Be concise.")],
            model_id="ollama/qwen2.5-coder:14b",
            idempotency_key="create-open-swap",
        )
        self.assertEqual(created["model_epoch"], 0)
        step1 = session_inference.drive(store, "sess-open-swap", ollama_cred, base_url=self.base, root=self.cred_root)
        self.assertEqual(step1["outcome"], "completed")

        swapped = session_inference.swap_model(
            store, "sess-open-swap", "gemini-2.5-pro", gemini_cred, base_url=self.base, root=self.cred_root
        )
        self.assertEqual(swapped["status"], "completed")
        self.assertEqual(swapped["to_epoch"], 1)

        session_inference.append_user_message(store, "sess-open-swap", "Now polish it.")
        step2 = session_inference.drive(store, "sess-open-swap", gemini_cred, base_url=self.base, root=self.cred_root)
        self.assertEqual(step2["outcome"], "completed")
        snap = store.get("sess-open-swap")
        self.assertEqual(snap["metadata"]["model_profile_ref"]["id"], "gemini-2.5-pro")

    def test_cli_auth_add_key_gemini_add_local_and_schema_validation(self):
        state = self.root / "unused-state"

        def _invoke(*args, stdin_text=""):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), \
                    mock.patch.object(sys, "stdin", io.StringIO(stdin_text)), \
                    mock.patch.object(credentials, "config_directory", return_value=self.cred_root):
                code = harness_main(["--state-dir", str(state), *args])
            payload = json.loads(out.getvalue())
            _validator().validate(payload)
            return code, payload

        code, res = _invoke("auth", "add-key", "--provider", "gemini", "--store", "file", stdin_text="gem-key-9999\n")
        self.assertEqual(code, 0)
        self.assertEqual(res["result"]["auth"]["profile"]["provider"], "gemini")

        code2, res2 = _invoke("auth", "add-local", "--base-url", self.base, "--store", "file")
        self.assertEqual(code2, 0)
        self.assertEqual(res2["result"]["auth"]["operation"], "add-local")
        self.assertEqual(res2["result"]["auth"]["profile"]["mode"], "local")

    def test_ux_cli_models_and_draft_to_fallback_escalation_on_until_pass(self):
        # Create a real Git repo with a check expecting VALUE = 2.
        repo = self.root / "repo"
        repo.mkdir()
        for cmd in (
            ["git", "-C", str(repo), "init", "-b", "main"],
            ["git", "-C", str(repo), "config", "user.name", "Test"],
            ["git", "-C", str(repo), "config", "user.email", "t@example.invalid"],
            ["git", "-C", str(repo), "config", "commit.gpgSign", "false"],
        ):
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (repo / "val.py").write_text("VALUE = 0\n", encoding="utf-8")
        (repo / "check.py").write_text("import val; assert val.VALUE == 2, val.VALUE\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "--all"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, stdout=subprocess.DEVNULL)

        credentials.add_key("gemini", "gem-esc-key", store="file", root=self.cred_root)
        seen_providers: list[str] = []
        ollama_turns = [0]
        gemini_turns = [0]

        def _handle(method, path, headers, body):
            if method == "GET" and path == "/v1/models":
                return 200, {"data": [{"id": "qwen2.5-coder:14b"}]}
            if path == "/v1/chat/completions":
                seen_providers.append("ollama")
                ollama_turns[0] += 1
                if ollama_turns[0] == 1:
                    # Draft model writes VALUE = 1 (fails check expecting 2).
                    return 200, {
                        "id": "o-t1",
                        "model": "qwen2.5-coder:14b",
                        "choices": [{
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [{
                                    "id": "c-o1",
                                    "type": "function",
                                    "function": {
                                        "name": "write_file",
                                        "arguments": json.dumps({"path": "val.py", "content": "VALUE = 1\n"}),
                                    },
                                }],
                            },
                        }],
                        "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                    }
                return 200, {
                    "id": "o-t2",
                    "model": "qwen2.5-coder:14b",
                    "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "Drafted VALUE = 1."}}],
                    "usage": {"prompt_tokens": 25, "completion_tokens": 6},
                }
            if path.endswith(":countTokens"):
                return 200, {"totalTokens": 60}
            if path.endswith(":generateContent"):
                seen_providers.append("gemini")
                gemini_turns[0] += 1
                if gemini_turns[0] == 1:
                    # Escalated Gemini model fixes VALUE = 2!
                    return 200, {
                        "responseId": "g-t1",
                        "modelVersion": "gemini-2.5-pro",
                        "candidates": [{
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [{
                                    "functionCall": {
                                        "name": "write_file",
                                        "args": {"path": "val.py", "content": "VALUE = 2\n"},
                                    }
                                }],
                            },
                        }],
                        "usageMetadata": {"promptTokenCount": 60, "candidatesTokenCount": 12},
                    }
                return 200, {
                    "responseId": "g-t2",
                    "modelVersion": "gemini-2.5-pro",
                    "candidates": [{
                        "finishReason": "STOP",
                        "content": {"role": "model", "parts": [{"text": "Fixed VALUE = 2 on Gemini."}]},
                    }],
                    "usageMetadata": {"promptTokenCount": 70, "candidatesTokenCount": 8},
                }
            return 404, {}

        _MultiProviderStub.handler_fn = _handle

        # Check `maxcode models` output first.
        models_out = io.StringIO()
        with mock.patch.object(providers, "OLLAMA_BASE_URL", self.base):
            rc = ux_cli.main(["models"], out=models_out, err=io.StringIO(), credential_root=self.cred_root)
        self.assertEqual(rc, 0)
        self.assertIn("gemini-2.5-pro", models_out.getvalue())
        self.assertIn("ollama/qwen2.5-coder:14b", models_out.getvalue())

        # Now run end-to-end draft (ollama) -> escalate (gemini-2.5-pro) via --until-pass!
        state_dir = self.root / "state"
        out, err = io.StringIO(), io.StringIO()

        def _inline_launch(self_rt, task_id):
            supervisor.supervise(
                self_rt, task_id, base_url=self.base, credential_root=self.cred_root
            )
            return None

        with mock.patch.object(Runtime, "launch", _inline_launch):
            code = ux_cli.main(
                [
                    "--state-dir", str(state_dir),
                    "--repo", str(repo),
                    "--model", "ollama/qwen2.5-coder:14b",
                    "--fallback-model", "gemini-2.5-pro",
                    "--base-url", self.base,
                    "--check", "%s check.py" % sys.executable,
                    "--until-pass",
                    "--max-retries", "2",
                    "--yes",
                    "Set VALUE to 2",
                ],
                out=out,
                err=err,
                credential_root=self.cred_root,
            )
        self.assertEqual(code, 0, err.getvalue() + "\n" + out.getvalue())
        self.assertIn("escalating model ollama/qwen2.5-coder:14b → gemini-2.5-pro", out.getvalue())
        self.assertIn("ollama", seen_providers)
        self.assertIn("gemini", seen_providers)
        self.assertEqual((repo / "val.py").read_text(encoding="utf-8"), "VALUE = 2\n")


if __name__ == "__main__":
    unittest.main()
