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

READ_TURN = {"type": "response.completed",
             "response": {"id": "resp_3", "status": "completed", "model": "gpt-6.1-sol",
                          "output": [
                              {"type": "function_call", "call_id": "call_r",
                               "name": "read_file", "arguments": "{\"path\": \"notes.txt\"}"}],
                          "usage": {}}}


def read_turn(path):
    event = json.loads(json.dumps(READ_TURN))
    event["response"]["output"][0]["arguments"] = json.dumps({"path": path})
    return event


READ_TOOL = {"name": "read_file", "description": "Read a file inside the root",
             "parameters": {"type": "object",
                            "properties": {"path": {"type": "string"}},
                            "required": ["path"]}}


def agent_request(credential, **overrides):
    config = {"fixture": "agent", "model": "gpt-6.1-sol",
              "credential": credential, "task": "List the directory.",
              "instructions": [{"authority": "system",
                                "text": "You are a coding agent."}],
              "tools": None, "policy": {}, "max_steps": 8, "output_limit": 4096}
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

    def serve_turns(self, *events):
        """Answer each billed call with the next event, repeating the last."""
        queue = list(events)
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 42}')
        StubProvider.routes["/v1/responses"] = (
            lambda: (200, "text/event-stream",
                     sse(queue.pop(0) if queue else events[-1])))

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

    def test_unexecutable_tools_are_denied_until_the_step_limit(self):
        task_id = self.submit(tools=[{"name": "ls", "description": "list",
                                      "parameters": {"type": "object"}}])
        self.serve(TOOL_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["run_state"], snapshot["reason_code"]),
                         ("finished", "step_limit"))
        session = self.session(task_id)
        operations = session["metadata"]["operations"]
        self.assertEqual([op["state"] for op in operations], ["failed"] * 8)
        denials = [m for m in session["conversation"]["messages"]
                   if m["role"] == "tool"]
        document = json.loads(self.runtime.store.database.get_artifact(
            session["session_id"], denials[0]["content_ref"]))
        self.assertEqual(document["outcome"], "denied")
        self.assertEqual(document["call_id"], "call_9")
        self.assertIn("no executor", document["blocks"][-1]["text"])

    def test_read_file_dispatches_and_the_run_completes(self):
        (self.root / "notes.txt").write_text("remember this")
        task_id = self.submit(tools=[READ_TOOL],
                              policy={"read_root": str(self.root)})
        self.serve_turns(read_turn("notes.txt"), TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["run_state"], snapshot["reason_code"]),
                         ("finished", "inference_completed"))
        session = self.session(task_id)
        operation, = session["metadata"]["operations"]
        self.assertEqual(operation["state"], "succeeded")
        self.assertTrue(operation["dispatch_record_ref"].startswith("dispatch-"))
        result = json.loads(self.runtime.store.database.get_artifact(
            session["session_id"], operation["result_ref"]))
        self.assertEqual(result["call_id"], "call_r")
        self.assertEqual(result["blocks"][0]["text"], "remember this")
        # The model saw the tool result as a normal tool_result item.
        sent = json.loads(StubProvider.calls[-1][3])
        result_item = [i for i in sent["input"] if i.get("type") == "function_call_output"]
        self.assertEqual(json.loads(result_item[0]["output"])[0]["text"],
                         "remember this")

    def test_paths_outside_the_root_are_denied(self):
        (self.root / "notes.txt").write_text("remember this")
        task_id = self.submit(tools=[READ_TOOL],
                              policy={"read_root": str(self.root)})
        self.serve_turns(read_turn("../escape.txt"), TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        session = self.session(task_id)
        operation, = session["metadata"]["operations"]
        self.assertEqual(operation["state"], "failed")
        result = json.loads(self.runtime.store.database.get_artifact(
            session["session_id"], operation["result_ref"]))
        self.assertEqual(result["outcome"], "denied")
        self.assertIn("outside", result["blocks"][-1]["text"])

    def test_read_file_without_a_root_is_denied(self):
        task_id = self.submit(tools=[READ_TOOL])
        self.serve_turns(read_turn("notes.txt"), TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        operation, = self.session(task_id)["metadata"]["operations"]
        result = json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], operation["result_ref"]))
        self.assertEqual(result["outcome"], "denied")
        self.assertIn("read_root", result["blocks"][-1]["text"])

    def test_approval_policy_parks_the_proposal(self):
        task_id = self.submit(tools=[READ_TOOL],
                              policy={"read_root": str(self.root),
                                      "requires_approval": ["read_file"]})
        self.serve(READ_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["run_state"], snapshot["reason_code"]),
                         ("finished", "awaiting_approval"))
        session = self.session(task_id)
        operation, = session["metadata"]["operations"]
        self.assertEqual(operation["state"], "awaiting_approval")
        self.assertEqual(operation["approval_ref"], "approval-" + operation["operation_id"])
        self.assertEqual(session["metadata"]["approval_refs"],
                         [{"id": operation["approval_ref"], "version": 1}])

    def test_repeated_failures_stop_before_the_step_limit(self):
        task_id = self.submit(tools=[READ_TOOL], max_steps=16,
                              policy={"read_root": str(self.root)})
        self.serve(read_turn("missing.txt"))
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["run_state"], snapshot["reason_code"]),
                         ("failed", "repeated_failing_proposal"))
        operations = self.session(task_id)["metadata"]["operations"]
        # Eight recorded failures; the eighth carries the stop, no ninth call.
        self.assertEqual([op["state"] for op in operations], ["failed"] * 8)
        results = [json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], op["result_ref"]))
            for op in operations]
        self.assertNotIn("outcome", results[0])  # executions, not denials
        self.assertIn("read failed", results[0]["blocks"][-1]["text"])
        self.assertIn("same arguments", results[4]["blocks"][0]["text"])  # notice at 5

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
