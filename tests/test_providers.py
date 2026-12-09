import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import harness_runtime
from harness_runtime import providers
from harness_runtime.cli import main
from harness_runtime.credentials import add_key
from harness_runtime.providers import ProviderError, complete, count_tokens, probe, profile
from harness_state import InvalidSnapshot, NotFound

KEY = "sk-test-provider-key"
ANTHROPIC_KEY = "sk-ant-test-provider-key"


def invoke(argv, stdin_text=""):
    import io
    out = io.StringIO()
    with mock.patch.object(sys, "stdin", io.StringIO(stdin_text)), \
            mock.patch.object(sys, "stdout", out):
        code = main(argv)
    return code, json.loads(out.getvalue())


def valid_cli(response):
    schema = json.loads(Path(harness_runtime.__file__).with_name(
        "diagnostic-cli.v1.schema.json").read_text())
    from jsonschema import Draft202012Validator
    assert Draft202012Validator(schema).is_valid(response), response


class StubProvider(BaseHTTPRequestHandler):
    """Serves canned provider responses; records method, path, headers, body."""

    calls = []
    routes = {}

    def do_GET(self):
        StubProvider.calls.append(("GET", self.path, {k.lower(): v for k, v in self.headers.items()}, b""))
        self._answer()

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        StubProvider.calls.append(("POST", self.path, {k.lower(): v for k, v in self.headers.items()}, body))
        self._answer()

    def _answer(self):
        entry = self.routes.get(self.path, (500, "application/json", b"{}"))
        status, content_type, payload = entry() if callable(entry) else entry
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


def sse(*events):
    return b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events)


OPENAI_COMPLETED = {
    "type": "response.completed",
    "response": {
        "id": "resp_1", "status": "completed", "model": "gpt-6.1-sol-2026-09-01",
        "output": [
            {"type": "reasoning", "summary": [], "encrypted_content": "blob-bytes"},
            {"type": "function_call", "call_id": "call_9", "name": "run", "arguments": "{\"cmd\": \"ls\"}"},
            {"type": "message", "role": "assistant",
             "content": [{"type": "output_text", "text": "done"}]},
        ],
        "usage": {"input_tokens": 100, "output_tokens": 20,
                  "input_tokens_details": {"cached_tokens": 60}},
    },
}

ANTHROPIC_MESSAGE = {
    "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
    "content": [{"type": "thinking", "thinking": "t", "signature": "sig"},
                {"type": "tool_use", "id": "toolu_1", "name": "run", "input": {"cmd": "ls"}},
                {"type": "text", "text": "done"}],
    "stop_reason": "tool_use",
    "usage": {"input_tokens": 50, "output_tokens": 10,
              "cache_read_input_tokens": 30, "cache_creation_input_tokens": 5},
}


class ProviderTestCase(unittest.TestCase):
    def setUp(self):
        StubProvider.calls = []
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.server = HTTPServer(("127.0.0.1", 0), StubProvider)
        self.base = "http://127.0.0.1:%d" % self.server.server_port
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.openai_key = add_key("openai", KEY, store="file", root=self.root)["id"]
        self.anthropic_key = add_key("anthropic", ANTHROPIC_KEY, store="file", root=self.root)["id"]

    def route(self, path, status, payload, content_type="application/json"):
        StubProvider.routes[path] = (status, content_type, payload)

    def invocation(self, provider="openai"):
        opaque = {"openai": {"type": "opaque", "provider": "openai",
                             "blob": {"type": "reasoning", "x": 1}},
                  "anthropic": {"type": "opaque", "provider": "anthropic",
                                "blob": {"type": "thinking", "thinking": "t", "signature": "s"}}}[provider]
        items = [{"role": "user", "content": [{"type": "text", "text": "hi"}]},
                 {"role": "assistant", "content": [opaque,
                                                 {"type": "tool_call", "id": "c1",
                                                  "name": "run", "input": {"cmd": "ls"}}]},
                 {"type": "tool_result", "call_id": "c1",
                  "content": [{"type": "text", "text": "out"}]}]
        if provider == "openai":
            items.append({"type": "opaque", "provider": "openai",
                          "blob": {"type": "reasoning", "x": 1}})
        return {"instructions": "be brief", "items": items,
                "tools": [{"name": "run", "description": "run", "parameters": {"type": "object"}}]}


