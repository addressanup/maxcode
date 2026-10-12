import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from harness_runtime import inference, providers
from harness_runtime.cli import main
from harness_runtime.providers import ProviderError
from harness_state import InvalidSnapshot, NotFound

from test_providers import (ANTHROPIC_MESSAGE, OPENAI_COMPLETED, KEY, ANTHROPIC_KEY,
                            ProviderTestCase, StubProvider, invoke, sse, valid_cli)


class AdmitTests(ProviderTestCase):
    def route_both(self, provider="openai"):
        if provider == "openai":
            self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 4321}')
            self.route("/v1/responses", 200, sse(OPENAI_COMPLETED), "text/event-stream")
        else:
            self.route("/v1/messages/count_tokens", 200, b'{"input_tokens": 77}')
            self.route("/v1/messages", 200, json.dumps(ANTHROPIC_MESSAGE).encode())

    def test_counts_then_dispatches_and_binds(self):
        self.route_both()
        record = inference.admit("gpt-6.1-sol", self.openai_key, self.invocation(),
                                 base_url=self.base, root=self.root)
        paths = [call[1] for call in StubProvider.calls]
        self.assertEqual(paths, ["/v1/responses/input_tokens", "/v1/responses"])
        self.assertTrue(record["invocation_id"].startswith("inv-"))
        self.assertEqual(record["model_epoch"], 0)
        self.assertEqual((record["model_profile"], record["provider"],
                          record["credential_profile"], record["credential_mode"]),
                         ("gpt-6.1-sol", "openai", self.openai_key, "api_key"))
        self.assertEqual(record["counted_input_tokens"], 4321)
        self.assertEqual(record["request_id"], "resp_1")
        self.assertEqual(record["stop_reason"], "tool_calls")
        self.assertEqual(record["usage"]["input_tokens"], 100)
        self.assertNotIn(KEY, json.dumps(record))

    def test_over_window_is_refused_before_the_billed_call(self):
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 300000}')
        with self.assertRaises(ProviderError) as caught:
            inference.admit("gpt-6.1-sol", self.openai_key, self.invocation(),
                            base_url=self.base, root=self.root)
        self.assertEqual(caught.exception.code, "context_window")
        self.assertEqual([call[1] for call in StubProvider.calls],
                         ["/v1/responses/input_tokens"])

    def test_anthropic_invocation(self):
        self.route_both("anthropic")
        record = inference.admit("claude-haiku-5-5", self.anthropic_key,
                                 self.invocation("anthropic"),
                                 base_url=self.base, root=self.root)
        self.assertEqual([call[1] for call in StubProvider.calls],
                         ["/v1/messages/count_tokens", "/v1/messages"])
        self.assertEqual((record["provider"], record["credential_mode"],
                          record["counted_input_tokens"], record["stop_reason"]),
                         ("anthropic", "api_key", 77, "tool_calls"))
        self.assertNotIn(ANTHROPIC_KEY, json.dumps(record))

    def test_plan_mode_uses_the_fresh_access_token(self):
        self.route_both()
        meta = {"provider": "openai", "mode": "chatgpt_plan"}
        with mock.patch.object(inference, "describe", return_value=meta), \
                mock.patch.object(providers, "describe", return_value=meta), \
                mock.patch("harness_runtime.chatgpt_auth.fresh_access_token",
                           return_value=KEY) as fresh:
            record = inference.admit("gpt-6.1-sol", "cred-x", self.invocation(),
                                     base_url=self.base, root=self.root)
        self.assertEqual(record["credential_mode"], "chatgpt_plan")
        self.assertEqual(StubProvider.calls[0][2]["authorization"], "Bearer " + KEY)
        self.assertEqual(fresh.call_count, 2)  # counting and dispatch each resolve fresh

    def test_failures_keep_their_reasons(self):
        self.route_both()
        with self.assertRaises(NotFound):
            inference.admit("bad-model", self.openai_key, self.invocation(),
                            base_url=self.base, root=self.root)
        with self.assertRaises(InvalidSnapshot):  # openai key against claude
            inference.admit("claude-haiku-5-5", self.openai_key,
                            self.invocation("anthropic"), base_url=self.base, root=self.root)
        with self.assertRaises(InvalidSnapshot):
            inference.admit("gpt-6.1-sol", self.openai_key, {"items": 5},
                            base_url=self.base, root=self.root)
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 10}')
        self.route("/v1/responses", 429, b'{"error": {"message": "quota"}}')
        with self.assertRaises(ProviderError) as caught:
            inference.admit("gpt-6.1-sol", self.openai_key, self.invocation(),
                            base_url=self.base, root=self.root)
        self.assertEqual(caught.exception.code, "usage_limit")


