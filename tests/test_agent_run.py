import base64
import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from harness_runtime.agent_run import run_agent
from harness_runtime.control import Runtime
from harness_runtime.store import agent_config
from harness_runtime.supervisor import supervise
from harness_state import Conflict, InvalidSnapshot

from test_providers import ProviderTestCase, StubProvider, invoke, sse, valid_cli

TEXT_TURN = {"type": "response.completed",
             "response": {"id": "resp_1", "status": "completed", "model": "gpt-6.1-sol",
                          "output": [{"type": "message", "role": "assistant",
                                      "content": [{"type": "output_text", "text": "done"}]}],
                          "usage": {}}}

TOOL_TURN = {"type": "response.completed",
             "response": {"id": "resp_2", "status": "completed", "model": "gpt-6.1-sol",
                          "output": [
                              {"type": "reasoning", "summary": []},
                              {"type": "function_call", "call_id": "call_9",
                               "name": "ls", "arguments": "{\"path\": \".\"}"},
                              {"type": "message", "role": "assistant",
                               "content": [{"type": "output_text", "text": "one moment"}]}],
                          "usage": {}}}


def agent_request(credential, **overrides):
    config = {"fixture": "agent", "model": "gpt-6.1-sol",
              "credential": credential, "task": "List the directory.",
              "instructions": [{"authority": "system",
                                "text": "You are a coding agent."}],
              "tools": None, "max_steps": 8, "output_limit": 4096}
    config.update(overrides)
    return config


class AgentConfigTests(unittest.TestCase):
    def valid(self):
        return agent_request("cred-" + "0" * 8 + "-0000-0000-0000-000000000000")

    def test_valid_config_is_preserved(self):
        config = self.valid()
        self.assertEqual(agent_config(config), config)

    def test_rejects(self):
        bad = [
            dict(self.valid(), model="mystery"),
            dict(self.valid(), credential="not-a-profile"),
            dict(self.valid(), task=""),
            dict(self.valid(), instructions=[]),
            dict(self.valid(), instructions=[{"authority": "user", "text": "x"}]),
            dict(self.valid(), instructions=[{"authority": "system"}]),
            dict(self.valid(), tools=[{"name": "t"}]),
            dict(self.valid(), max_steps=0),
            {k: v for k, v in self.valid().items() if k != "task"},
        ]
        for config in bad:
            with self.assertRaises(InvalidSnapshot, msg=str(config)[:80]):
                agent_config(config)