class OpenAIRequestTests(ProviderTestCase):
    def test_request_shape_and_constraints(self):
        self.route("/v1/responses", 200, sse(OPENAI_COMPLETED), "text/event-stream")
        result = complete("gpt-6.1-sol", self.invocation(), self.openai_key,
                          base_url=self.base, root=self.root)
        method, path, headers, body = StubProvider.calls[0]
        self.assertEqual(path, "/v1/responses")
        self.assertEqual(headers["authorization"], "Bearer " + KEY)
        sent = json.loads(body)
        self.assertEqual((sent["store"], sent["stream"], sent["model"]), (False, True, "gpt-6.1-sol"))
        self.assertEqual(sent["instructions"], "be brief")
        self.assertEqual(sent["max_output_tokens"], 32768)
        kinds = [item["type"] for item in sent["input"]]
        self.assertEqual(kinds, ["message", "reasoning", "function_call",
                                 "function_call_output", "reasoning"])
        self.assertEqual(sent["input"][1], {"type": "reasoning", "x": 1})
        self.assertEqual(sent["tools"], [{"type": "function", "name": "run", "description": "run",
                                          "parameters": {"type": "object"}}])
        self.assertEqual(result["stop_reason"], "tool_calls")
        self.assertEqual(result["model"], "gpt-6.1-sol-2026-09-01")
        self.assertEqual(result["usage"]["cached_input_tokens"], 60)
        block_types = [b["type"] for b in result["blocks"]]
        self.assertEqual(block_types, ["opaque", "tool_call", "text"])
        self.assertNotIn(KEY, json.dumps(result))

    def test_plan_mode_drops_output_limit(self):
        self.route("/v1/responses", 200, sse(OPENAI_COMPLETED), "text/event-stream")
        with mock.patch("harness_runtime.chatgpt_auth.fresh_access_token",
                        return_value=KEY), \
                mock.patch.object(providers, "describe",
                                  return_value={"provider": "openai", "mode": "chatgpt_plan"}):
            complete("gpt-6.1-sol", self.invocation(), "cred-x",
                     mode="chatgpt_plan", base_url=self.base, root=self.root)
        sent = json.loads(StubProvider.calls[0][3])
        self.assertNotIn("max_output_tokens", sent)
        self.assertEqual((sent["store"], sent["stream"]), (False, True))
        self.assertEqual(StubProvider.calls[0][2]["authorization"], "Bearer " + KEY)

    def test_errors_map_to_reasons(self):
        cases = [(401, "authentication"), (403, "authentication"), (404, "model_unavailable"),
                 (429, "usage_limit"), (503, "provider_unavailable"),
                 (400, "provider_error")]
        for status, reason in cases:
            payload = b'{"error": {"message": "bad", "type": "x"}}'
            if status == 400:
                payload = b'{"error": {"message": "prompt is too long"}}'
                reason = "context_window"
            self.route("/v1/responses", status, payload)
            with self.subTest(status=status):
                with self.assertRaises(ProviderError) as caught:
                    complete("gpt-6.1-sol", self.invocation(), self.openai_key,
                             base_url=self.base, root=self.root)
                self.assertEqual(caught.exception.code, reason)
                self.assertNotIn(KEY, str(caught.exception))

    def test_malformed_and_incomplete_streams(self):
        self.route("/v1/responses", 200, b"data: {not json}\n\n", "text/event-stream")
        with self.assertRaises(ProviderError):
            complete("gpt-6.1-sol", self.invocation(), self.openai_key,
                     base_url=self.base, root=self.root)
        self.route("/v1/responses", 200, sse({"type": "response.created"}), "text/event-stream")
        with self.assertRaises(ProviderError) as caught:
            complete("gpt-6.1-sol", self.invocation(), self.openai_key,
                     base_url=self.base, root=self.root)
        self.assertEqual(caught.exception.code, "provider_error")

    def test_count_tokens(self):
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 4321}')
        count = count_tokens("gpt-6.1-sol", self.invocation(), self.openai_key,
                             base_url=self.base, root=self.root)
        self.assertEqual(count, 4321)
        self.assertNotIn("store", json.loads(StubProvider.calls[0][3]))

    def test_custom_responses_model_does_not_inherit_pinned_reasoning(self):
        self.route("/v1/responses", 200, sse(OPENAI_COMPLETED), "text/event-stream")
        complete("openai/gpt-4.1-mini", self.invocation(), self.openai_key,
                 base_url=self.base, root=self.root)
        sent = json.loads(StubProvider.calls[0][3])
        self.assertNotIn("reasoning", sent)
        self.assertEqual(sent["max_output_tokens"], 4096)

    def test_default_plan_preflight_refuses_before_loading_tokens(self):
        with mock.patch.object(providers, "describe", return_value={"mode": "chatgpt_plan"}), \
                mock.patch.object(providers, "_credential_secret") as secret:
            with self.assertRaisesRegex(ProviderError, "Use the Codex CLI"):
                count_tokens("gpt-6.1-sol", self.invocation(), "cred-plan")
        secret.assert_not_called()
        self.assertEqual(StubProvider.calls, [])


