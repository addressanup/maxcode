import base64
import hashlib
import json
import os
import sys
import threading
import time
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from harness_runtime import agent_gate
from harness_runtime.agent_run import run_agent
from harness_runtime.control import Runtime
from harness_runtime.store import agent_config
from harness_runtime.supervisor import supervise
from harness_state import Conflict, InvalidSnapshot, NotFound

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


def tool_turn(tool, call, **arguments):
    event = json.loads(json.dumps(READ_TURN))
    event["response"]["output"][0]["name"] = tool
    event["response"]["output"][0]["call_id"] = call
    event["response"]["output"][0]["arguments"] = json.dumps(arguments)
    return event


def write_turn(path, content):
    return tool_turn("write_file", "call_w", path=path, content=content)


def command_turn(*argv):
    return tool_turn("run_command", "call_c", argv=list(argv))


def two_read_turn(path_one, path_two):
    event = read_turn(path_one)
    second = dict(event["response"]["output"][0])
    second["call_id"] = "call_r2"
    second["arguments"] = json.dumps({"path": path_two})
    event["response"]["output"].append(second)
    return event


READ_TOOL = {"name": "read_file", "description": "Read a file inside the root",
             "parameters": {"type": "object",
                            "properties": {"path": {"type": "string"}},
                            "required": ["path"]}}

WRITE_TOOL = {"name": "write_file", "description": "Write a file inside the root",
              "parameters": {"type": "object",
                             "properties": {"path": {"type": "string"},
                                            "content": {"type": "string"}},
                             "required": ["path", "content"]}}

COMMAND_TOOL = {"name": "run_command", "description": "Run an allowed command",
                "parameters": {"type": "object",
                               "properties": {"argv": {"type": "array"}},
                               "required": ["argv"]}}

EDIT_TOOL = {"name": "edit_file",
             "description": "Replace one unique text span inside the root",
             "parameters": {"type": "object",
                            "properties": {"path": {"type": "string"},
                                           "old": {"type": "string"},
                                           "new": {"type": "string"}},
                            "required": ["path", "old", "new"]}}


def edit_turn(path, old, new):
    return tool_turn("edit_file", "call_e", path=path, old=old, new=new)


LIST_TOOL = {"name": "list_files",
             "description": "List files inside the read root",
             "parameters": {"type": "object",
                            "properties": {"path": {"type": "string"}},
                            "required": []}}


def agent_request(credential, **overrides):
    config = {"fixture": "agent", "model": "gpt-6.1-sol",
              "credential": credential, "task": "List the directory.",
              "instructions": [{"authority": "system",
                                "text": "You are a coding agent."}],
              "tools": None, "policy": {}, "contract": None,
              "max_steps": 8, "output_limit": 4096, "guidance": [], "context": []}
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
            dict(self.valid(), policy={"budget": "flat"}),
            dict(self.valid(), policy={"budget": {"max_operations": 0}}),
            dict(self.valid(), policy={"budget": {"max_turns": 10}}),
            dict(self.valid(), contract={"checks": []}),
            dict(self.valid(), contract={"tests": [["true"]]}),
            dict(self.valid(), contract={"checks": [{"id": "c"}]}),
            dict(self.valid(), contract={"checks": [{"id": "c", "argv": []}]}),
            dict(self.valid(), contract={"checks": [{"id": "c", "argv": ["true"],
                                                     "timeout_seconds": 0}]}),
            dict(self.valid(), contract={"checks": [{"id": "c", "argv": ["a"]},
                                                    {"id": "c", "argv": ["b"]}]}),
            {k: v for k, v in self.valid().items() if k != "task"},
            {k: v for k, v in self.valid().items() if k != "contract"},
        ]
        for config in bad:
            with self.assertRaises(InvalidSnapshot, msg=str(config)[:80]):
                agent_config(config)
        preserved = agent_config(dict(
            self.valid(), contract={"checks": [{"id": "c", "argv": ["make", "test"],
                                                "timeout_seconds": 30}]}))
        self.assertEqual(preserved["contract"]["checks"][0]["id"], "c")