class InferCliTests(ProviderTestCase):
    """The CLI surface, with the real admit path pointed at the stub."""

    def invoke(self, argv, stdin_text=""):
        admit = (lambda model_id, credential_id, invocation:
                 inference.admit(model_id, credential_id, invocation,
                                 base_url=self.base, root=self.root))
        with mock.patch("harness_runtime.cli.infer_admit", admit):
            return invoke(argv, stdin_text)

    def argv(self, model="gpt-6.1-sol", credential=None, invocation=None):
        argv = ["infer", "--model", model, "--credential", credential or self.openai_key]
        if invocation is not None:
            argv += ["--invocation", invocation]
        return argv

    def test_cli_success_is_schema_valid_and_secret_free(self):
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 42}')
        self.route("/v1/responses", 200, sse(OPENAI_COMPLETED), "text/event-stream")
        code, response = self.invoke(self.argv(),
                                     stdin_text=json.dumps(self.invocation()))
        self.assertEqual(code, 0)
        valid_cli(response)
        record = response["result"]["infer"]
        self.assertTrue(record["invocation_id"].startswith("inv-"))
        self.assertNotIn(KEY, json.dumps(response))

    def test_cli_reads_an_invocation_file(self):
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 42}')
        self.route("/v1/responses", 200, sse(OPENAI_COMPLETED), "text/event-stream")
        path = self.root / "request.json"
        path.write_text(json.dumps(self.invocation()))
        code, response = self.invoke(self.argv(invocation=str(path)))
        self.assertEqual(code, 0)
        self.assertEqual(response["result"]["infer"]["stop_reason"], "tool_calls")

    def test_cli_failures_map_to_exit_codes(self):
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 42}')
        self.route("/v1/responses", 429, b'{"error": {"message": "quota"}}')
        code, response = self.invoke(self.argv(), stdin_text=json.dumps(self.invocation()))
        self.assertEqual((code, response["error"]["code"]), (8, "usage_limit"))

        code, response = self.invoke(self.argv(), stdin_text="{not json")
        self.assertEqual((code, response["error"]["code"]), (2, "invalid_snapshot"))

        code, response = self.invoke(self.argv(), stdin_text=json.dumps({"items": 7}))
        self.assertEqual((code, response["error"]["code"]), (2, "invalid_snapshot"))

        code, response = self.invoke(self.argv(invocation=str(self.root / "missing.json")))
        self.assertEqual((code, response["error"]["code"]), (2, "invalid_snapshot"))

        code, response = self.invoke(self.argv(model="nope"),
                                     stdin_text=json.dumps(self.invocation()))
        self.assertEqual((code, response["error"]["code"]), (2, "not_found"))

        code, response = self.invoke(self.argv(credential="cred-none"),
                                     stdin_text=json.dumps(self.invocation()))
        self.assertEqual((code, response["error"]["code"]), (2, "not_found"))

    def test_usage_limit_failure_is_schema_valid(self):
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 42}')
        self.route("/v1/responses", 429, b'{"error": {"message": "quota"}}')
        code, response = self.invoke(self.argv(), stdin_text=json.dumps(self.invocation()))
        valid_cli(response)
        self.assertNotIn(KEY, json.dumps(response))

    def test_tty_stdin_is_refused(self):
        stdin = mock.Mock()
        stdin.isatty.return_value = True
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", out):
            code = main(self.argv())
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