class AnthropicRequestTests(ProviderTestCase):
    def test_request_and_response(self):
        self.route("/v1/messages", 200, json.dumps(ANTHROPIC_MESSAGE).encode())
        result = complete("claude-haiku-5-5", self.invocation("anthropic"), self.anthropic_key,
                          base_url=self.base, root=self.root)
        method, path, headers, body = StubProvider.calls[0]
        self.assertEqual(headers["x-api-key"], ANTHROPIC_KEY)
        self.assertEqual(headers["anthropic-version"], "2023-06-01")
        sent = json.loads(body)
        self.assertEqual(sent["system"], "be brief")
        self.assertEqual(sent["max_tokens"], 32768)
        roles = [m["role"] for m in sent["messages"]]
        self.assertEqual(roles, ["user", "assistant", "user"])
        self.assertEqual(sent["messages"][1]["content"][0],
                         {"type": "thinking", "thinking": "t", "signature": "s"})
        self.assertEqual(sent["messages"][1]["content"][1]["type"], "tool_use")
        self.assertEqual(sent["messages"][2]["content"][0]["type"], "tool_result")
        self.assertEqual(sent["tools"][0]["input_schema"], {"type": "object"})
        self.assertEqual(result["stop_reason"], "tool_calls")
        self.assertEqual([b["type"] for b in result["blocks"]], ["opaque", "tool_call", "text"])
        self.assertEqual(result["usage"]["cached_input_tokens"], 30)
        self.assertNotIn(ANTHROPIC_KEY, json.dumps(result))

    def test_wrong_provider_and_mode_are_refused(self):
        self.route("/v1/messages", 200, json.dumps(ANTHROPIC_MESSAGE).encode())
        with self.assertRaises(InvalidSnapshot):
            complete("claude-haiku-5-5", self.invocation("anthropic"), self.openai_key,
                     base_url=self.base, root=self.root)
        with self.assertRaises(InvalidSnapshot):
            complete("claude-haiku-5-5", self.invocation("anthropic"), self.anthropic_key,
                     mode="chatgpt_plan", base_url=self.base, root=self.root)
        self.assertEqual(StubProvider.calls, [])

    def test_opaque_items_stay_with_their_provider(self):
        self.route("/v1/messages", 200, json.dumps(ANTHROPIC_MESSAGE).encode())
        standalone = {"items": [{"type": "opaque", "provider": "anthropic", "blob": {}}]}
        with self.assertRaises(InvalidSnapshot):
            complete("claude-haiku-5-5", standalone, self.anthropic_key,
                     base_url=self.base, root=self.root)
        foreign = self.invocation("anthropic")
        foreign["items"][1]["content"][0] = {"type": "opaque", "provider": "openai", "blob": {}}
        with self.assertRaises(InvalidSnapshot):
            complete("claude-haiku-5-5", foreign, self.anthropic_key,
                     base_url=self.base, root=self.root)
        with self.assertRaises(InvalidSnapshot):
            complete("gpt-6.1-sol", {"items": [{"type": "opaque", "provider": "anthropic",
                                                "blob": {}}]}, self.openai_key,
                     base_url=self.base, root=self.root)
        self.assertEqual(StubProvider.calls, [])

    def test_count_tokens(self):
        self.route("/v1/messages/count_tokens", 200, b'{"input_tokens": 77}')
        count = count_tokens("claude-haiku-5-5", self.invocation("anthropic"), self.anthropic_key,
                             base_url=self.base, root=self.root)
        self.assertEqual(count, 77)
        sent = json.loads(StubProvider.calls[0][3])
        self.assertEqual(set(sent), {"model", "messages", "system", "tools"})