class AgentRunTests(ProviderTestCase):
    def setUp(self):
        super().setUp()
        self.runtime = Runtime(self.root / "state")

    def submit(self, **overrides):
        config = agent_request(self.openai_key, **overrides)
        receipt = self.runtime.store.submit(config, idempotency_key="submit-1")
        return receipt["snapshot"]["task_id"]

    def serve(self, event):
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 42}')
        self.route("/v1/responses", 200, sse(event), "text/event-stream")

    def session(self, task_id):
        session_id = self.runtime.store.get(task_id)["session"]["session_id"]
        return self.runtime.store.database.get(session_id)

    def test_submit_binds_a_session_identity_without_creating_it(self):
        task_id = self.submit()
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual(snapshot["execution_profile"], "session_inference")
        self.assertIsNone(snapshot["session"])  # binds when the run creates it
        with self.runtime.store.database._transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)
        with self.assertRaises(Conflict):
            self.runtime.store.session_projection(task_id)
        for kwargs in ({"workspace_request": {"repository": "/tmp", "base_revision": None}},
                       {"required_limits": {"memory_bytes": 1024}},
                       {"sandbox_required": True}):
            with self.assertRaises(Exception):
                self.runtime.store.submit(agent_request(self.openai_key),
                                          idempotency_key="bad", **kwargs)

    def test_text_turn_finishes_the_run(self):
        task_id = self.submit()
        self.serve(TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["run_state"], snapshot["reason_code"]),
                         ("finished", "inference_completed"))
        session = self.session(task_id)
        self.assertEqual(len(session["conversation"]["messages"]), 2)
        self.assertEqual(len(session["metadata"]["invocation_refs"]), 1)
        output = self.runtime.store.output_after(
            task_id, {"stream": "fixture_output", "task_id": task_id, "offset": 0})
        self.assertEqual(base64.b64decode(output["data"]).decode(), "done\n")
        # Task-control events carry no diagnostic session checkpoints.
        with self.runtime.store.database._transaction() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM runtime_session_events WHERE task_id = ?",
                (task_id,)).fetchone()[0], 0)

    def test_tool_proposals_finish_awaiting_dispatch(self):
        task_id = self.submit(tools=[{"name": "ls", "description": "list",
                                      "parameters": {"type": "object"}}])
        self.serve(TOOL_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["run_state"], snapshot["reason_code"]),
                         ("finished", "awaiting_tool_dispatch"))
        operations = self.session(task_id)["metadata"]["operations"]
        self.assertEqual([op["state"] for op in operations], ["proposed"])

    def test_usage_limit_pauses_then_fails_and_commits_nothing(self):
        task_id = self.submit()
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 42}')
        self.route("/v1/responses", 429, b'{"error": {"message": "quota"}}')
        owner = "owner-test"
        record = self.runtime.store.claim(task_id, owner, os.getpid())
        self.assertIsNotNone(record)
        run_agent(self.runtime, record, owner, record["owner_generation"],
                  lambda: False, base_url=self.base, credential_root=self.root,
                  pause_seconds=0, pause_retries=1)
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["run_state"], snapshot["reason_code"]),
                         ("failed", "usage_limit"))
        self.assertEqual(self.session(task_id)["state_version"], 1)
        # Each pause is one counted, refused billed call.
        self.assertEqual(len(StubProvider.calls), 4)

    def test_pause_honours_durable_cancellation(self):
        task_id = self.submit()
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 42}')
        self.route("/v1/responses", 429, b'{"error": {"message": "quota"}}')
        owner = "owner-test"
        record = self.runtime.store.claim(task_id, owner, os.getpid())
        finished = threading.Event()

        def drive_run():
            run_agent(self.runtime, record, owner, record["owner_generation"],
                      lambda: False, base_url=self.base,
                      credential_root=self.root,
                      pause_seconds=30, pause_retries=99)
            finished.set()

        thread = threading.Thread(target=drive_run, daemon=True)
        thread.start()
        time.sleep(0.5)  # let the run reach its pause
        self.runtime.store.cancel(task_id, idempotency_key="cancel-1")
        self.assertTrue(finished.wait(10))
        self.assertEqual(self.runtime.store.get(task_id)["run_state"], "cancelled")

    def test_cli_submits_then_the_run_completes(self):
        code, response = invoke(
            ["--state-dir", str(self.runtime.directory), "run",
             "--fixture", "agent", "--model", "gpt-6.1-sol",
             "--credential", self.openai_key, "--task", "Say hi.",
             "--instructions", "-", "--idempotency-key", "cli-1", "--enqueue"],
            stdin_text=json.dumps([{"authority": "system",
                                    "text": "You are a coding agent."}]))
        self.assertEqual(code, 0)
        valid_cli(response)
        snapshot = response["result"]["snapshot"]
        self.assertEqual(snapshot["config"]["fixture"], "agent")
        self.assertEqual(snapshot["execution_profile"], "session_inference")
        task_id = snapshot["task_id"]
        self.serve(TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        self.assertEqual(self.runtime.store.get(task_id)["run_state"], "finished")

    def test_cli_rejects_missing_agent_fields(self):
        code, response = invoke(
            ["--state-dir", str(self.runtime.directory), "run",
             "--fixture", "agent", "--idempotency-key", "cli-2", "--enqueue"])
        self.assertEqual(code, 2)
        self.assertIsNotNone(response["error"])

    def test_session_projection_refuses_agent_tasks(self):
        task_id = self.submit()
        self.serve(TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        with self.assertRaises(Conflict):
            self.runtime.store.session_projection(task_id)
        # The canonical session itself reads cleanly through its own store.
        self.assertTrue(self.session(task_id)["session_id"].startswith("session-"))


if __name__ == "__main__":
    unittest.main()