class AgentRunTests(ProviderTestCase):
    def setUp(self):
        super().setUp()
        self.runtime = Runtime(self.root / "state")

    def submit(self, key="submit-1", workspace=None, **overrides):
        config = agent_request(self.openai_key, **overrides)
        receipt = self.runtime.store.submit(
            config, idempotency_key=key, workspace_request=workspace)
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
        for kwargs in ({"required_limits": {"memory_bytes": 1024}},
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

    def test_adopted_guidance_commits_as_user_instruction(self):
        text = "keep diffs small\n"
        task_id = self.submit(guidance=[{
            "path": "AGENTS.md", "resolved": "/project/AGENTS.md",
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
            "bytes": len(text.encode()), "adopted_by": "tester",
            "adopted_at": "2026-05-01T00:00:00Z", "scope": "project",
            "text": text}])
        self.serve(TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        session = self.session(task_id)
        messages = session["conversation"]["messages"]
        # task request, then the adopted guidance, then the model turn —
        # guidance enters as user-priority input, never protected authority.
        self.assertEqual([m["trust"] for m in messages],
                         ["user_instruction"] * 2 + ["model_output"])
        guidance = messages[1]
        self.assertEqual(guidance["role"], "user")
        self.assertEqual(guidance["source_ref"]["id"], "resource-guidance-1")
        content = self.runtime.store.database.get_artifact(
            session["session_id"], guidance["content_ref"]).decode()
        self.assertIn("Adopted project guidance — AGENTS.md", content)
        self.assertTrue(content.endswith(text))
        # The full adoption record rides as a named artifact.
        index = {a["id"]: a for a in
                 self.runtime.store.database.artifact_index(session["session_id"])}
        provenance = json.loads(self.runtime.store.database.get_artifact(
            session["session_id"], index["artifact-guidance-1"]))
        self.assertEqual(provenance["sha256"],
                         hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual(provenance["adopted_by"], "tester")
        self.assertNotIn("text", provenance)

    def test_selected_files_commit_as_untrusted_source(self):
        body = "x = 1\n"
        task_id = self.submit(
            guidance=[{"path": "AGENTS.md", "resolved": "/p/AGENTS.md",
                       "sha256": "b" * 64, "bytes": 5, "adopted_by": "u",
                       "adopted_at": "2026-05-01T00:00:00Z",
                       "scope": "project", "text": "notes"}],
            context=[{"path": "src/m.py", "resolved": "/p/src/m.py",
                      "sha256": hashlib.sha256(body.encode()).hexdigest(),
                      "bytes": len(body.encode()), "text": body}])
        self.serve(TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        session = self.session(task_id)
        messages = session["conversation"]["messages"]
        self.assertEqual([m["trust"] for m in messages],
                         ["user_instruction", "user_instruction",
                          "untrusted_source", "model_output"])
        selected = messages[2]
        self.assertEqual((selected["role"], selected["source_ref"]["id"]),
                         ("user", "resource-context-1"))
        content = self.runtime.store.database.get_artifact(
            session["session_id"], selected["content_ref"]).decode()
        self.assertIn("Selected file — src/m.py", content)
        self.assertTrue(content.endswith(body))
        index = {a["id"]: a for a in
                 self.runtime.store.database.artifact_index(session["session_id"])}
        provenance = json.loads(self.runtime.store.database.get_artifact(
            session["session_id"], index["artifact-context-1"]))
        self.assertEqual(provenance["sha256"],
                         hashlib.sha256(body.encode()).hexdigest())

    def test_guidance_records_validate(self):
        valid = {"path": "AGENTS.md", "resolved": "/p/AGENTS.md",
                 "sha256": "a" * 64, "bytes": 5, "adopted_by": "u",
                 "adopted_at": "2026-05-01T00:00:00Z", "scope": "project",
                 "text": "notes"}
        base = agent_request(self.openai_key, guidance=[valid])
        preserved = agent_config(dict(base))
        self.assertEqual(preserved["guidance"], [valid])
        for bad in (dict(valid, sha256="deadbeef"), dict(valid, scope="system"),
                    dict(valid, text=123), {"path": "AGENTS.md"}):
            with self.assertRaises(InvalidSnapshot, msg=str(bad)[:50]):
                agent_config(dict(base, guidance=[bad]))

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

    def approval_config(self):
        return {"tools": [READ_TOOL],
                "policy": {"read_root": str(self.root),
                           "requires_approval": ["read_file"]}}

    def claim_run(self, task_id, **kwargs):
        record = self.runtime.store.claim(task_id, "owner-test", os.getpid())
        self.assertIsNotNone(record)
        return run_agent(self.runtime, record, "owner-test",
                         record["owner_generation"], lambda: False,
                         base_url=self.base, credential_root=self.root, **kwargs)

    def test_approval_wait_times_out_honestly(self):
        task_id = self.submit(**self.approval_config())
        self.serve(READ_TURN)
        self.claim_run(task_id, approval_wait=0.2, approval_poll=0.05)
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["run_state"], snapshot["reason_code"]),
                         ("finished", "awaiting_approval"))
        session = self.session(task_id)
        operation, = session["metadata"]["operations"]
        self.assertEqual(operation["state"], "awaiting_approval")
        self.assertEqual(operation["approval_ref"], "approval-" + operation["operation_id"])
        self.assertEqual(session["metadata"]["approval_refs"],
                         [{"id": operation["approval_ref"], "version": 1}])

    def test_swap_request_consumed_at_a_turn_boundary(self):
        task_id = self.submit(**self.approval_config())
        self.serve(READ_TURN)
        self.claim_run(task_id, approval_wait=0.2, approval_poll=0.05)
        self.assertEqual(self.runtime.store.get(task_id)["reason_code"],
                         "awaiting_approval")
        receipt = self.runtime.store.swap_model(
            task_id, "claude-haiku-5-5", credential=self.anthropic_key,
            idempotency_key="swap-1")
        self.assertEqual(self.runtime.store.swap_model(
            task_id, "claude-haiku-5-5", credential=self.anthropic_key,
            idempotency_key="swap-1"), receipt)  # identical replay
        pending = self.runtime.store.pending_swap(task_id)
        self.assertEqual(pending["to_profile"], "claude-haiku-5-5")
        with self.assertRaises(Conflict):  # one request holds the slot
            self.runtime.store.swap_model(task_id, "gpt-6.1-sol",
                                          idempotency_key="swap-2")
        self.runtime.store.resume(task_id, idempotency_key="resume-1")
        # The coordinator's counting call goes to the target's endpoint.
        self.route("/v1/messages/count_tokens", 200, b'{"input_tokens": 9}')
        self.claim_run(task_id, approval_wait=0.2, approval_poll=0.05)
        session = self.session(task_id)
        self.assertEqual(session["model_epoch"], 1)
        self.assertEqual(session["metadata"]["model_profile_ref"]["id"],
                         "claude-haiku-5-5")
        swap = session["metadata"]["swap"]
        self.assertEqual((swap["status"], swap["swap_id"]),
                         ("completed", pending["id"]))
        self.assertIsNone(self.runtime.store.pending_swap(task_id))
        events = self.runtime.store.events_after(
            task_id, {"stream": "task_control", "task_id": task_id, "sequence": 0})
        settled, = [e for e in events["events"]
                    if e["type"] == "model.swap.settled"]
        self.assertEqual(settled["payload"]["swap"]["of"], pending["id"])
        self.assertEqual(settled["payload"]["swap"]["status"], "completed")

    def test_blocked_swap_resolves_and_the_run_continues(self):
        (self.root / "notes.txt").write_text("approved content")
        task_id = self.submit(**self.approval_config())
        self.serve(READ_TURN)
        self.claim_run(task_id, approval_wait=0.2, approval_poll=0.05)
        self.assertEqual(self.runtime.store.get(task_id)["reason_code"],
                         "awaiting_approval")
        self.runtime.store.swap_model(task_id, "claude-haiku-5-5",
                                      credential=self.anthropic_key,
                                      idempotency_key="swap-blocked")
        self.runtime.store.resume(task_id, idempotency_key="resume-1")
        # The target's counting endpoint reports the request unadmittable;
        # the coordinator settles blocked and the boundary resolve releases
        # the fence — the source binding never moved.
        self.route("/v1/messages/count_tokens", 200,
                   b'{"input_tokens": 999999999}')
        self.claim_run(task_id, approval_wait=0.2, approval_poll=0.05)
        session = self.session(task_id)
        self.assertIsNone(session["metadata"]["swap"])
        self.assertEqual(session["model_epoch"], 0)
        self.assertEqual(self.runtime.store.get(task_id)["reason_code"],
                         "awaiting_approval")
        events = self.runtime.store.events_after(
            task_id, {"stream": "task_control", "task_id": task_id,
                      "sequence": 0})
        settled, = [e for e in events["events"]
                    if e["type"] == "model.swap.settled"]
        self.assertEqual(settled["payload"]["swap"]["status"], "blocked")
        resolved, = [e for e in events["events"]
                     if e["type"] == "model.swap.resolved"]
        self.assertEqual((resolved["payload"]["swap"]["from_status"],
                          resolved["payload"]["swap"]["action"]),
                         ("blocked", "released"))
        # And the session really does continue on the source profile.
        self.runtime.store.decide_approval(
            task_id, None, "granted", idempotency_key="grant-1")
        self.runtime.store.resume(task_id, idempotency_key="resume-2")
        self.serve(TEXT_TURN)
        self.claim_run(task_id, approval_wait=0.2, approval_poll=0.05)
        self.assertEqual(self.runtime.store.get(task_id)["reason_code"],
                         "inference_completed")

    def test_swap_request_validates_the_callers_view(self):
        task_id = self.submit(**self.approval_config())
        self.serve(READ_TURN)
        self.claim_run(task_id, approval_wait=0.2, approval_poll=0.05)
        session = self.session(task_id)
        self.assertEqual(session["model_epoch"], 0)
        with self.assertRaises(Conflict):  # a stale epoch guard
            self.runtime.store.swap_model(task_id, "claude-haiku-5-5",
                                          expected_epoch=7,
                                          idempotency_key="sw-stale")
        with self.assertRaises(Conflict):  # the profile already bound
            self.runtime.store.swap_model(task_id, "gpt-6.1-sol",
                                          idempotency_key="sw-same")
        receipt = self.runtime.store.swap_model(
            task_id, "claude-haiku-5-5", expected_epoch=0,
            idempotency_key="sw-ok")
        self.assertIsNotNone(receipt)

    def test_granted_approval_dispatches_and_completes(self):
        (self.root / "notes.txt").write_text("approved content")
        task_id = self.submit(**self.approval_config())
        self.serve_turns(read_turn("notes.txt"), TEXT_TURN)
        record = self.runtime.store.claim(task_id, "owner-test", os.getpid())
        thread = threading.Thread(target=lambda: (
            time.sleep(0.3),
            self.runtime.store.decide_approval(
                task_id, None, "granted", idempotency_key="grant-1")), daemon=True)
        thread.start()
        run_agent(self.runtime, record, "owner-test", record["owner_generation"],
                  lambda: False, base_url=self.base, credential_root=self.root,
                  approval_wait=5, approval_poll=0.05)
        thread.join()
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["run_state"], snapshot["reason_code"]),
                         ("finished", "inference_completed"))
        operation, = self.session(task_id)["metadata"]["operations"]
        self.assertEqual(operation["state"], "succeeded")
        result = json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], operation["result_ref"]))
        self.assertEqual(result["blocks"][0]["text"], "approved content")
        decisions = self.runtime.store.approval_decisions(task_id)
        self.assertEqual(decisions[operation["approval_ref"]]["decision"], "granted")

    def test_denied_approval_returns_as_observation(self):
        task_id = self.submit(**self.approval_config())
        self.serve_turns(read_turn("notes.txt"), TEXT_TURN)
        record = self.runtime.store.claim(task_id, "owner-test", os.getpid())
        thread = threading.Thread(target=lambda: (
            time.sleep(0.3),
            self.runtime.store.decide_approval(
                task_id, None, "denied", reason="not today",
                idempotency_key="deny-1")), daemon=True)
        thread.start()
        run_agent(self.runtime, record, "owner-test", record["owner_generation"],
                  lambda: False, base_url=self.base, credential_root=self.root,
                  approval_wait=5, approval_poll=0.05)
        thread.join()
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["run_state"], snapshot["reason_code"]),
                         ("finished", "inference_completed"))
        session = self.session(task_id)
        operation, = session["metadata"]["operations"]
        self.assertEqual(operation["state"], "failed")
        result = json.loads(self.runtime.store.database.get_artifact(
            session["session_id"], operation["result_ref"]))
        self.assertEqual(result["outcome"], "denied")
        self.assertIn("not today", result["blocks"][-1]["text"])
        # The denial is a normal observation the next request carries.
        self.assertEqual(len(session["metadata"]["invocation_refs"]), 2)

    def test_token_budget_stops_new_billed_calls(self):
        # 42 counted tokens/turn (the stub reports no usage): the cap of
        # 100 admits three turns and stops before the fourth.
        (self.root / "notes.txt").write_text("content")
        task_id = self.submit(key="submit-tokens", tools=[READ_TOOL],
                              policy={"read_root": str(self.root),
                                      "budget": {"max_tokens": 100}})
        self.serve_turns(read_turn("notes.txt"), read_turn("notes.txt"))
        record = self.runtime.store.claim(task_id, "owner-test", os.getpid())
        run_agent(self.runtime, record, "owner-test", record["owner_generation"],
                  lambda: False, base_url=self.base, credential_root=self.root,
                  approval_wait=0.1, approval_poll=0.05)
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["run_state"], snapshot["reason_code"]),
                         ("finished", "token_limit"))
        self.assertEqual(
            len(self.session(task_id)["metadata"]["invocation_refs"]), 3)

    def test_time_budget_bounds_the_approval_wait(self):
        config = self.approval_config()
        config["policy"]["budget"] = {"max_seconds": 1}
        task_id = self.submit(**config)
        self.serve(READ_TURN)
        started = time.monotonic()
        self.claim_run(task_id, approval_wait=30, approval_poll=0.05)
        self.assertLess(time.monotonic() - started, 20)
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["run_state"], snapshot["reason_code"]),
                         ("finished", "time_limit"))

    def interrupted(self, task_id):
        """Simulate the crash path: an active run whose owner vanished."""
        with self.runtime.store.database._transaction(write=True) as db:
            db.execute("UPDATE runtime_tasks SET state = 'running' "
                       "WHERE task_id = ?", (task_id,))
        self.runtime.store.interrupt(task_id)
        self.assertEqual(self.runtime.store.get(task_id)["run_state"],
                         "interrupted")

    def test_resume_interrupted_run_with_clean_operations(self):
        task_id = self.submit(**self.approval_config())
        self.serve(READ_TURN)
        self.claim_run(task_id, approval_wait=0.1, approval_poll=0.05)
        old_run_id = self.runtime.store.get(task_id)["run_id"]
        self.interrupted(task_id)
        receipt = self.runtime.store.resume(task_id, idempotency_key="r-int")
        self.assertEqual(receipt["snapshot"]["run_state"], "queued")
        self.assertNotEqual(receipt["snapshot"]["run_id"], old_run_id)

    def test_resume_refuses_a_mid_chain_operation(self):
        task_id = self.submit(**self.approval_config())
        self.serve(READ_TURN)
        self.claim_run(task_id, approval_wait=0.1, approval_poll=0.05)
        # Push the parked op one commit into its dispatch chain, as a
        # crash between authorize and dispatch would leave it.
        session = self.session(task_id)
        operation, = session["metadata"]["operations"]
        agent_gate._authorize(self.runtime.store.database, session, operation)
        self.interrupted(task_id)
        with self.assertRaises(Conflict):
            self.runtime.store.resume(task_id, idempotency_key="r-mid")
        operation, = self.session(task_id)["metadata"]["operations"]
        self.assertEqual(operation["state"], "authorized")

    def test_cancel_lands_between_gate_commits(self):
        # The gate consults cancelled() between commits: marking the task
        # stopping at the third check (top-of-loop, then op 1, then op 2)
        # leaves the second proposal untouched.
        (self.root / "a.txt").write_text("a")
        (self.root / "b.txt").write_text("b")
        task_id = self.submit(key="submit-gate-cancel", tools=[READ_TOOL],
                              policy={"read_root": str(self.root)})
        self.serve(two_read_turn("a.txt", "b.txt"))
        record = self.runtime.store.claim(task_id, "owner-test", os.getpid())
        checks = [0]

        def stopping():
            checks[0] += 1
            if checks[0] == 3:
                self.runtime.store.cancel(task_id, idempotency_key="cancel-1")
            return False

        run_agent(self.runtime, record, "owner-test", record["owner_generation"],
                  stopping, base_url=self.base, credential_root=self.root,
                  approval_wait=0.1, approval_poll=0.05)
        self.assertEqual(self.runtime.store.get(task_id)["run_state"],
                         "cancelled")
        operations = self.session(task_id)["metadata"]["operations"]
        self.assertEqual([op["state"] for op in operations],
                         ["succeeded", "proposed"])

    def test_approval_expiry_denies_a_stale_grant(self):
        (self.root / "notes.txt").write_text("late content")
        config = self.approval_config()
        config["policy"]["approval_expiry_seconds"] = 60
        task_id = self.submit(**config)
        self.serve(read_turn("notes.txt"))
        self.claim_run(task_id, approval_wait=0.1, approval_poll=0.05)
        self.assertEqual(self.runtime.store.get(task_id)["reason_code"],
                         "awaiting_approval")
        self.runtime.store.decide_approval(task_id, None, "granted",
                                           idempotency_key="late-1")
        session = self.session(task_id)
        future = datetime.now(timezone.utc) + timedelta(seconds=120)
        gated = agent_gate.gate_and_dispatch(
            self.runtime.store.database, session["session_id"],
            run_id=self.runtime.store.get(task_id)["run_id"],
            decisions=self.runtime.store.approval_decisions(task_id),
            now=future)
        self.assertIsNone(gated["stopped"])
        operation, = self.session(task_id)["metadata"]["operations"]
        self.assertEqual(operation["state"], "failed")
        result = json.loads(self.runtime.store.database.get_artifact(
            session["session_id"], operation["result_ref"]))
        self.assertEqual(result["outcome"], "denied")
        self.assertIn("expired", result["blocks"][-1]["text"])

    def test_approval_decision_binds_identity_and_digest(self):
        task_id = self.submit(**self.approval_config())
        self.serve(READ_TURN)
        self.claim_run(task_id, approval_wait=0.1, approval_poll=0.05)
        session = self.session(task_id)
        operation, = session["metadata"]["operations"]
        self.runtime.store.decide_approval(task_id, None, "denied",
                                           reason="evidence",
                                           idempotency_key="evidence-1")
        events = self.runtime.store.events_after(
            task_id, {"stream": "task_control", "task_id": task_id, "sequence": 0})
        decision, = [e for e in events["events"]
                     if e["type"] == "approval.decision"]
        approval = decision["payload"]["approval"]
        self.assertEqual(approval["operation_id"], operation["operation_id"])
        self.assertTrue(approval["decided_by"])  # the local deciding user
        digest = hashlib.sha256(self.runtime.store.database.get_artifact(
            session["session_id"], operation["arguments_ref"])).hexdigest()
        self.assertEqual(approval["arguments_sha256"], digest)
        self.assertEqual(approval["policy_ref"],
                         session["metadata"]["policy_ref"])

    def test_approval_decisions_are_validated_and_single_shot(self):
        task_id = self.submit(**self.approval_config())
        self.serve(READ_TURN)
        self.claim_run(task_id, approval_wait=0.2, approval_poll=0.05)
        self.assertEqual(self.runtime.store.get(task_id)["reason_code"],
                         "awaiting_approval")
        session = self.session(task_id)
        approval_id = session["metadata"]["operations"][0]["approval_ref"]
        with self.assertRaises(NotFound):
            self.runtime.store.decide_approval(task_id, "approval-missing", "granted",
                                               idempotency_key="bad-1")
        receipt = self.runtime.store.decide_approval(
            task_id, approval_id, "denied", reason="no", idempotency_key="d-1")
        self.assertEqual(receipt["snapshot"]["task_id"], task_id)
        again = self.runtime.store.decide_approval(
            task_id, approval_id, "denied", reason="no", idempotency_key="d-1")
        self.assertEqual(again, receipt)  # identical replay
        for decision, key in (("granted", "d-2"), ("denied", "d-3")):
            with self.assertRaises(Conflict, msg=decision):
                self.runtime.store.decide_approval(
                    task_id, approval_id, decision, idempotency_key=key)
        # Events carry the recorded decision evidence.
        events = self.runtime.store.events_after(
            task_id, {"stream": "task_control", "task_id": task_id, "sequence": 0})
        decision_events = [e for e in events["events"] if e["type"] == "approval.decision"]
        self.assertEqual(len(decision_events), 1)
        self.assertEqual(decision_events[0]["payload"]["approval"]["decision"], "denied")

    def test_approval_decision_needs_a_pending_approval(self):
        task_id = self.submit()  # no tools, nothing pending
        self.serve(TEXT_TURN)
        self.claim_run(task_id)
        for approval_id in (None, "approval-anything"):
            with self.assertRaises(NotFound, msg=str(approval_id)):
                self.runtime.store.decide_approval(
                    task_id, approval_id, "granted", idempotency_key="none-1")
        counter = self.runtime.store.submit(
            {"fixture": "counter", "steps": 1, "interval_ms": 1,
             "output_limit": 1024}, idempotency_key="counter-1")
        with self.assertRaises(Conflict):
            self.runtime.store.decide_approval(
                counter["snapshot"]["task_id"], None, "granted",
                idempotency_key="none-2")

    def test_cli_approve_and_deny_record_decisions(self):
        task_id = self.submit(**self.approval_config())
        self.serve(READ_TURN)
        self.claim_run(task_id, approval_wait=0.2, approval_poll=0.05)
        code, response = invoke(
            ["--state-dir", str(self.runtime.directory), "approve", task_id,
             "--idempotency-key", "cli-approve-1"])
        self.assertEqual(code, 0)
        valid_cli(response)
        decisions = self.runtime.store.approval_decisions(task_id)
        self.assertEqual(len(decisions), 1)
        self.assertEqual(list(decisions.values())[0]["decision"], "granted")
        task_two = self.submit("submit-2", **self.approval_config())
        self.serve(READ_TURN)
        self.claim_run(task_two, approval_wait=0.2, approval_poll=0.05)
        code, response = invoke(
            ["--state-dir", str(self.runtime.directory), "deny", task_two,
             "--reason", "not allowed", "--idempotency-key", "cli-deny-1"])
        self.assertEqual(code, 0)
        valid_cli(response)
        decisions = self.runtime.store.approval_decisions(task_two)
        recorded = list(decisions.values())[0]
        self.assertEqual({k: recorded[k] for k in ("decision", "reason")},
                         {"decision": "denied", "reason": "not allowed"})
        self.assertTrue(recorded["decided_at"].endswith("Z"))
        code, response = invoke(
            ["--state-dir", str(self.runtime.directory), "approve", task_two,
             "--idempotency-key", "cli-approve-2"])
        self.assertEqual(code, 11)  # already decided

    def test_cli_swap_model_records_the_request(self):
        task_id = self.submit(**self.approval_config())
        self.serve(READ_TURN)
        self.claim_run(task_id, approval_wait=0.2, approval_poll=0.05)
        code, response = invoke(
            ["--state-dir", str(self.runtime.directory), "swap-model", task_id,
             "--to", "claude-haiku-5-5", "--credential", self.anthropic_key,
             "--expect-epoch", "0", "--idempotency-key", "cli-swap-1"])
        self.assertEqual(code, 0)
        valid_cli(response)
        pending = self.runtime.store.pending_swap(task_id)
        self.assertEqual((pending["to_profile"], pending["credential"],
                          pending["expected_epoch"]),
                         ("claude-haiku-5-5", self.anthropic_key, 0))
        code, response = invoke(
            ["--state-dir", str(self.runtime.directory), "swap-model", task_id,
             "--to", "claude-haiku-5-5", "--expect-epoch", "9",
             "--idempotency-key", "cli-swap-2"])
        self.assertEqual(code, 11)  # a pending request plus a stale epoch

    def test_revoked_grant_is_denied_at_the_gate(self):
        from harness_runtime import agent_gate
        task_id = self.submit(**self.approval_config())
        self.serve(READ_TURN)
        self.claim_run(task_id, approval_wait=0.2, approval_poll=0.05)
        self.assertEqual(self.runtime.store.get(task_id)["reason_code"],
                         "awaiting_approval")
        session = self.session(task_id)
        approval_id = session["metadata"]["operations"][0]["approval_ref"]
        self.runtime.store.decide_approval(task_id, approval_id, "granted",
                                         idempotency_key="g-1")
        self.runtime.store.decide_approval(task_id, approval_id, "revoked",
                                           reason="changed my mind", idempotency_key="r-1")
        gated = agent_gate.gate_and_dispatch(
            self.runtime.store.database, session["session_id"],
            run_id=self.runtime.store.get(task_id)["run_id"],
            decisions=lambda: self.runtime.store.approval_decisions(task_id))
        self.assertEqual(gated["pending_approval"], [])
        operation, = self.session(task_id)["metadata"]["operations"]
        self.assertEqual(operation["state"], "failed")
        result = json.loads(self.runtime.store.database.get_artifact(
            session["session_id"], operation["result_ref"]))
        self.assertEqual(result["outcome"], "denied")
        self.assertIn("revoked", result["blocks"][-1]["text"])
        # Decided approvals stay decided: no third event, no re-grant.
        for decision in ("granted", "denied", "revoked"):
            with self.assertRaises(Conflict, msg=decision):
                self.runtime.store.decide_approval(
                    task_id, approval_id, decision, idempotency_key="x-" + decision)

    def test_consumed_grants_cannot_be_revoked(self):
        (self.root / "notes.txt").write_text("approved content")
        task_id = self.submit(**self.approval_config())
        self.serve_turns(read_turn("notes.txt"), TEXT_TURN)
        record = self.runtime.store.claim(task_id, "owner-test", os.getpid())
        thread = threading.Thread(target=lambda: (
            time.sleep(0.3),
            self.runtime.store.decide_approval(
                task_id, None, "granted", idempotency_key="g-2")), daemon=True)
        thread.start()
        run_agent(self.runtime, record, "owner-test", record["owner_generation"],
                  lambda: False, base_url=self.base, credential_root=self.root,
                  approval_wait=5, approval_poll=0.05)
        thread.join()
        self.assertEqual(self.runtime.store.get(task_id)["reason_code"],
                         "inference_completed")
        approval_id = self.session(task_id)["metadata"]["operations"][0]["approval_ref"]
        with self.assertRaises(Conflict):
            self.runtime.store.decide_approval(task_id, approval_id, "revoked",
                                               idempotency_key="r-2")
        with self.assertRaises(Conflict):  # nothing was ever granted here
            self.runtime.store.decide_approval(task_id, "approval-never", "revoked",
                                               idempotency_key="r-3")

    def test_resume_consumes_a_late_approval_decision(self):
        (self.root / "notes.txt").write_text("late grant content")
        task_id = self.submit(**self.approval_config())
        self.serve_turns(read_turn("notes.txt"), TEXT_TURN)
        self.claim_run(task_id, approval_wait=0.2, approval_poll=0.05)
        first = self.runtime.store.get(task_id)
        self.assertEqual(first["reason_code"], "awaiting_approval")
        session_id = first["session"]["session_id"]
        # The decision lands after the run already settled — durable evidence.
        self.runtime.store.decide_approval(task_id, None, "granted",
                                           idempotency_key="late-grant")
        receipt = self.runtime.store.resume(task_id, idempotency_key="resume-1")
        snapshot = receipt["snapshot"]
        self.assertEqual(snapshot["run_state"], "queued")
        self.assertNotEqual(snapshot["run_id"], first["run_id"])
        self.assertEqual(snapshot["session"]["session_id"], session_id)
        self.assertEqual(self.runtime.store.resume(task_id, idempotency_key="resume-1"),
                         receipt)  # identical replay
        self.claim_run(task_id, approval_wait=0.2, approval_poll=0.05)
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["run_state"], snapshot["reason_code"]),
                         ("finished", "inference_completed"))
        session = self.session(task_id)
        self.assertEqual(session["session_id"], session_id)
        self.assertEqual(session["run_id"], first["run_id"])  # immutable binding
        operation, = session["metadata"]["operations"]
        self.assertEqual(operation["state"], "succeeded")
        self.assertEqual(operation["dispatch_record_ref"],
                         "dispatch-" + snapshot["run_id"])  # second attempt's evidence
        result = json.loads(self.runtime.store.database.get_artifact(
            session_id, operation["result_ref"]))
        self.assertEqual(result["blocks"][0]["text"], "late grant content")
        events = self.runtime.store.events_after(
            task_id, {"stream": "task_control", "task_id": task_id, "sequence": 0})
        resume_event, = [e for e in events["events"] if e["type"] == "run.resume"]
        self.assertEqual(resume_event["payload"]["resume"],
                         {"from_run_id": first["run_id"], "to_run_id": snapshot["run_id"],
                          "from_reason": "awaiting_approval"})

    def test_resumed_run_waits_for_a_fresh_decision(self):
        (self.root / "notes.txt").write_text("decided on resume")
        task_id = self.submit(**self.approval_config())
        self.serve_turns(read_turn("notes.txt"), TEXT_TURN)
        self.claim_run(task_id, approval_wait=0.2, approval_poll=0.05)
        self.runtime.store.resume(task_id, idempotency_key="resume-2")
        record = self.runtime.store.claim(task_id, "owner-test", os.getpid())
        thread = threading.Thread(target=lambda: (
            time.sleep(0.3),
            self.runtime.store.decide_approval(
                task_id, None, "granted", idempotency_key="r-grant")), daemon=True)
        thread.start()
        run_agent(self.runtime, record, "owner-test", record["owner_generation"],
                  lambda: False, base_url=self.base, credential_root=self.root,
                  approval_wait=5, approval_poll=0.05)
        thread.join()
        self.assertEqual(self.runtime.store.get(task_id)["reason_code"],
                         "inference_completed")

    def test_resume_only_requeues_resumable_settlements(self):
        # A completed run has nothing to resume.
        task_id = self.submit()
        self.serve(TEXT_TURN)
        self.claim_run(task_id)
        with self.assertRaises(Conflict):
            self.runtime.store.resume(task_id, idempotency_key="done")
        # A queued or live run is not settled.
        live = self.submit(key="submit-live")
        with self.assertRaises(Conflict):
            self.runtime.store.resume(live, idempotency_key="live")
        # A non-agent task never has a resumable session.
        fixture = self.runtime.store.submit(
            {"fixture": "counter", "steps": 1, "interval_ms": 1,
             "output_limit": 1024}, idempotency_key="fix-1")
        with self.assertRaises(Conflict):
            self.runtime.store.resume(fixture["snapshot"]["task_id"],
                                      idempotency_key="fix")
        # Re-resuming a queued resume is refused — one attempt at a time.
        parked = self.submit(key="submit-parked", **self.approval_config())
        self.serve(READ_TURN)
        self.claim_run(parked, approval_wait=0.1, approval_poll=0.02)
        self.runtime.store.resume(parked, idempotency_key="p-1")
        with self.assertRaises(Conflict):
            self.runtime.store.resume(parked, idempotency_key="p-2")

    def test_pause_while_queued_parks_before_the_first_billed_call(self):
        task_id = self.submit()
        receipt = self.runtime.store.pause(task_id, idempotency_key="pause-1")
        self.assertEqual(receipt["snapshot"]["run_state"], "queued")
        self.serve(TEXT_TURN)
        self.claim_run(task_id)
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["run_state"], snapshot["reason_code"]),
                         ("finished", "paused"))
        # The boundary check precedes drive: no counting or billed call ran.
        self.assertEqual(StubProvider.calls, [])
        # A paused run resumes against its committed session.
        self.runtime.store.resume(task_id, idempotency_key="resume-1")
        self.claim_run(task_id)
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["run_state"], snapshot["reason_code"]),
                         ("finished", "inference_completed"))

    def test_pause_lands_between_turns_and_does_not_carry_to_a_resumed_attempt(self):
        (self.root / "notes.txt").write_text("boundary")
        task_id = self.submit(tools=[READ_TOOL],
                              policy={"read_root": str(self.root)})
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 42}')
        events = [read_turn("notes.txt"), read_turn("notes.txt")]
        fired = []

        def respond():
            if len(StubProvider.calls) >= 4 and not fired:
                fired.append(True)
                # Lands inside turn 2's billed call; consumption waits for
                # the boundary — the in-flight turn still commits.
                self.runtime.store.pause(task_id, idempotency_key="pause-mid")
            return (200, "text/event-stream",
                    sse(events.pop(0) if events else TEXT_TURN))
        StubProvider.routes["/v1/responses"] = respond
        self.claim_run(task_id)
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["run_state"], snapshot["reason_code"]),
                         ("finished", "paused"))
        self.assertTrue(fired)
        self.assertEqual(len(self.session(task_id)["metadata"]["operations"]), 2)
        # Resume starts a fresh attempt with no pending pause.
        self.assertFalse(self.runtime.store.pause_pending(
            task_id, self.runtime.store.get(task_id)["run_id"]))
        self.runtime.store.resume(task_id, idempotency_key="resume-1")
        self.claim_run(task_id)
        self.assertEqual(self.runtime.store.get(task_id)["reason_code"],
                         "inference_completed")

    def test_pause_refusals_and_idempotent_replay(self):
        task_id = self.submit()
        receipt = self.runtime.store.pause(task_id, idempotency_key="pause-1")
        self.assertEqual(self.runtime.store.pause(task_id, idempotency_key="pause-1"),
                         receipt)
        with self.assertRaises(NotFound):
            self.runtime.store.pause("task-missing", idempotency_key="pause-x")
        fixture = self.runtime.store.submit(
            {"fixture": "counter", "steps": 1, "interval_ms": 1,
             "output_limit": 1024}, idempotency_key="fix-1")
        with self.assertRaises(Conflict):
            self.runtime.store.pause(fixture["snapshot"]["task_id"],
                                     idempotency_key="pause-fixture")
        # A settled agent run refuses; a purged one too.
        self.serve(TEXT_TURN)
        done = self.submit(key="submit-done")
        self.claim_run(done)
        with self.assertRaises(Conflict):
            self.runtime.store.pause(done, idempotency_key="pause-done")
        self.runtime.store.purge(done, idempotency_key="purge-done")
        with self.assertRaises(Conflict):
            self.runtime.store.pause(done, idempotency_key="pause-purged")

    def test_cli_pause_receipt_and_confirmed_wait_exit(self):
        task_id = self.submit()
        code, response = invoke(
            ["--state-dir", str(self.runtime.directory), "pause", task_id,
             "--idempotency-key", "cli-pause-1"])
        self.assertEqual(code, 0)
        valid_cli(response)
        self.serve(TEXT_TURN)
        self.claim_run(task_id)
        self.assertEqual(self.runtime.store.get(task_id)["reason_code"], "paused")
        code, response = invoke(
            ["--state-dir", str(self.runtime.directory), "attach", task_id,
             "--wait-seconds", "1"])
        self.assertEqual(code, 6)
        valid_cli(response)

    def test_disk_budget_needs_a_writable_root(self):
        base = agent_request("cred-" + "0" * 8 + "-0000-0000-0000-000000000000")
        with self.assertRaises(InvalidSnapshot):
            agent_config(dict(base, policy={"budget": {"max_disk_bytes": 4096}}))
        with self.assertRaises(InvalidSnapshot):
            agent_config(dict(base, policy={"write_root": "/tmp",
                                            "budget": {"max_disk_bytes": 0}}))
        ok = agent_config(dict(base, policy={"write_root": "/tmp",
                                             "budget": {"max_disk_bytes": 4096}}))
        self.assertEqual(ok["policy"]["budget"]["max_disk_bytes"], 4096)
        # A bound workspace supplies the writable surface on its own.
        ok = agent_config(dict(base, policy={"budget": {"max_disk_bytes": 4096}}),
                          workspace=True)
        self.assertEqual(ok["policy"]["budget"]["max_disk_bytes"], 4096)

    def test_disk_budget_stops_mid_queue_when_usage_crosses(self):
        root = self.root / "write-root"
        root.mkdir()
        task_id = self.submit(tools=[WRITE_TOOL],
                              policy={"write_root": str(root),
                                      "budget": {"max_disk_bytes": 8192}})
        # First write lands (~9 KiB, over the cap); the check before the
        # second dispatch sees the breach and stops the run mid-queue.
        turn = read_turn("x")
        turn["response"]["output"] = [
            dict(turn["response"]["output"][0], call_id="call_w1",
                 name="write_file",
                 arguments=json.dumps({"path": "big.txt", "content": "x" * 9000})),
            dict(turn["response"]["output"][0], call_id="call_w2",
                 name="write_file",
                 arguments=json.dumps({"path": "small.txt", "content": "y"}))]
        self.serve_turns(turn)
        self.claim_run(task_id)
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["run_state"], snapshot["reason_code"]),
                         ("failed", "disk_limit_exceeded"))
        operations = self.session(task_id)["metadata"]["operations"]
        self.assertEqual(operations[0]["state"], "succeeded")
        self.assertEqual(operations[1]["state"], "proposed")  # never dispatched
        self.assertTrue((root / "big.txt").exists())
        self.assertFalse((root / "small.txt").exists())

    def test_disk_budget_settles_at_the_turn_boundary(self):
        root = self.root / "write-root"
        root.mkdir()
        (root / "already.bin").write_bytes(b"\0" * 100)
        task_id = self.submit(tools=[WRITE_TOOL],
                              policy={"write_root": str(root),
                                      "budget": {"max_disk_bytes": 1}})
        # No turns served: the breach is caught before the first billed call.
        self.claim_run(task_id)
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["run_state"], snapshot["reason_code"]),
                         ("failed", "disk_limit_exceeded"))
        session = self.session(task_id)
        self.assertEqual(len(session["metadata"]["invocation_refs"]), 0)

    def test_attach_display_filters_configured_secrets(self):
        secret = "sk-test-REDACTABLE9999999"
        turn = json.loads(json.dumps(TEXT_TURN))
        turn["response"]["output"][0]["content"][0]["text"] = (
            "key=" + secret)
        task_id = self.submit()
        self.serve(turn)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        with unittest.mock.patch.dict(
                os.environ, {"OPENAI_API_KEY": secret}), \
                unittest.mock.patch(
                "harness_runtime.credentials.config_directory",
                return_value=Path(self.root)):
            code, response = invoke(
                ["--state-dir", str(self.runtime.directory), "attach",
                 task_id, "--wait-seconds", "0"])
        self.assertEqual(code, 0)
        valid_cli(response)
        replay = response["result"]["replay"]
        shown = base64.b64decode(replay["output"]["data"])
        self.assertNotIn(secret.encode(), shown)
        self.assertIn(b"[redacted-secret]", shown)
        self.assertEqual(replay["output"]["redacted_secrets"], 1)
        # Raw retained bytes keep the evidence — only the display page
        # is filtered.
        raw = self.runtime.store.output_after(
            task_id, {"stream": "fixture_output", "task_id": task_id,
                      "offset": 0})
        self.assertIn(secret.encode(), base64.b64decode(raw["data"]))

    def test_attach_display_filters_secrets_inside_control_events(self):
        from harness_runtime import credentials
        from harness_runtime.verification import redact_replay
        secret = "sk-live-EVENTSECRET000001"
        credentials.add_key("openai", secret + "-k", store="file",
                            root=self.root)
        replay = {"control": {"events": [{
            "event_id": "e1", "task_id": "task-x", "sequence": 1,
            "type": "custom", "payload": {"note": "leaked " + secret + "-k"},
            "recorded_at": "2026-05-01T00:00:00Z"}],
            "cursor": {"stream": "task_control", "task_id": "task-x",
                       "sequence": 1}, "has_more": False},
            "output": {"encoding": "base64",
                       "data": base64.b64encode(b"plain").decode(),
                       "cursor": {"stream": "fixture_output",
                                  "task_id": "task-x", "offset": 5},
                       "has_more": False, "retained_bytes": 5,
                       "observed_bytes": 5, "truncated": False}}
        filtered = redact_replay(replay, credential_root=self.root)
        self.assertNotIn(secret, json.dumps(filtered))
        self.assertEqual(filtered["control"]["redacted_secrets"], 1)
        self.assertNotIn("redacted_secrets", filtered["output"])

    def test_operation_budget_denies_past_the_limit(self):
        (self.root / "notes.txt").write_text("small")
        task_id = self.submit(tools=[READ_TOOL], policy={
            "read_root": str(self.root),
            "budget": {"max_operations": 2}})
        self.serve_turns(read_turn("notes.txt"), read_turn("notes.txt"),
                         read_turn("notes.txt"), TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        self.assertEqual(self.runtime.store.get(task_id)["reason_code"],
                         "inference_completed")
        operations = self.session(task_id)["metadata"]["operations"]
        self.assertEqual([op["state"] for op in operations],
                         ["succeeded", "succeeded", "failed"])
        self.assertIsNone(operations[2]["dispatch_record_ref"])
        result = json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], operations[2]["result_ref"]))
        self.assertEqual(result["outcome"], "denied")
        self.assertIn("operation budget", result["blocks"][-1]["text"])

    def test_read_byte_budget_counts_consumed_bytes(self):
        (self.root / "a.txt").write_text("123456")
        (self.root / "b.txt").write_text("12345678")
        task_id = self.submit(tools=[READ_TOOL], policy={
            "read_root": str(self.root),
            "budget": {"max_read_bytes": 10}})
        self.serve_turns(read_turn("a.txt"), read_turn("b.txt"), TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        operations = self.session(task_id)["metadata"]["operations"]
        self.assertEqual([op["state"] for op in operations],
                         ["succeeded", "failed"])
        first = json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], operations[0]["result_ref"]))
        self.assertEqual(first["bytes"], 6)  # consumption is recorded per result
        second = json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], operations[1]["result_ref"]))
        self.assertEqual(second["outcome"], "denied")
        self.assertIn("read budget remainder", second["blocks"][-1]["text"])
        # The budget record is pinned where the gate can reload it.
        session = self.session(task_id)
        self.assertEqual(session["metadata"]["budget_ref"],
                         {"id": "resource-budget", "version": 1})
        resource = next(r for r in session["metadata"]["resources"]
                        if r["resource_id"] == "resource-budget")
        descriptor = json.loads(self.runtime.store.database.get_artifact(
            session["session_id"], resource["descriptor_ref"]))
        self.assertEqual(descriptor, {"max_read_bytes": 10})

    def test_granted_approval_still_faces_the_budget(self):
        (self.root / "big.txt").write_text("x" * 16)
        task_id = self.submit(tools=[READ_TOOL], policy={
            "read_root": str(self.root), "requires_approval": ["read_file"],
            "budget": {"max_read_bytes": 4}})
        self.serve_turns(read_turn("big.txt"), TEXT_TURN)
        self.claim_run(task_id, approval_wait=0.2, approval_poll=0.05)
        self.runtime.store.decide_approval(task_id, None, "granted",
                                           idempotency_key="bg-1")
        self.runtime.store.resume(task_id, idempotency_key="bg-r")
        self.claim_run(task_id, approval_wait=0.2, approval_poll=0.05)
        self.assertEqual(self.runtime.store.get(task_id)["reason_code"],
                         "inference_completed")
        operation, = self.session(task_id)["metadata"]["operations"]
        self.assertEqual(operation["state"], "failed")
        self.assertIsNone(operation["dispatch_record_ref"])
        result = json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], operation["result_ref"]))
        self.assertEqual(result["outcome"], "denied")
        self.assertIn("budget", result["blocks"][-1]["text"])

    def test_write_file_writes_and_reports_overwrites(self):
        task_id = self.submit(tools=[WRITE_TOOL],
                              policy={"write_root": str(self.root)})
        self.serve_turns(write_turn("out.txt", "first"),
                         write_turn("out.txt", "second"), TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        self.assertEqual(self.runtime.store.get(task_id)["reason_code"],
                         "inference_completed")
        self.assertEqual((self.root / "out.txt").read_text(), "second")
        operations = self.session(task_id)["metadata"]["operations"]
        self.assertEqual([op["state"] for op in operations],
                         ["succeeded", "succeeded"])
        results = [json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], op["result_ref"]))
            for op in operations]
        self.assertEqual([r["bytes"] for r in results], [5, 6])
        self.assertIn("wrote", results[0]["blocks"][0]["text"])
        self.assertIn("overwrote", results[1]["blocks"][0]["text"])

    def test_write_file_fail_closed_paths(self):
        target = self.root / "denied"
        for turn, expect in (
                (write_turn("../escape.txt", "x"), "outside"),
                (write_turn("missing-dir/f.txt", "x"), "parent directory"),
                (write_turn("big.txt", "x" * 70000), "write cap")):
            task_id = self.submit(key="w-" + expect,
                                  tools=[WRITE_TOOL],
                                  policy={"write_root": str(self.root)})
            self.serve_turns(turn, TEXT_TURN)
            supervise(self.runtime, task_id, base_url=self.base,
                      credential_root=self.root)
            operation, = self.session(task_id)["metadata"]["operations"]
            result = json.loads(self.runtime.store.database.get_artifact(
                self.session(task_id)["session_id"], operation["result_ref"]),
                )
            self.assertIn(expect, result["blocks"][-1]["text"], expect)
        self.assertFalse((self.root.parent / "escape.txt").exists())
        self.assertFalse(target.exists())
        # No write_root at all is a policy refusal.
        task_id = self.submit(key="w-noroot", tools=[WRITE_TOOL])
        self.serve_turns(write_turn("out.txt", "x"), TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        operation, = self.session(task_id)["metadata"]["operations"]
        result = json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], operation["result_ref"]))
        self.assertEqual(result["outcome"], "denied")
        self.assertIn("write_root", result["blocks"][-1]["text"])

    def test_write_byte_budget_denies_overflow(self):
        task_id = self.submit(tools=[WRITE_TOOL], policy={
            "write_root": str(self.root),
            "budget": {"max_write_bytes": 8}})
        self.serve_turns(write_turn("a.txt", "12345"),
                         write_turn("b.txt", "12345"), TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        operations = self.session(task_id)["metadata"]["operations"]
        self.assertEqual([op["state"] for op in operations],
                         ["succeeded", "failed"])
        result = json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], operations[1]["result_ref"]))
        self.assertEqual(result["outcome"], "denied")
        self.assertIn("write budget", result["blocks"][-1]["text"])
        self.assertFalse((self.root / "b.txt").exists())

    def test_edit_file_replaces_one_unique_span(self):
        (self.root / "notes.txt").write_text("alpha beta beta gamma")
        task_id = self.submit(tools=[EDIT_TOOL],
                              policy={"write_root": str(self.root)})
        self.serve_turns(edit_turn("notes.txt", "alpha beta", "delta"),
                         TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        self.assertEqual((self.root / "notes.txt").read_text(),
                         "delta beta gamma")
        operation, = self.session(task_id)["metadata"]["operations"]
        self.assertEqual(operation["state"], "succeeded")
        result = json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], operation["result_ref"]))
        self.assertIn("edited", result["blocks"][0]["text"])

    def test_edit_file_reports_missing_and_ambiguous_spans(self):
        (self.root / "notes.txt").write_text("same same")
        task_id = self.submit(key="e-ambiguous", tools=[EDIT_TOOL],
                              policy={"write_root": str(self.root)})
        self.serve_turns(edit_turn("notes.txt", "same", "x"), TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        operation, = self.session(task_id)["metadata"]["operations"]
        result = json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], operation["result_ref"]))
        self.assertEqual(operation["state"], "failed")
        self.assertIn("2 places", result["blocks"][-1]["text"])
        self.assertEqual((self.root / "notes.txt").read_text(), "same same")

        task_id = self.submit(key="e-missing", tools=[EDIT_TOOL],
                              policy={"write_root": str(self.root)})
        self.serve_turns(edit_turn("notes.txt", "absent", "x"), TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        operation, = self.session(task_id)["metadata"]["operations"]
        result = json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], operation["result_ref"]))
        self.assertEqual(operation["state"], "failed")
        self.assertIn("not found", result["blocks"][-1]["text"])

    def test_edit_file_fail_closed_paths(self):
        task_id = self.submit(key="e-escape", tools=[EDIT_TOOL],
                              policy={"write_root": str(self.root)})
        self.serve_turns(edit_turn("../escape.txt", "a", "b"), TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        operation, = self.session(task_id)["metadata"]["operations"]
        result = json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], operation["result_ref"]))
        self.assertEqual(result["outcome"], "denied")
        self.assertIn("outside", result["blocks"][-1]["text"])

        task_id = self.submit(key="e-noroot", tools=[EDIT_TOOL])
        self.serve_turns(edit_turn("out.txt", "a", "b"), TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        operation, = self.session(task_id)["metadata"]["operations"]
        result = json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], operation["result_ref"]))
        self.assertEqual(result["outcome"], "denied")
        self.assertIn("write_root", result["blocks"][-1]["text"])

    def test_list_files_lists_and_filters_sensitive_entries(self):
        (self.root / "src").mkdir()
        (self.root / "src" / "app.py").write_text("x")
        (self.root / ".env").write_text("SECRET=1")
        (self.root / "notes.txt").write_text("x")
        task_id = self.submit(tools=[LIST_TOOL],
                              policy={"read_root": str(self.root)})
        self.serve_turns(tool_turn("list_files", "call_l", path="."),
                         TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        operation, = self.session(task_id)["metadata"]["operations"]
        self.assertEqual(operation["state"], "succeeded")
        result = json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], operation["result_ref"]))
        text = result["blocks"][0]["text"]
        self.assertIn("src/", text)
        self.assertIn("src/app.py", text)
        self.assertIn("notes.txt", text)
        self.assertNotIn(".env", text)

    def repository(self, name="source"):
        from harness_runtime.git_workspace import Git, workspace_request
        repo = self.root / name
        repo.mkdir()
        git = Git()
        git.run(repo, "init", "-q")
        git.run(repo, "config", "user.name", "Fixture User")
        git.run(repo, "config", "user.email", "fixture@example.invalid")
        (repo / "notes.txt").write_text("alpha beta\n")
        git.run(repo, "add", "--all")
        git.run(repo, "-c", "commit.gpgSign=false", "commit", "-qm", "initial")
        return repo, workspace_request(str(repo))

    def test_workspace_binds_roots_to_the_prepared_checkout(self):
        repo, request = self.repository()
        task_id = self.submit(workspace=request,
                              tools=[LIST_TOOL, EDIT_TOOL], policy={})
        self.serve_turns(tool_turn("list_files", "call_l", path="."),
                         edit_turn("notes.txt", "alpha", "delta"), TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual(snapshot["reason_code"], "inference_completed")
        worktree = Path(snapshot["workspace"]["plan"]["path"])
        self.assertEqual((worktree / "notes.txt").read_text(),
                         "delta beta\n")
        policy = self.session(task_id)["metadata"]["policy_ref"]
        resource = next(r for r in self.session(task_id)["metadata"]["resources"]
                        if r["resource_id"] == policy["id"])
        pinned = json.loads(self.runtime.store.database.get_artifact(
            snapshot["session"]["session_id"], resource["descriptor_ref"]))
        self.assertEqual(pinned["read_root"], str(worktree))
        self.assertEqual(pinned["write_root"], str(worktree))
        # The source checkout is untouched; the edit lives in the worktree.
        self.assertEqual((repo / "notes.txt").read_text(), "alpha beta\n")

    def test_workspace_rejects_absolute_or_escaping_roots(self):
        repo, request = self.repository()
        for root in ("/etc", "../outside"):
            config = agent_request(self.openai_key,
                                   policy={"read_root": root})
            with self.assertRaises(InvalidSnapshot, msg=root):
                self.runtime.store.submit(config, idempotency_key="w-" + root,
                                          workspace_request=request)

    def test_list_files_fail_closed_paths(self):
        task_id = self.submit(key="l-escape", tools=[LIST_TOOL],
                              policy={"read_root": str(self.root)})
        self.serve_turns(tool_turn("list_files", "call_l", path=".."),
                         TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        operation, = self.session(task_id)["metadata"]["operations"]
        result = json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], operation["result_ref"]))
        self.assertEqual(result["outcome"], "denied")
        self.assertIn("outside", result["blocks"][-1]["text"])

    def test_sensitive_files_deny_inside_a_broad_root(self):
        for name in (".env", "id_rsa", "server.pem", "notes.txt"):
            (self.root / name).write_text("data")
        task_id = self.submit(key="submit-sensitive", tools=[READ_TOOL],
                              policy={"read_root": str(self.root)})
        self.serve_turns(read_turn(".env"), read_turn("id_rsa"),
                         read_turn("server.pem"), read_turn("notes.txt"),
                         TEXT_TURN)
        self.claim_run(task_id, approval_wait=0.1, approval_poll=0.05)
        session = self.session(task_id)
        operations = session["metadata"]["operations"]
        for index, operation in enumerate(operations):
            result = json.loads(self.runtime.store.database.get_artifact(
                session["session_id"], operation["result_ref"]))
            if index < 3:
                self.assertEqual(result["outcome"], "denied", index)
                self.assertIn("sensitive", result["blocks"][-1]["text"])
            else:
                self.assertEqual(result["blocks"][-1]["text"], "data")

    def test_write_to_sensitive_target_denies(self):
        task_id = self.submit(key="submit-sensitive-write",
                              tools=[WRITE_TOOL],
                              policy={"write_root": str(self.root)})
        self.serve_turns(write_turn(".env", "SECRET=x"), TEXT_TURN)
        self.claim_run(task_id, approval_wait=0.1, approval_poll=0.05)
        session = self.session(task_id)
        operation, = session["metadata"]["operations"]
        result = json.loads(self.runtime.store.database.get_artifact(
            session["session_id"], operation["result_ref"]))
        self.assertEqual(result["outcome"], "denied")
        self.assertFalse((self.root / ".env").exists())

    def command_config(self, commands, **extra):
        return {"tools": [COMMAND_TOOL],
                "policy": {"command_root": str(self.root),
                           "allowed_commands": commands,
                           "command_timeout_seconds": 10, **extra}}

    def test_run_command_executes_only_inside_the_sandbox(self):
        from harness_runtime import sandbox
        if not sandbox.capability()["available"]:
            self.skipTest("no sandbox backend on this host")
        task_id = self.submit(**self.command_config(
            [["/bin/echo"], ["/bin/sh", "-c"]], write_root=str(self.root)))
        self.serve_turns(
            command_turn("/bin/echo", "hello"),
            command_turn("/bin/sh", "-c", "echo made > made.txt"),
            command_turn("/bin/sh", "-c", "echo no > /escape-marker"),
            TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        operations = self.session(task_id)["metadata"]["operations"]
        self.assertEqual([op["state"] for op in operations],
                         ["succeeded", "succeeded", "failed"])
        results = [json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], op["result_ref"]))
            for op in operations]
        self.assertIn("exit 0\nhello", results[0]["blocks"][0]["text"])
        self.assertEqual((self.root / "made.txt").read_text().strip(), "made")
        self.assertIn("exit", results[2]["blocks"][0]["text"])
        self.assertFalse(Path("/escape-marker").exists())

    def test_run_command_denials_need_no_sandbox(self):
        # Outside the allowlist, missing allowlist, bad argv — all denials.
        cases = [
            ({"command_root": str(self.root), "allowed_commands": [["/bin/echo"]]},
             command_turn("/bin/rm", "x"), "outside"),
            ({"command_root": str(self.root), "allowed_commands": []},
             command_turn("/bin/echo", "x"), "allowed_commands"),
            ({"allowed_commands": [["/bin/echo"]]},
             command_turn("/bin/echo", "x"), "command_root"),
        ]
        for index, (policy, turn, expect) in enumerate(cases):
            task_id = self.submit(key="cmd-%d" % index,
                                  tools=[COMMAND_TOOL], policy=policy)
            self.serve_turns(turn, TEXT_TURN)
            supervise(self.runtime, task_id, base_url=self.base,
                      credential_root=self.root)
            operation, = self.session(task_id)["metadata"]["operations"]
            result = json.loads(self.runtime.store.database.get_artifact(
                self.session(task_id)["session_id"], operation["result_ref"]))
            self.assertEqual(result["outcome"], "denied", expect)
            self.assertIn(expect, result["blocks"][-1]["text"], expect)

    def test_process_tools_run_a_bounded_child_inside_the_sandbox(self):
        from harness_runtime import sandbox
        if not sandbox.capability()["available"]:
            self.skipTest("no sandbox backend on this host")
        process_tools = [
            {"name": "start_process", "description": "Start a process",
             "parameters": {"type": "object",
                            "properties": {"argv": {"type": "array"}},
                            "required": ["argv"]}},
            {"name": "poll_process", "description": "Read process output",
             "parameters": {"type": "object",
                            "properties": {"handle": {"type": "string"}},
                            "required": []}},
            {"name": "stop_process", "description": "Stop a process",
             "parameters": {"type": "object",
                            "properties": {"handle": {"type": "string"}},
                            "required": []}}]
        task_id = self.submit(
            tools=process_tools,
            policy={"command_root": str(self.root),
                    "allowed_commands": [["/bin/sh", "-c"]],
                    "command_timeout_seconds": 60})
        self.serve_turns(
            tool_turn("start_process", "call_s",
                      argv=["/bin/sh", "-c", "echo ready; sleep 30"]),
            tool_turn("poll_process", "call_p"),
            tool_turn("stop_process", "call_t"),
            TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        operations = self.session(task_id)["metadata"]["operations"]
        self.assertEqual([op["state"] for op in operations],
                         ["succeeded", "succeeded", "succeeded"])
        results = [json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], op["result_ref"]))
            for op in operations]
        started = results[0]["blocks"][0]["text"]
        self.assertIn("started proc-", started)
        self.assertIn("running (pid", results[1]["blocks"][0]["text"])
        self.assertIn("ready", results[1]["blocks"][0]["text"])
        self.assertIn("stopped proc-", results[2]["blocks"][0]["text"])
        self.assertIn("exit -", results[2]["blocks"][0]["text"])

    def test_write_process_feeds_a_childs_stdin(self):
        from harness_runtime import sandbox
        if not sandbox.capability()["available"]:
            self.skipTest("no sandbox backend on this host")
        tools = [
            {"name": "start_process", "description": "Start",
             "parameters": {"type": "object",
                            "properties": {"argv": {"type": "array"}},
                            "required": ["argv"]}},
            {"name": "write_process", "description": "Write input",
             "parameters": {"type": "object",
                            "properties": {"data": {"type": "string"},
                                           "eof": {"type": "boolean"}},
                            "required": ["data"]}},
            {"name": "poll_process", "description": "Poll",
             "parameters": {"type": "object", "properties": {},
                            "required": []}}]
        task_id = self.submit(
            tools=tools,
            policy={"command_root": str(self.root),
                    "allowed_commands": [["/bin/cat"]],
                    "command_timeout_seconds": 60})
        self.serve_turns(
            tool_turn("start_process", "call_s", argv=["/bin/cat"]),
            tool_turn("write_process", "call_w",
                      data="hello stdin\n", eof=True),
            tool_turn("poll_process", "call_p"),
            tool_turn("poll_process", "call_q"),
            TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        operations = self.session(task_id)["metadata"]["operations"]
        results = [json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], op["result_ref"]))
            for op in operations]
        self.assertIn("wrote 12 bytes; input closed",
                      results[1]["blocks"][0]["text"])
        polls = results[2]["blocks"][0]["text"] + \
            results[3]["blocks"][0]["text"]
        self.assertIn("hello stdin", polls)
        self.assertIn("exit 0", results[3]["blocks"][0]["text"])

    def test_start_process_with_pty_runs_interactive_input(self):
        from harness_runtime import sandbox
        if not sandbox.capability()["available"]:
            self.skipTest("no sandbox backend on this host")
        tools = [
            {"name": "start_process", "description": "Start",
             "parameters": {"type": "object",
                            "properties": {"argv": {"type": "array"},
                                           "pty": {"type": "boolean"}},
                            "required": ["argv"]}},
            {"name": "write_process", "description": "Write input",
             "parameters": {"type": "object",
                            "properties": {"data": {"type": "string"}},
                            "required": ["data"]}},
            {"name": "poll_process", "description": "Poll",
             "parameters": {"type": "object", "properties": {},
                            "required": []}},
            {"name": "stop_process", "description": "Stop",
             "parameters": {"type": "object", "properties": {},
                            "required": []}}]
        task_id = self.submit(
            tools=tools,
            policy={"command_root": str(self.root),
                    "allowed_commands": [["/bin/sh", "-c"]],
                    "command_timeout_seconds": 60})
        self.serve_turns(
            tool_turn("start_process", "call_s",
                      argv=["/bin/sh", "-c",
                            "test -t 0 && echo stdin-is-a-tty;"
                            "test -t 1 && echo stdout-is-a-tty;"
                            "read x; echo got:$x; sleep 30"],
                      pty=True),
            tool_turn("write_process", "call_w", data="via-pty\n"),
            tool_turn("write_process", "call_e", data="", eof=True),
            tool_turn("poll_process", "call_p"),
            tool_turn("stop_process", "call_t"),
            TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        operations = self.session(task_id)["metadata"]["operations"]
        results = [json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], op["result_ref"]))
            for op in operations]
        self.assertIn("pty", results[0]["blocks"][0]["text"])
        self.assertIn("wrote 8 bytes", results[1]["blocks"][0]["text"])
        self.assertIn("no half-close", results[2]["blocks"][-1]["text"])
        polled = (results[3]["blocks"][0]["text"]
                  + results[4]["blocks"][0]["text"])
        self.assertIn("stdin-is-a-tty", polled)
        self.assertIn("stdout-is-a-tty", polled)
        self.assertIn("got:via-pty", polled)
        self.assertIn("stopped proc-", results[4]["blocks"][0]["text"])

    def test_write_process_denials(self):
        from harness_runtime import sandbox
        if not sandbox.capability()["available"]:
            self.skipTest("no sandbox backend on this host")
        tools = [
            {"name": "start_process", "description": "Start",
             "parameters": {"type": "object",
                            "properties": {"argv": {"type": "array"}},
                            "required": ["argv"]}},
            {"name": "write_process", "description": "Write input",
             "parameters": {"type": "object",
                            "properties": {"data": {"type": "string"}},
                            "required": ["data"]}},
            {"name": "stop_process", "description": "Stop",
             "parameters": {"type": "object", "properties": {},
                            "required": []}},
            {"name": "poll_process", "description": "Poll",
             "parameters": {"type": "object", "properties": {},
                            "required": []}}]
        task_id = self.submit(
            tools=tools,
            policy={"command_root": str(self.root),
                    "allowed_commands": [["/bin/sh", "-c"]],
                    "command_timeout_seconds": 60})
        self.serve_turns(
            tool_turn("write_process", "call_w", data="x" * 5000),
            tool_turn("write_process", "call_n", data="hi\n"),
            tool_turn("start_process", "call_s",
                      argv=["/bin/sh", "-c", "sleep 60"]),
            tool_turn("stop_process", "call_t"),
            tool_turn("write_process", "call_d", data="late\n"),
            TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        operations = self.session(task_id)["metadata"]["operations"]
        results = [json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], op["result_ref"]))
            for op in operations]
        self.assertIn("4096 byte call cap",
                      results[0]["blocks"][-1]["text"])
        self.assertIn("no live processes",
                      results[1]["blocks"][-1]["text"])
        self.assertEqual(operations[4]["state"], "failed")
        self.assertIn("input is already closed",
                      results[4]["blocks"][-1]["text"])

    def test_poll_process_without_a_live_process_errors(self):
        poll = {"name": "poll_process", "description": "Poll",
                "parameters": {"type": "object", "properties": {},
                               "required": []}}
        task_id = self.submit(tools=[poll],
                              policy={"allowed_commands": [["/bin/echo"]],
                                      "command_root": str(self.root)})
        self.serve_turns(tool_turn("poll_process", "call_p"), TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        operation, = self.session(task_id)["metadata"]["operations"]
        result = json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], operation["result_ref"]))
        self.assertIn("no live processes",
                      result["blocks"][-1]["text"])

    def test_run_command_environment_and_timeout(self):
        from harness_runtime import sandbox
        if not sandbox.capability()["available"]:
            self.skipTest("no sandbox backend on this host")
        task_id = self.submit(**self.command_config(
            [["/usr/bin/env"], ["/bin/sleep"]], command_timeout_seconds=1))
        with unittest.mock.patch.dict(os.environ,
                                      {"OPENAI_API_KEY": "sk-test-secret"}):
            self.serve_turns(command_turn("/usr/bin/env"),
                             command_turn("/bin/sleep", "5"), TEXT_TURN)
            supervise(self.runtime, task_id, base_url=self.base,
                      credential_root=self.root)
        operations = self.session(task_id)["metadata"]["operations"]
        env_result = json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], operations[0]["result_ref"]))
        env_text = env_result["blocks"][0]["text"]
        self.assertNotIn("OPENAI_API_KEY", env_text)
        self.assertNotIn("PYTHONPATH", env_text)
        timeout_result = json.loads(self.runtime.store.database.get_artifact(
            self.session(task_id)["session_id"], operations[1]["result_ref"]))
        self.assertIn("timed out", timeout_result["blocks"][-1]["text"])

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

    def test_update_plan_stores_a_version_and_projects_it(self):
        steps = [{"content": "write the change", "status": "in_progress"},
                 {"content": "run the tests", "status": "pending"}]
        task_id = self.submit(tools=[{"name": "ls", "description": "list",
                                      "parameters": {"type": "object"}}])
        self.serve_turns(tool_turn("update_plan", "call_p", steps=steps),
                         TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        self.assertEqual(self.runtime.store.get(task_id)["run_state"], "finished")
        session = self.session(task_id)
        plan = session["metadata"]["plan"]
        self.assertEqual((plan["version"], plan["model_epoch"]), (1, 0))
        operation = next(op for op in session["metadata"]["operations"]
                         if op["tool_name"] == "update_plan")
        self.assertEqual(operation["state"], "succeeded")
        self.assertEqual(plan["operation_ref"]["id"], operation["operation_id"])
        stored = json.loads(self.runtime.store.database.get_artifact(
            session["session_id"], plan["current_ref"]))
        self.assertEqual(stored["steps"], steps)
        # The follow-up request carried the rendered plan, epoch-labeled.
        sent = [json.loads(call[3]) for call in StubProvider.calls
                if call[1] == "/v1/responses"]
        self.assertIn("write the change", sent[-1]["instructions"])
        self.assertIn("recorded under model epoch 0", sent[-1]["instructions"])

    def test_an_invalid_plan_fails_the_operation_without_a_record(self):
        task_id = self.submit(tools=[{"name": "ls", "description": "list",
                                      "parameters": {"type": "object"}}])
        self.serve_turns(
            tool_turn("update_plan", "call_p",
                      steps=[{"content": "x", "status": "bogus"}]),
            TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        self.assertEqual(self.runtime.store.get(task_id)["run_state"], "finished")
        session = self.session(task_id)
        self.assertIsNone(session["metadata"]["plan"])
        operation = next(op for op in session["metadata"]["operations"]
                         if op["tool_name"] == "update_plan")
        self.assertEqual(operation["state"], "failed")
        result = json.loads(self.runtime.store.database.get_artifact(
            session["session_id"], operation["result_ref"]))
        self.assertIn("rejected", result["blocks"][-1]["text"])

    # --- completion contract and verification (A4) --------------------------

    def contract(self, *checks):
        return {"checks": [dict(id="check-%d" % index, argv=list(argv), **extra)
                           for index, (argv, extra) in enumerate(checks)]}

    def workspace_run(self, checks, key="submit-verify", name="source",
                      content="delta beta\n"):
        from harness_runtime.verification import verify
        repo, request = self.repository(name)
        task_id = self.submit(key=key, workspace=request,
                              tools=[WRITE_TOOL], policy={},
                              contract=self.contract(*checks))
        self.serve_turns(write_turn("notes.txt", content), TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        self.assertEqual(self.runtime.store.get(task_id)["run_state"], "finished")
        return repo, task_id, verify

    def test_verify_passes_and_binds_evidence_to_the_candidate(self):
        repo, task_id, verify = self.workspace_run(
            [(["grep", "-q", "delta", "notes.txt"], {})])
        record = verify(self.runtime, task_id)
        self.assertEqual(record["verification_state"], "passed")
        self.assertRegex(record["tree"], r"^[0-9a-f]{40}$")
        self.assertNotEqual(record["tree"], "0" * 40)
        check, = record["checks"]
        self.assertEqual((check["outcome"], check["exit_code"]), ("passed", 0))
        self.assertEqual(check["argv"], ["grep", "-q", "delta", "notes.txt"])
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual(snapshot["verification_state"], "passed")
        self.assertEqual(snapshot["task_state"], "ready_for_review")
        self.assertEqual(snapshot["candidate"]["candidate_id"],
                         record["candidate_id"])
        events = self.runtime.store.events_after(
            task_id, {"stream": "task_control", "task_id": task_id,
                      "sequence": 0})
        settled, = [e for e in events["events"]
                    if e["type"] == "verification.settled"]
        self.assertEqual(settled["payload"]["candidate"]["state"], "passed")
        # A re-capture sees the same tree: the check ran on a copy.
        self.assertEqual(
            verify(self.runtime, task_id)["verification_state"], "passed")

    def test_verify_failed_check_fails_the_task(self):
        repo, task_id, verify = self.workspace_run(
            [(["/bin/sh", "-c", "test -f missing.txt"], {})])
        record = verify(self.runtime, task_id)
        self.assertEqual(record["verification_state"], "failed")
        check, = record["checks"]
        self.assertEqual((check["outcome"], check["exit_code"]), ("failed", 1))
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["task_state"], snapshot["verification_state"]),
                         ("failed", "failed"))

    def test_verify_check_errors_are_unresolved_not_failures(self):
        repo, task_id, verify = self.workspace_run(
            [(["./no-such-program"], {}),
             (["/bin/sh", "-c", "sleep 5"], {"timeout_seconds": 1})])
        record = verify(self.runtime, task_id)
        self.assertEqual(record["verification_state"], "unresolved")
        self.assertEqual([c["outcome"] for c in record["checks"]],
                         ["error", "error"])
        self.assertEqual([c["reason_code"] for c in record["checks"]],
                         ["process_launch_failed", "process_deadline_exceeded"])
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["task_state"], snapshot["verification_state"]),
                         ("needs_verification", "unresolved"))

    def test_check_writes_stay_inside_the_disposable_copy(self):
        repo, task_id, verify = self.workspace_run(
            [(["/bin/sh", "-c", "echo junk > .check-marker; "
               "grep -q delta notes.txt"], {})])
        record = verify(self.runtime, task_id)
        self.assertEqual(record["verification_state"], "passed")
        worktree = Path(self.runtime.store.get(task_id)["workspace"]["plan"]["path"])
        self.assertFalse((worktree / ".check-marker").exists())
        self.assertEqual(verify(self.runtime, task_id)["tree"], record["tree"])

    def test_verify_needs_a_contract_and_a_settled_workspace_run(self):
        from harness_runtime.verification import verify
        from harness_runtime.git_workspace import WorkspaceUnsupported
        repo, request = self.repository()
        task_id = self.submit(key="v-nocontract", workspace=request,
                              tools=[WRITE_TOOL], policy={})
        with self.assertRaises(Conflict):  # still queued, not settled
            verify(self.runtime, task_id)
        self.serve(TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        with self.assertRaises(InvalidSnapshot):  # Q1: no contract, no pass
            verify(self.runtime, task_id)
        # A contract on a workspace-less task is honest unsupported.
        task_id = self.submit(key="v-noworkspace",
                              contract=self.contract(
                                  (["/bin/sh", "-c", "true"], {})))
        self.serve(TEXT_TURN)
        supervise(self.runtime, task_id, base_url=self.base,
                  credential_root=self.root)
        with self.assertRaises(WorkspaceUnsupported):
            verify(self.runtime, task_id)

    def test_verification_commit_conflicts_on_a_moved_task(self):
        repo, task_id, verify = self.workspace_run(
            [(["/bin/sh", "-c", "true"], {})])
        record = verify(self.runtime, task_id)
        with self.assertRaises(Conflict):
            self.runtime.store.record_verification(
                task_id, dict(record, candidate_id="candidate-stale"),
                expected_version=1)

    def test_failed_checks_classify_against_the_base_revision(self):
        repo, task_id, verify = self.workspace_run(
            [(["grep", "-q", "alpha", "notes.txt"], {}),     # passes on base
             (["/bin/sh", "-c", "test -f missing.txt"], {}), # fails on both
             (["./no-such-program"], {})])                 # errors on both
        record = verify(self.runtime, task_id)
        self.assertEqual(record["verification_state"], "unresolved")
        outcomes = [(c["outcome"], c["baseline"]["state"],
                     c["classification"]) for c in record["checks"]]
        self.assertEqual(outcomes,
                         [("failed", "passed", "introduced"),
                          ("failed", "failed", "pre_existing"),
                          ("error", "error", "unknown")])
        # Classification is attribution, not forgiveness: the task still
        # fails verification and stays unaccepted.
        self.assertEqual(self.runtime.store.get(task_id)["task_state"],
                         "needs_verification")

    def test_all_passed_checks_skip_the_baseline_run(self):
        repo, task_id, verify = self.workspace_run(
            [(["grep", "-q", "delta", "notes.txt"], {})])
        check, = verify(self.runtime, task_id)["checks"]
        self.assertEqual((check["outcome"], check["baseline"]["state"],
                          check["classification"]),
                         ("passed", "not_run", None))

    def test_cli_verify_exit_codes(self):
        repo, task_id, verify = self.workspace_run(
            [(["/bin/sh", "-c", "true"], {})], key="submit-cli-verify")
        code, response = invoke(
            ["--state-dir", str(self.runtime.directory), "verify", task_id])
        self.assertEqual(code, 0)
        valid_cli(response)
        self.assertEqual(response["result"]["snapshot"]["verification_state"],
                         "passed")
        repo, task_id, verify = self.workspace_run(
            [(["/bin/sh", "-c", "false"], {})], key="submit-cli-verify-2",
            name="source-2")
        code, response = invoke(
            ["--state-dir", str(self.runtime.directory), "verify", task_id])
        self.assertEqual(code, 4)

    # --- acceptance decisions (A4) ------------------------------------------

    def accepted_run(self, key="submit-accept"):
        from harness_runtime.verification import accept, verify
        repo, task_id, _ = self.workspace_run(
            [(["grep", "-q", "delta", "notes.txt"], {})], key=key)
        candidate = verify(self.runtime, task_id)
        self.assertEqual(candidate["verification_state"], "passed")
        return repo, task_id, candidate, accept, verify

    def test_accept_binds_the_candidate_and_projects_completed(self):
        repo, task_id, candidate, accept, verify = self.accepted_run()
        decision = accept(self.runtime, task_id, candidate["candidate_id"])
        self.assertEqual((decision["state"], decision["candidate_id"],
                          decision["tree"]),
                         ("accepted", candidate["candidate_id"],
                          candidate["tree"]))
        self.assertIsNone(decision["invalidated_at"])
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["acceptance_state"], snapshot["task_state"]),
                         ("accepted", "completed"))
        self.assertEqual(snapshot["acceptance"]["decision_id"],
                         decision["decision_id"])
        events = self.runtime.store.events_after(
            task_id, {"stream": "task_control", "task_id": task_id,
                      "sequence": 0})
        decided, = [e for e in events["events"]
                    if e["type"] == "acceptance.decided"]
        self.assertEqual(decided["payload"]["acceptance"]["id"],
                         decision["decision_id"])

    def test_accept_is_idempotent_for_the_same_candidate(self):
        repo, task_id, candidate, accept, verify = self.accepted_run()
        first = accept(self.runtime, task_id, candidate["candidate_id"])
        second = accept(self.runtime, task_id, candidate["candidate_id"])
        self.assertEqual(first, second)
        events = self.runtime.store.events_after(
            task_id, {"stream": "task_control", "task_id": task_id,
                      "sequence": 0})
        self.assertEqual(len([e for e in events["events"]
                              if e["type"] == "acceptance.decided"]), 1)

    def test_accept_refuses_without_passing_evidence(self):
        from harness_runtime.verification import accept, verify
        repo, task_id, _ = self.workspace_run(
            [(["/bin/sh", "-c", "false"], {})])
        candidate = verify(self.runtime, task_id)
        self.assertEqual(candidate["verification_state"], "failed")
        with self.assertRaises(Conflict):
            accept(self.runtime, task_id, candidate["candidate_id"])
        with self.assertRaises(Conflict):  # a candidate id that never was
            accept(self.runtime, task_id, "candidate-" + "0" * 32)
        self.assertEqual(self.runtime.store.get(task_id)["acceptance_state"],
                         "unaccepted")

    def test_accept_conflicts_when_the_workspace_drifted(self):
        repo, task_id, candidate, accept, verify = self.accepted_run()
        worktree = Path(self.runtime.store.get(task_id)["workspace"]["plan"]["path"])
        (worktree / "notes.txt").write_text("changed during review\n")
        with self.assertRaises(Conflict):
            accept(self.runtime, task_id, candidate["candidate_id"])
        self.assertEqual(self.runtime.store.get(task_id)["acceptance_state"],
                         "unaccepted")

    def test_reverification_replaces_the_candidate_and_invalidates(self):
        repo, task_id, candidate, accept, verify = self.accepted_run()
        decision = accept(self.runtime, task_id, candidate["candidate_id"])
        newer = verify(self.runtime, task_id)  # same tree, new evidence
        self.assertNotEqual(newer["candidate_id"], candidate["candidate_id"])
        snapshot = self.runtime.store.get(task_id)
        self.assertEqual((snapshot["acceptance_state"], snapshot["task_state"]),
                         ("invalidated", "ready_for_review"))
        self.assertEqual(snapshot["acceptance"]["decision_id"],
                         decision["decision_id"])
        self.assertEqual(snapshot["acceptance"]["invalidation_reason"],
                         "candidate_replaced")
        self.assertIsNotNone(snapshot["acceptance"]["invalidated_at"])
        events = self.runtime.store.events_after(
            task_id, {"stream": "task_control", "task_id": task_id,
                      "sequence": 0})
        invalidated, = [e for e in events["events"]
                        if e["type"] == "acceptance.invalidated"]
        self.assertEqual(invalidated["payload"]["acceptance"]["reason"],
                         "candidate_replaced")
        # Eligibility returns only through a new acceptance on new evidence.
        reaccept = accept(self.runtime, task_id, newer["candidate_id"])
        self.assertEqual(reaccept["state"], "accepted")
        self.assertNotEqual(reaccept["decision_id"], decision["decision_id"])

    def test_cli_accept_records_the_decision(self):
        repo, task_id, candidate, accept, verify = self.accepted_run(
            key="submit-cli-accept")
        code, response = invoke(
            ["--state-dir", str(self.runtime.directory), "accept", task_id,
             "--candidate", candidate["candidate_id"]])
        self.assertEqual(code, 0)
        valid_cli(response)
        snapshot = response["result"]["snapshot"]
        self.assertEqual((snapshot["acceptance_state"], snapshot["task_state"]),
                         ("accepted", "completed"))
        self.assertEqual(response["result"]["acceptance"]["candidate_id"],
                         candidate["candidate_id"])
        code, response = invoke(
            ["--state-dir", str(self.runtime.directory), "accept", task_id,
             "--candidate", "candidate-" + "1" * 32])
        self.assertEqual(code, 11)
        valid_cli(response)

    # --- export (A4) ---------------------------------------------------------

    def test_export_writes_a_bound_redacted_bundle(self):
        from harness_runtime.verification import export
        repo, task_id, candidate, accept, verify = self.accepted_run(
            key="submit-export")
        accept(self.runtime, task_id, candidate["candidate_id"])
        out = self.root / "export-out"
        record = export(self.runtime, task_id, out, credential_root=self.root)
        result = json.loads((out / "result.json").read_text())
        manifest = json.loads((out / "manifest.json").read_text())
        patch = (out / "candidate.patch").read_bytes()
        self.assertIn(b"+delta beta", patch)
        self.assertEqual(result["candidate"]["candidate_id"],
                         candidate["candidate_id"])
        self.assertEqual(result["patch"]["state"], "proposed")
        self.assertEqual([f["path"] for f in result["changed_files"]],
                         ["notes.txt"])
        self.assertEqual(result["unresolved_issues"], [])
        self.assertEqual(result["acceptance"]["state"], "accepted")
        self.assertEqual(manifest["task_id"], task_id)
        self.assertEqual(len(manifest["entries"]), 2)
        self.assertTrue(manifest["artifact_refs"])
        self.assertEqual(record["export_id"], manifest["export_id"])
        events = self.runtime.store.events_after(
            task_id, {"stream": "task_control", "task_id": task_id,
                      "sequence": 0})
        written, = [e for e in events["events"]
                    if e["type"] == "export.written"]
        self.assertEqual(written["payload"]["export"]["id"],
                         record["export_id"])

    def test_export_filters_configured_secret_values(self):
        from harness_runtime import credentials
        from harness_runtime.verification import accept, export, verify
        secret = "sk-live-TESTSECRET98765432"
        credentials.add_key("openai", secret, store="file", root=self.root)
        repo, task_id, _ = self.workspace_run(
            [(["grep", "-q", "delta", "notes.txt"], {})],
            key="submit-export-secret",
            content="delta beta\nkey=" + secret + "\n")
        candidate = verify(self.runtime, task_id)
        accept(self.runtime, task_id, candidate["candidate_id"])
        out = self.root / "export-secret"
        record = export(self.runtime, task_id, out,
                        credential_root=self.root)
        patch = (out / "candidate.patch").read_bytes()
        self.assertNotIn(secret.encode(), patch)
        self.assertNotIn(base64.b64encode(secret.encode()), patch)
        self.assertIn(b"[redacted-secret]", patch)
        self.assertNotIn(secret.encode(),
                         (out / "result.json").read_bytes())
        self.assertGreaterEqual(
            record["redaction"]["filtered_occurrences"], 1)
        self.assertGreaterEqual(
            record["redaction"]["configured_values"], 1)

    def test_export_refuses_without_acceptance_or_on_dirty_destination(self):
        from harness_runtime.verification import export, verify
        repo, task_id, _ = self.workspace_run(
            [(["/bin/sh", "-c", "true"], {})], key="submit-export-refuse")
        verify(self.runtime, task_id)
        with self.assertRaises(Conflict):  # verified but never accepted
            export(self.runtime, task_id, self.root / "out",
                   credential_root=self.root)
        out = self.root / "not-empty"
        out.mkdir()
        (out / "existing.txt").write_text("keep me")
        with self.assertRaises(Conflict):
            export(self.runtime, task_id, out, credential_root=self.root)
        self.assertEqual((out / "existing.txt").read_text(), "keep me")

    def test_export_conflicts_when_the_workspace_drifted(self):
        from harness_runtime.verification import export
        repo, task_id, candidate, accept_fn, verify = self.accepted_run(
            key="submit-export-drift")
        accept_fn(self.runtime, task_id, candidate["candidate_id"])
        worktree = Path(
            self.runtime.store.get(task_id)["workspace"]["plan"]["path"])
        (worktree / "extra.txt").write_text("new after acceptance\n")
        with self.assertRaises(Conflict):
            export(self.runtime, task_id, self.root / "drifted",
                   credential_root=self.root)
        self.assertFalse((self.root / "drifted").exists())

    def test_cli_export_writes_the_bundle(self):
        repo, task_id, candidate, accept, verify = self.accepted_run(
            key="submit-cli-export")
        accept(self.runtime, task_id, candidate["candidate_id"])
        out = self.root / "cli-export"
        code, response = invoke(
            ["--state-dir", str(self.runtime.directory), "export", task_id,
             "--to", str(out)])
        self.assertEqual(code, 0)
        valid_cli(response)
        self.assertEqual(sorted(p.name for p in out.iterdir()),
                         ["candidate.patch", "manifest.json",
                          "result.json"])
        self.assertEqual(response["result"]["export"]["export_id"],
                         json.loads((out / "manifest.json").read_text())
                         ["export_id"])
        code, response = invoke(
            ["--state-dir", str(self.runtime.directory), "export", task_id,
             "--to", str(out)])
        self.assertEqual(code, 11)  # non-empty destination is protected
        valid_cli(response)


if __name__ == "__main__":
    unittest.main()