class GeminiRequestTests(ProviderTestCase):
    def test_signed_function_and_text_parts_round_trip_and_count(self):
        key_id = add_key("gemini", "test-stub-key", store="file", root=self.root)["id"]
        model = "gemini/gemini-3-pro-preview"
        path = "/v1beta/models/gemini-3-pro-preview"
        native_parts = [
            {"text": "Checking", "thoughtSignature": "signed-text"},
            {"functionCall": {"name": "run", "args": {"cmd": "ls"}},
             "thoughtSignature": "signed-function"},
        ]
        self.route(path + ":generateContent", 200, json.dumps({
            "candidates": [{"content": {"parts": native_parts}}],
        }).encode())
        invocation = {"instructions": "Do not edit", "items": [
            {"role": "user", "content": [{"type": "text", "text": "Inspect"}]}
        ], "tools": [{"name": "run", "description": "Read", "parameters": {"type": "object"}}]}
        result = complete(model, invocation, key_id, base_url=self.base, root=self.root)
        blocks = []
        for block in result["blocks"]:
            if block["type"] == "tool_call":
                block = {"type": "tool_call", "id": block["id"], "name": block["name"],
                         "input": json.loads(block["arguments"])}
            blocks.append(block)
        invocation["items"].extend([
            {"role": "assistant", "content": blocks},
            {"type": "tool_result", "call_id": "call_gemini_1",
             "content": [{"type": "text", "text": "Read-only result"}]},
        ])
        self.route(path + ":countTokens", 200, b'{"totalTokens": 98}')
        self.assertEqual(count_tokens(model, invocation, key_id, base_url=self.base, root=self.root), 98)
        counted = json.loads(StubProvider.calls[-1][3])["generateContentRequest"]
        self.assertEqual(counted["model"], "models/gemini-3-pro-preview")
        self.assertEqual(counted["contents"][1]["parts"], native_parts)
        self.assertIn("functionResponse", counted["contents"][2]["parts"][0])
        self.assertNotIn("generationConfig", counted)


class ProbeTests(ProviderTestCase):
    def test_plan_probe_uses_visible_slugs_in_server_order(self):
        self.route("/v1/models", 200, json.dumps({"models": [
            {"slug": "gpt-6.1-sol", "visibility": "list"},
            {"slug": "hidden-model", "visibility": "hide"},
            {"slug": "gpt-6-astra", "visibility": "list"},
            {"slug": "gpt-6.1-sol", "visibility": "list"},
            {"visibility": "list"},
        ]}).encode())
        with mock.patch("harness_runtime.providers.describe", return_value={
                "provider": "openai", "mode": "chatgpt_plan"}), \
                mock.patch("harness_runtime.providers._credential_secret", return_value=KEY):
            report = probe("cred-plan", base_url=self.base, root=self.root)
        self.assertEqual(report["models"], ["gpt-6.1-sol", "gpt-6-astra"])
        self.assertNotIn(KEY, json.dumps(report))

    def test_probe_lists_the_catalog_without_the_key(self):
        self.route("/v1/models", 200, json.dumps(
            {"data": [{"id": "gpt-6.1-sol"}, {"id": "gpt-6-luna"}, {"id": "x"}]}).encode())
        report = probe(self.openai_key, base_url=self.base, root=self.root)
        self.assertEqual(report["provider"], "openai")
        self.assertTrue(report["reachable"])
        self.assertIn("gpt-6.1-sol", report["models"])
        self.assertNotIn(KEY, json.dumps(report))

    def test_probe_failure_surfaces_the_reason(self):
        self.route("/v1/models", 401, b'{"error": {"message": "bad key"}}')
        with self.assertRaises(ProviderError) as caught:
            probe(self.openai_key, base_url=self.base, root=self.root)
        self.assertEqual(caught.exception.code, "authentication")
        self.assertNotIn(KEY, str(caught.exception))

    def test_doctor_probe_is_schema_valid(self):
        stub = {"credential_profile": "cred-1", "provider": "openai",
                "reachable": True, "models": ["m"], "error": None}
        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch("harness_runtime.cli.providers_probe", return_value=stub):
            code, response = invoke(["--state-dir", temporary, "doctor", "--probe", "cred-1"])
        self.assertEqual(code, 0)
        self.assertEqual(response["result"]["probe"], stub)
        valid_cli(response)


class ProfileTests(unittest.TestCase):
    def test_pinned_profiles(self):
        sol = profile("gpt-6.1-sol")
        self.assertEqual(sol["provider"], "openai")
        self.assertIn("chatgpt_plan", sol["credential_modes"])
        self.assertEqual(profile("claude-haiku-5-5")["credential_modes"], ("api_key",))
        self.assertEqual(profile("anthropic/claude-haiku-5-5")["usable_window_tokens"], 96_000)
        with self.assertRaises(NotFound):
            profile("gpt-5")


if __name__ == "__main__":
    unittest.main()
