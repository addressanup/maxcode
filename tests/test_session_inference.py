import copy
import json
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from harness_runtime import session_inference
from harness_runtime.providers import ProviderError
from harness_runtime.session_inference import create, drive, record_tool_result, step
from harness_state import (Artifact, Conflict, InvalidSnapshot, NotFound,
                           SessionStore, validate_snapshot)

from test_providers import (ANTHROPIC_MESSAGE, KEY,
                            ProviderTestCase, StubProvider, sse)

COMPLETED = {
    "type": "response.completed",
    "response": {
        "id": "resp_1", "status": "completed", "model": "gpt-6.1-sol",
        "output": [
            {"type": "reasoning", "summary": [], "encrypted_content": "blob-bytes"},
            {"type": "function_call", "call_id": "call_9", "name": "run",
             "arguments": "{\"cmd\": \"ls\"}"},
            {"type": "message", "role": "assistant",
             "content": [{"type": "output_text", "text": "done"}]},
        ],
        "usage": {"input_tokens": 100, "output_tokens": 20},
    },
}


def plan_turn(steps):
    return {
        "type": "response.completed",
        "response": {
            "id": "resp_plan", "status": "completed", "model": "gpt-6.1-sol",
            "output": [
                {"type": "function_call", "call_id": "call_plan",
                 "name": "update_plan",
                 "arguments": json.dumps({"steps": steps})},
            ],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
    }


STEPS = [{"content": "write the change", "status": "in_progress"},
         {"content": "run the tests", "status": "pending"}]


class SessionTests(ProviderTestCase):
    def setUp(self):
        super().setUp()
        self.store = SessionStore(self.root / "sessions.db")

    def open_session(self, model_id="gpt-6.1-sol", tools=None,
                     task_id="task-1", run_id="run-1"):
        return create(self.store, task_id=task_id, run_id=run_id,
                      task_request="List the directory.",
                      instructions=[("system", "You are a coding agent.")],
                      model_id=model_id, tools=tools)

    def serve(self, provider="openai"):
        if provider == "openai":
            self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 42}')
            self.route("/v1/responses", 200, sse(COMPLETED), "text/event-stream")
        else:
            self.route("/v1/messages/count_tokens", 200, b'{"input_tokens": 9}')
            self.route("/v1/messages", 200, json.dumps(ANTHROPIC_MESSAGE).encode())

    def test_create_and_reload(self):
        snapshot = self.open_session()
        validate_snapshot(snapshot)
        loaded = self.store.get(snapshot["session_id"])
        self.assertEqual(loaded["conversation"]["messages"][0]["role"], "user")
        self.assertEqual(loaded["model_epoch"], 0)
        self.assertEqual(loaded["metadata"]["model_profile_ref"]["id"], "gpt-6.1-sol")
        with self.assertRaises(NotFound):
            create(self.store, task_id="t", run_id="r", task_request="x",
                   instructions=[("system", "y")], model_id="no-such-model")
        with self.assertRaises(InvalidSnapshot):
            create(self.store, task_id="t", run_id="r", task_request="x",
                   instructions=[], model_id="gpt-6.1-sol")

    def test_step_commits_a_bound_assistant_turn(self):
        snapshot = self.open_session()
        self.serve()
        outcome = step(self.store, snapshot["session_id"], self.openai_key,
                       base_url=self.base, root=self.root)
        self.assertEqual(outcome["state_version"], 2)
        record = outcome["invocation"]
        self.assertEqual(record["model_epoch"], 0)
        self.assertEqual(record["credential_profile"], self.openai_key)
        committed = self.store.get(snapshot["session_id"])
        message = committed["conversation"]["messages"][-1]
        self.assertEqual((message["role"], message["trust"], message["event_sequence"]),
                         ("assistant", "model_output", 2))
        self.assertEqual(message["source_ref"]["id"], record["invocation_id"])
        self.assertEqual(committed["metadata"]["invocation_refs"],
                         [{"id": record["invocation_id"], "version": 1}])
        # The tool call is a proposed operation owned by the run, not executed.
        operations = committed["metadata"]["operations"]
        self.assertEqual(len(operations), 1)
        self.assertEqual((operations[0]["state"], operations[0]["owner_ref"],
                          operations[0]["origin_model_epoch"]),
                         ("proposed", "run-1", 0))
        self.assertEqual(message["operation_ids"], [operations[0]["operation_id"]])
        # The reasoning blob moved to its declared native path, not the message.
        blob = json.loads(self.store.get_artifact(snapshot["session_id"], message["content_ref"]))
        stored_types = [b["type"] for b in blob["blocks"]]
        self.assertEqual(stored_types, ["opaque", "tool_call", "text"])
        self.assertIn("artifact_id", blob["blocks"][0])
        self.assertIn("invocation", blob)  # bound evidence rides the message blob
        self.assertEqual(len(committed["metadata"]["provider_extensions"]), 1)
        self.assertNotIn(KEY, json.dumps(committed))

    def test_next_step_resends_the_continuation(self):
        snapshot = self.open_session()
        self.serve()
        step(self.store, snapshot["session_id"], self.openai_key,
             base_url=self.base, root=self.root)
        step(self.store, snapshot["session_id"], self.openai_key,
             base_url=self.base, root=self.root)
        sent = json.loads(StubProvider.calls[-1][3])
        kinds = [item["type"] for item in sent["input"]]
        # Turn 1 replayed from canonical state: user text, then the reasoning
        # continuation restored verbatim from its provider_extensions blob.
        self.assertEqual(kinds, ["message", "reasoning", "function_call", "message"])
        self.assertEqual(sent["input"][1],
                         {"type": "reasoning", "summary": [],
                          "encrypted_content": "blob-bytes"})
        # The committed second turn: two assistant messages, two invocations.
        committed = self.store.get(snapshot["session_id"])
        self.assertEqual(len(committed["metadata"]["invocation_refs"]), 2)
        self.assertEqual(committed["conversation"]["through_sequence"], 3)

    def test_tools_project_from_the_registry_resource(self):
        tools = [{"name": "run", "description": "run", "parameters": {"type": "object"}}]
        snapshot = self.open_session(tools=tools)
        self.serve()
        step(self.store, snapshot["session_id"], self.openai_key,
             base_url=self.base, root=self.root)
        sent = json.loads(StubProvider.calls[-1][3])
        self.assertEqual(sent["tools"][0], {"type": "function", "name": "run",
                                            "description": "run",
                                            "parameters": {"type": "object"}})
        # The runtime plan tool is declared alongside on planning profiles.
        self.assertEqual(sent["tools"][1]["name"], "update_plan")

    def advance(self, snapshot, op_index=0, **patches):
        document = copy.deepcopy(snapshot)
        document["state_version"] += 1
        document["metadata"]["operations"][op_index].update(patches)
        return self.store.commit(
            document, expected_version=snapshot["state_version"],
            expected_epoch=snapshot["model_epoch"],
            idempotency_key="advance-%d" % document["state_version"]).snapshot

    def test_tool_result_message_projects(self):
        snapshot = self.open_session()
        self.serve()
        step(self.store, snapshot["session_id"], self.openai_key,
             base_url=self.base, root=self.root)
        committed = self.store.get(snapshot["session_id"])
        operation_id = committed["metadata"]["operations"][0]["operation_id"]
        # Operation evidence walks the legal chain before its result attaches.
        committed = self.advance(committed, state="authorized")
        committed = self.advance(committed, state="dispatched",
                                 dispatch_record_ref="dispatch-1")
        committed = self.advance(committed, state="running")
        result_blob = Artifact("artifact-tool-0007", session_inference.TOOL_MEDIA,
                               json.dumps({"call_id": "call_9",
                                           "blocks": [{"type": "text", "text": "out"}]}
                                          ).encode())
        document = copy.deepcopy(committed)
        document["state_version"] += 1
        document["metadata"]["operations"][0]["state"] = "succeeded"
        document["metadata"]["operations"][0]["result_ref"] = result_blob.reference
        document["conversation"]["through_sequence"] = 7
        document["conversation"]["messages"].append({
            "message_id": "message-0007", "event_sequence": 7, "role": "tool",
            "trust": "tool_output", "source_ref": {"id": "dispatch-1", "version": 1},
            "content_ref": result_blob.reference, "operation_ids": [operation_id]})
        self.store.commit(document, expected_version=committed["state_version"],
                          expected_epoch=0,
                          idempotency_key="tool-result-1", artifacts=(result_blob,))
        step(self.store, snapshot["session_id"], self.openai_key,
             base_url=self.base, root=self.root)
        sent = json.loads(StubProvider.calls[-1][3])
        outputs = [i for i in sent["input"] if i["type"] == "function_call_output"]
        self.assertEqual(outputs[-1]["call_id"], "call_9")

    def test_provider_failure_and_raced_steps_commit_nothing(self):
        snapshot = self.open_session()
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 42}')
        self.route("/v1/responses", 429, b'{"error": {"message": "quota"}}')
        with self.assertRaises(ProviderError) as caught:
            step(self.store, snapshot["session_id"], self.openai_key,
                 base_url=self.base, root=self.root)
        self.assertEqual(caught.exception.code, "usage_limit")
        self.assertEqual(self.store.get(snapshot["session_id"])["state_version"], 1)

        self.serve()
        gate = threading.Barrier(2)
        real = session_inference.admit
        def gated(*a, **k):
            gate.wait(15)
            return real(*a, **k)
        outcomes, errors = [], []

        def attempt():
            try:
                outcomes.append(step(self.store, snapshot["session_id"],
                                     self.openai_key,
                                     base_url=self.base, root=self.root))
            except Conflict as exc:
                errors.append(exc)

        with mock.patch.object(session_inference, "admit", gated):
            threads = [threading.Thread(target=attempt) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertEqual(len(outcomes), 1)  # one commit won; the other raised
        self.assertEqual(len(errors), 1)
        committed = self.store.get(snapshot["session_id"])
        self.assertEqual(committed["state_version"], 2)
        self.assertEqual(len(committed["conversation"]["messages"]), 2)

    def test_wrong_credential_and_profile_are_refused(self):
        snapshot = self.open_session()
        with self.assertRaises(InvalidSnapshot):
            step(self.store, snapshot["session_id"], self.anthropic_key,
                 base_url=self.base, root=self.root)
        with self.assertRaises(NotFound):
            session_inference.model_profile("mystery")
        self.assertEqual(StubProvider.calls, [])

    def test_anthropic_session(self):
        snapshot = self.open_session(model_id="claude-haiku-5-5")
        self.serve("anthropic")
        outcome = step(self.store, snapshot["session_id"], self.anthropic_key,
                       base_url=self.base, root=self.root)
        self.assertEqual(outcome["invocation"]["provider"], "anthropic")
        sent = json.loads(StubProvider.calls[-1][3])
        # The reminder joins the protected prefix while no plan exists.
        self.assertTrue(sent["system"].startswith("You are a coding agent."))
        self.assertIn("No plan exists yet", sent["system"])
        self.assertEqual(sent["messages"][0]["role"], "user")

    def test_swap_model_rebinds_epoch_and_profile_atomically(self):
        snapshot = self.open_session()
        self.serve()
        step(self.store, snapshot["session_id"], self.openai_key,
             base_url=self.base, root=self.root)
        self.route("/v1/messages/count_tokens", 200, b'{"input_tokens": 9}')
        record = session_inference.swap_model(
            self.store, snapshot["session_id"], "claude-haiku-5-5",
            self.anthropic_key, base_url=self.base, root=self.root)
        self.assertEqual(record["status"], "completed")
        committed = self.store.get(snapshot["session_id"])
        validate_snapshot(committed)
        self.assertEqual(committed["model_epoch"], 1)
        self.assertEqual(
            committed["metadata"]["model_profile_ref"]["id"], "claude-haiku-5-5")
        self.assertEqual(committed["metadata"]["swap"]["from_epoch"], 0)
        # The target's validated request is preserved as swap evidence.
        projection = committed["metadata"]["swap"]["projection_ref"]
        request = json.loads(
            self.store.get_artifact(snapshot["session_id"], projection))
        self.assertIn("instructions", request)
        self.assertIn("items", request)
        # A writer holding the old epoch can no longer commit a turn.
        self.serve()
        with self.assertRaises(Conflict):
            self.store.commit(
                copy.deepcopy(committed),
                expected_version=committed["state_version"], expected_epoch=0,
                idempotency_key="stale-epoch")
        # The target model drives turns under the new epoch.
        self.serve("anthropic")
        outcome = step(self.store, snapshot["session_id"], self.anthropic_key,
                       base_url=self.base, root=self.root)
        self.assertEqual(outcome["invocation"]["model_epoch"], 1)
        self.assertEqual(outcome["invocation"]["provider"], "anthropic")

    def test_swap_blocked_keeps_source_binding_and_fences_inference(self):
        snapshot = self.open_session()
        # The projected request cannot fit a 1-token window.
        self.route("/v1/messages/count_tokens", 200,
                   b'{"input_tokens": 99999999}')
        record = session_inference.swap_model(
            self.store, snapshot["session_id"], "claude-haiku-5-5",
            self.anthropic_key, base_url=self.base, root=self.root)
        self.assertEqual(record["status"], "blocked")
        # The target's own reduction stage runs first; nothing can give way.
        self.assertEqual(record["reason_code"], "context_not_representable")
        committed = self.store.get(snapshot["session_id"])
        validate_snapshot(committed)
        self.assertEqual(committed["model_epoch"], 0)
        self.assertEqual(
            committed["metadata"]["model_profile_ref"]["id"], "gpt-6.1-sol")
        # The fence stays until a recorded recovery decision.
        self.serve()
        with self.assertRaises(InvalidSnapshot):
            step(self.store, snapshot["session_id"], self.openai_key,
                 base_url=self.base, root=self.root)

    def test_switch_back_is_a_new_swap_with_a_fresh_epoch(self):
        snapshot = self.open_session()
        self.route("/v1/messages/count_tokens", 200, b'{"input_tokens": 9}')
        session_inference.swap_model(
            self.store, snapshot["session_id"], "claude-haiku-5-5",
            self.anthropic_key, base_url=self.base, root=self.root)
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 9}')
        record = session_inference.swap_model(
            self.store, snapshot["session_id"], "gpt-6.1-sol",
            self.openai_key, base_url=self.base, root=self.root)
        self.assertEqual(record["status"], "completed")
        committed = self.store.get(snapshot["session_id"])
        validate_snapshot(committed)
        self.assertEqual((committed["model_epoch"],
                          committed["metadata"]["swap"]["from_epoch"]), (2, 1))
        self.assertEqual(
            committed["metadata"]["model_profile_ref"]["id"], "gpt-6.1-sol")

    def test_interrupted_coordinator_resumes_its_own_swap(self):
        snapshot = self.open_session()
        # A crash after `preparing` leaves the slot held: the same swap_id
        # resumes, a different one conflicts.
        committed = self.store.get(snapshot["session_id"])
        document = copy.deepcopy(committed)
        document["state_version"] += 1
        document["metadata"]["swap"] = {
            "swap_id": "swap-crashed", "status": "preparing",
            "from_epoch": 0, "to_epoch": 1,
            "from_profile_ref": {"id": "gpt-6.1-sol", "version": 1},
            "to_profile_ref": {"id": "claude-haiku-5-5", "version": 1},
            "base_state_version": 1,
            "projection_ref": None, "reason_code": None}
        self.store.commit_swap(
            document, expected_version=committed["state_version"],
            expected_epoch=0, idempotency_key="plant-preparing")
        with self.assertRaises(Conflict):  # a stranger cannot take the slot
            session_inference.swap_model(
                self.store, snapshot["session_id"], "claude-haiku-5-5",
                self.anthropic_key, swap_id="swap-other",
                base_url=self.base, root=self.root)
        self.route("/v1/messages/count_tokens", 200, b'{"input_tokens": 9}')
        record = session_inference.swap_model(
            self.store, snapshot["session_id"], "claude-haiku-5-5",
            self.anthropic_key, swap_id="swap-crashed",
            base_url=self.base, root=self.root)
        self.assertEqual(record["status"], "completed")
        self.assertEqual(self.store.get(snapshot["session_id"])["model_epoch"], 1)

    def test_swap_model_refuses_bad_targets(self):
        snapshot = self.open_session()
        with self.assertRaises(Conflict):
            session_inference.swap_model(
                self.store, snapshot["session_id"], "gpt-6.1-sol",
                self.openai_key, base_url=self.base, root=self.root)
        with self.assertRaises(NotFound):
            session_inference.swap_model(
                self.store, snapshot["session_id"], "mystery",
                self.openai_key, base_url=self.base, root=self.root)
        self.assertEqual(StubProvider.calls, [])


class DriveTests(SessionTests):
    def text_turn(self):
        text_only = {"type": "response.completed",
                     "response": {"id": "r", "status": "completed", "model": "gpt-6.1-sol",
                                  "output": [{"type": "message", "role": "assistant",
                                              "content": [{"type": "output_text",
                                                           "text": "done"}]}],
                                  "usage": {}}}
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 9}')
        self.route("/v1/responses", 200, sse(text_only), "text/event-stream")

    def test_completes_a_text_turn_and_awaits_proposals(self):
        snapshot = self.open_session()
        self.text_turn()
        outcome = drive(self.store, snapshot["session_id"], self.openai_key,
                        base_url=self.base, root=self.root)
        self.assertEqual((outcome["outcome"], outcome["stop_reason"], outcome["steps"]),
                         ("completed", "end", 1))

        self.serve()  # now the model proposes a tool
        outcome = drive(self.store, snapshot["session_id"], self.openai_key,
                        base_url=self.base, root=self.root)
        self.assertEqual(outcome["outcome"], "awaiting_dispatch")
        self.assertEqual(len(outcome["pending_operations"]), 1)
        # Calling drive again without results stops immediately, no new call.
        calls = len(StubProvider.calls)
        outcome = drive(self.store, snapshot["session_id"], self.openai_key,
                        base_url=self.base, root=self.root)
        self.assertEqual(outcome["outcome"], "awaiting_dispatch")
        self.assertEqual(len(StubProvider.calls), calls)

    def test_pause_resume_and_step_limit(self):
        snapshot = self.open_session()
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 9}')
        self.route("/v1/responses", 429, b'{"error": {"message": "quota"}}')
        outcome = drive(self.store, snapshot["session_id"], self.openai_key,
                        base_url=self.base, root=self.root)
        self.assertEqual((outcome["outcome"], outcome["reason_code"]),
                         ("paused", "usage_limit"))
        self.assertEqual(self.store.get(snapshot["session_id"])["state_version"], 1)
        self.serve()  # quota restored: resume replays committed state
        outcome = drive(self.store, snapshot["session_id"], self.openai_key,
                        base_url=self.base, root=self.root)
        self.assertEqual(outcome["outcome"], "awaiting_dispatch")
        # A completed session at the invocation limit stops without a call.
        second = self.open_session(task_id="task-2", run_id="run-2")
        self.text_turn()
        self.assertEqual(drive(self.store, second["session_id"], self.openai_key,
                               base_url=self.base, root=self.root)["outcome"],
                         "completed")
        calls = len(StubProvider.calls)
        outcome = drive(self.store, second["session_id"], self.openai_key,
                        max_steps=1, base_url=self.base, root=self.root)
        self.assertEqual((outcome["outcome"], outcome["reason_code"]),
                         ("stopped", "step_limit"))
        self.assertEqual(len(StubProvider.calls), calls)

    def test_record_tool_result_walks_the_chain_and_continues(self):
        snapshot = self.open_session()
        self.serve()
        outcome = drive(self.store, snapshot["session_id"], self.openai_key,
                        base_url=self.base, root=self.root)
        operation_id = outcome["pending_operations"][0]
        record_tool_result(
            self.store, snapshot["session_id"], operation_id, succeeded=True,
            blocks=[{"type": "text", "text": "out"}], call_id="call_9",
            dispatch_record_ref="dispatch-1")
        committed = self.store.get(snapshot["session_id"])
        operation = committed["metadata"]["operations"][0]
        self.assertEqual(operation["state"], "succeeded")
        self.assertIsNotNone(operation["dispatch_record_ref"])
        self.assertIsNotNone(operation["result_ref"])
        tool = committed["conversation"]["messages"][-1]
        self.assertEqual((tool["role"], tool["operation_ids"]), ("tool", [operation_id]))
        with self.assertRaises(Conflict):
            record_tool_result(self.store, snapshot["session_id"], operation_id,
                               succeeded=True, blocks=[], call_id="call_9",
                               dispatch_record_ref="dispatch-2")
        with self.assertRaises(NotFound):
            record_tool_result(self.store, snapshot["session_id"], "operation-none",
                               succeeded=True, blocks=[], call_id="x",
                               dispatch_record_ref="dispatch-2")
        # Now the loop continues: the next step carries the result.
        self.serve()
        outcome = drive(self.store, snapshot["session_id"], self.openai_key,
                        base_url=self.base, root=self.root)
        self.assertEqual(outcome["outcome"], "awaiting_dispatch")
        sent = json.loads(StubProvider.calls[-1][3])
        self.assertIn("function_call_output",
                      [item["type"] for item in sent["input"]])

    def _scaled_counts(self, factor):
        """Count route: input_tokens = rendered request size × factor."""
        def count():
            body = StubProvider.calls[-1][3]
            return (200, "application/json",
                    json.dumps({"input_tokens": len(body) * factor}).encode())
        StubProvider.routes["/v1/responses/input_tokens"] = count

    def _tool_result(self, session_id, operation_id, call_id, text, index):
        record_tool_result(
            self.store, session_id, operation_id, succeeded=True,
            blocks=[{"type": "text", "text": text}], call_id=call_id,
            dispatch_record_ref="dispatch-%d" % index,
            idempotency_key="result-%d" % index)

    def test_elision_stubs_a_bulky_result_under_soft_pressure(self):
        snapshot = self.open_session()
        bulky = "line of tool output\n" * 2200  # ~44 KB rendered body
        pending = []
        for index in range(3):
            self.serve()
            outcome = drive(self.store, snapshot["session_id"],
                            self.openai_key, base_url=self.base, root=self.root)
            pending.append(outcome["pending_operations"][0])
            self._tool_result(snapshot["session_id"], pending[-1], "call_9",
                              bulky if index == 0 else "ok", index + 1)
        op_one = pending[0]
        # Three turns put the bulky result outside the two-turn recent
        # window; ~266 KB request at ×6 sits over the 153.6k soft band but
        # under the 256k window once that one result stubs.
        self._scaled_counts(6)
        self.route("/v1/responses", 200, sse(COMPLETED), "text/event-stream")
        outcome = step(self.store, snapshot["session_id"], self.openai_key,
                       base_url=self.base, root=self.root)
        blob = json.loads(self.store.get_artifact(
            snapshot["session_id"],
            outcome["snapshot"]["conversation"]["messages"][-1]["content_ref"]))
        context = blob["invocation"]["context"]
        self.assertEqual(context["outcome"], "elided")
        self.assertEqual(context["elided"], [op_one])
        # The dispatched request carries the stub, not the 44 KB body.
        sent = json.loads(StubProvider.calls[-1][3])
        outputs = [i for i in sent["input"]
                   if i["type"] == "function_call_output"]
        first = outputs[0]["output"]
        self.assertIn("tool output elided: operation " + op_one, first)
        self.assertIn("read or re-run", first)
        self.assertLess(len(first), 1000)
        self.assertNotIn("line of tool output", first)
        # Sticky: a later projection still stubs it, no full body.
        self.serve()
        step(self.store, snapshot["session_id"], self.openai_key,
             base_url=self.base, root=self.root)
        sent = json.loads(StubProvider.calls[-1][3])
        outputs = [i for i in sent["input"]
                   if i["type"] == "function_call_output"]
        self.assertIn("tool output elided", outputs[0]["output"])
        committed = self.store.get(snapshot["session_id"])
        validate_snapshot(committed)

    def test_oversized_result_truncates_with_a_marker(self):
        snapshot = self.open_session()
        self.serve()
        outcome = drive(self.store, snapshot["session_id"], self.openai_key,
                        base_url=self.base, root=self.root)
        op = outcome["pending_operations"][0]
        self._tool_result(snapshot["session_id"], op, "call_9",
                          "x" * 30_000, 1)  # over the 24k truncation bound
        self._scaled_counts(1)  # small request — no reduction stage needed
        self.route("/v1/responses", 200, sse(COMPLETED), "text/event-stream")
        step(self.store, snapshot["session_id"], self.openai_key,
             base_url=self.base, root=self.root)
        sent = json.loads(StubProvider.calls[-1][3])
        output = [i for i in sent["input"]
                  if i["type"] == "function_call_output"][0]["output"]
        self.assertIn("truncated: 6000 chars omitted", output)
        self.assertIn("Re-read or re-run", output)

    def test_hard_overflow_without_distillation_blocks_honestly(self):
        # Fixed content is never elidable: 300 KB of instructions alone
        # cannot fit the 256k window at any reduction stage.
        snapshot = create(self.store, task_id="task-big", run_id="run-big",
                          task_request="Try.",
                          instructions=[("system", "rule " * 60_000)],
                          model_id="gpt-6.1-sol")
        self._scaled_counts(1)  # ~300 KB fixed: nothing can be given up
        self.route("/v1/responses", 200, sse(COMPLETED), "text/event-stream")
        before = self.store.get(snapshot["session_id"])["state_version"]
        with self.assertRaises(ProviderError) as caught:
            step(self.store, snapshot["session_id"], self.openai_key,
                 base_url=self.base, root=self.root)
        self.assertEqual(caught.exception.reason, "context_not_representable")
        # A blocked dispatch commits nothing.
        self.assertEqual(self.store.get(snapshot["session_id"])["state_version"],
                         before)

    def test_plan_tool_registers_and_first_request_carries_reminder(self):
        snapshot = self.open_session(tools=[{"name": "ls", "description": "list",
                                           "parameters": {"type": "object"}}])
        committed = self.store.get(snapshot["session_id"])
        registry = next(r for r in committed["metadata"]["resources"]
                        if r["resource_id"] == "resource-tools")
        tools = json.loads(self.store.get_artifact(
            snapshot["session_id"], registry["descriptor_ref"]))
        self.assertIn("update_plan", {tool["name"] for tool in tools})
        self.serve()
        step(self.store, snapshot["session_id"], self.openai_key,
             base_url=self.base, root=self.root)
        sent = json.loads(StubProvider.calls[-1][3])
        self.assertIn("No plan exists yet", sent["instructions"])

    def test_accepted_plan_stores_a_version_and_projects_it(self):
        snapshot = self.open_session(tools=[{"name": "ls", "description": "list",
                                           "parameters": {"type": "object"}}])
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 10}')
        self.route("/v1/responses", 200, sse(plan_turn(STEPS)),
                   "text/event-stream")
        outcome = drive(self.store, snapshot["session_id"], self.openai_key,
                        base_url=self.base, root=self.root)
        op = outcome["pending_operations"][0]
        self._tool_result(snapshot["session_id"], op, "call_plan", "ok", 1)
        committed = self.store.get(snapshot["session_id"])
        plan = committed["metadata"]["plan"]
        self.assertEqual((plan["version"], plan["model_epoch"]), (1, 0))
        self.assertEqual(plan["operation_ref"]["id"], op)
        stored = json.loads(self.store.get_artifact(
            snapshot["session_id"], plan["current_ref"]))
        self.assertEqual(stored["steps"], STEPS)
        # The next request renders the plan, epoch-labeled — not replayed
        # from message history.
        self.serve()
        step(self.store, snapshot["session_id"], self.openai_key,
             base_url=self.base, root=self.root)
        sent = json.loads(StubProvider.calls[-1][3])
        self.assertIn("write the change", sent["instructions"])
        self.assertIn("recorded under model epoch 0", sent["instructions"])
        self.assertNotIn("No plan exists yet", sent["instructions"])
        validate_snapshot(committed)

    def test_a_second_plan_update_bumps_the_version(self):
        snapshot = self.open_session(tools=[{"name": "ls", "description": "list",
                                           "parameters": {"type": "object"}}])
        versions = (STEPS, [{"content": "done", "status": "completed"}])
        for index, steps in enumerate(versions):
            self.route("/v1/responses/input_tokens", 200,
                       b'{"input_tokens": 10}')
            self.route("/v1/responses", 200, sse(plan_turn(steps)),
                       "text/event-stream")
            outcome = drive(self.store, snapshot["session_id"],
                            self.openai_key, base_url=self.base, root=self.root)
            op = outcome["pending_operations"][0]
            self._tool_result(snapshot["session_id"], op, "call_plan",
                              "ok", index + 1)
        plan = self.store.get(snapshot["session_id"])["metadata"]["plan"]
        self.assertEqual(plan["version"], 2)

    def test_an_invalid_plan_at_commit_refuses_and_leaves_no_record(self):
        snapshot = self.open_session(tools=[{"name": "ls", "description": "list",
                                           "parameters": {"type": "object"}}])
        bad = [{"content": "x", "status": "bogus"}]
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 10}')
        self.route("/v1/responses", 200, sse(plan_turn(bad)),
                   "text/event-stream")
        outcome = drive(self.store, snapshot["session_id"], self.openai_key,
                        base_url=self.base, root=self.root)
        op = outcome["pending_operations"][0]
        with self.assertRaises(InvalidSnapshot):
            self._tool_result(snapshot["session_id"], op, "call_plan", "ok", 1)
        committed = self.store.get(snapshot["session_id"])
        self.assertIsNone(committed["metadata"]["plan"])

    def test_plan_survives_a_model_switch_with_its_epoch_label(self):
        snapshot = self.open_session(tools=[{"name": "ls", "description": "list",
                                           "parameters": {"type": "object"}}])
        self.route("/v1/responses/input_tokens", 200, b'{"input_tokens": 10}')
        self.route("/v1/responses", 200, sse(plan_turn(STEPS)),
                   "text/event-stream")
        outcome = drive(self.store, snapshot["session_id"], self.openai_key,
                        base_url=self.base, root=self.root)
        self._tool_result(snapshot["session_id"],
                          outcome["pending_operations"][0], "call_plan", "ok", 1)
        self.route("/v1/messages/count_tokens", 200, b'{"input_tokens": 9}')
        session_inference.swap_model(
            self.store, snapshot["session_id"], "claude-haiku-5-5",
            self.anthropic_key, base_url=self.base, root=self.root)
        committed = self.store.get(snapshot["session_id"])
        self.assertEqual(committed["metadata"]["plan"]["version"], 1)
        self.assertEqual(committed["metadata"]["plan"]["model_epoch"], 0)
        self.route("/v1/messages", 200, json.dumps(ANTHROPIC_MESSAGE).encode())
        step(self.store, snapshot["session_id"], self.anthropic_key,
             base_url=self.base, root=self.root)
        sent = json.loads(StubProvider.calls[-1][3])
        self.assertIn("write the change", sent["system"])
        self.assertIn("recorded under model epoch 0", sent["system"])

    # --- stage 2: validated distillation ------------------------------------

    def _big_turn(self, text):
        return {
            "type": "response.completed",
            "response": {
                "id": "resp_big", "status": "completed",
                "model": "gpt-6.1-sol",
                "output": [{"type": "message", "role": "assistant",
                            "content": [{"type": "output_text",
                                         "text": text}]}],
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        }

    def _distill_route(self, summary_text, other):
        """Serve the distiller's own answer; every other call gets `other`."""
        def respond():
            request = json.loads(StubProvider.calls[-1][3])
            if "compressing earlier work" in (request.get("instructions") or ""):
                return (200, "text/event-stream",
                        sse(self._big_turn(summary_text)))
            return (200, "text/event-stream", sse(other))
        StubProvider.routes["/v1/responses"] = respond

    def _grow_text(self, snapshot, turns, size=30_000):
        for index in range(turns):
            self.route("/v1/responses/input_tokens", 200,
                       b'{"input_tokens": 10}')
            self.route("/v1/responses", 200,
                       sse(self._big_turn("work %d " % index + "z" * size)),
                       "text/event-stream")
            step(self.store, snapshot["session_id"], self.openai_key,
                 base_url=self.base, root=self.root)

    def test_hard_pressure_distills_a_validated_summary(self):
        snapshot = self.open_session()
        self._grow_text(snapshot, 8)  # ~240 KB: over the hard band
        # After elision nothing is elidable, so stage 2 runs. The
        # distiller sees the rendered covered pieces.
        self._scaled_counts(1)
        self._distill_route("Turns 1-6 wrote files; all succeeded.",
                            self._big_turn("kept going"))
        outcome = step(self.store, snapshot["session_id"], self.openai_key,
                       base_url=self.base, root=self.root)
        committed = outcome["snapshot"]
        summary = committed["conversation"]["summary"]
        self.assertIsNotNone(summary)
        lo, hi = (summary["source_from_sequence"],
                  summary["source_through_sequence"])
        self.assertEqual(lo, 2)  # the task request stays verbatim
        self.assertLess(hi, committed["conversation"]["through_sequence"])
        covered = {m["source_ref"]["id"] for m in
                   committed["conversation"]["messages"]
                   if lo <= m["event_sequence"] <= hi}
        self.assertEqual({r["id"] for r in summary["source_refs"]}, covered)
        self.assertEqual(summary["distiller_profile_ref"],
                         committed["metadata"]["model_profile_ref"])
        stored = json.loads(self.store.get_artifact(
            snapshot["session_id"], summary["content_ref"]))
        self.assertEqual(stored["text"],
                         "Turns 1-6 wrote files; all succeeded.")
        # The validation record is the distiller's own bound invocation,
        # embedded in the summary artifact and named by validation_ref.
        record = stored["distilled_by"]
        self.assertEqual(record["model_profile"], "gpt-6.1-sol")
        self.assertEqual(record["model_epoch"], committed["model_epoch"])
        self.assertEqual(summary["validation_ref"],
                         {"id": record["invocation_id"], "version": 1})
        self.assertIn({"id": record["invocation_id"], "version": 1},
                      committed["metadata"]["invocation_refs"])
        # The wire carries the labeled summary, not the covered bodies.
        sent = json.loads(StubProvider.calls[-1][3])
        rendered = json.dumps(sent["input"])
        self.assertIn("earlier-work summary", rendered)
        self.assertIn("Turns 1-6 wrote files", rendered)
        self.assertNotIn("work 0 " + "z" * 100, rendered)
        validate_snapshot(committed)

    def test_distill_failure_commits_nothing(self):
        snapshot = self.open_session()
        self._grow_text(snapshot, 8)
        self._scaled_counts(1)
        self._distill_route("x" * 9_000,  # over the summary text cap
                            self._big_turn("kept going"))
        before = self.store.get(snapshot["session_id"])["state_version"]
        with self.assertRaises(ProviderError) as caught:
            step(self.store, snapshot["session_id"], self.openai_key,
                 base_url=self.base, root=self.root)
        self.assertEqual(caught.exception.reason, "context_not_representable")
        committed = self.store.get(snapshot["session_id"])
        self.assertEqual(committed["state_version"], before)
        self.assertIsNone(committed["conversation"]["summary"])
        self.assertEqual(self.store.artifacts_by_media(
            snapshot["session_id"], session_inference.SUMMARY_MEDIA), [])

    def test_distillation_never_covers_a_turn_with_an_open_operation(self):
        snapshot = self.open_session()
        self.route("/v1/responses/input_tokens", 200,
                   b'{"input_tokens": 10}')
        self.route("/v1/responses", 200, sse(COMPLETED), "text/event-stream")
        step(self.store, snapshot["session_id"], self.openai_key,
             base_url=self.base, root=self.root)  # seq 2 proposes call_9
        self._grow_text(snapshot, 9)
        self._scaled_counts(1)
        self._distill_route("Summarized the text turns.",
                            self._big_turn("kept going"))
        outcome = step(self.store, snapshot["session_id"], self.openai_key,
                       base_url=self.base, root=self.root)
        committed = outcome["snapshot"]
        summary = committed["conversation"]["summary"]
        self.assertIsNotNone(summary)
        # The pinned proposal turn stays on the wire — covering it would
        # orphan the operation's eventual result.
        self.assertGreater(summary["source_from_sequence"], 2)
        sent = json.loads(StubProvider.calls[-1][3])
        calls = [i for i in sent["input"] if i["type"] == "function_call"]
        self.assertEqual([c["call_id"] for c in calls], ["call_9"])
        validate_snapshot(committed)

    def test_a_second_distillation_replaces_and_subsumes(self):
        snapshot = self.open_session()
        self._grow_text(snapshot, 8)
        self._scaled_counts(1)
        self._distill_route("First summary.", self._big_turn("kept going"))
        step(self.store, snapshot["session_id"], self.openai_key,
             base_url=self.base, root=self.root)
        first = self.store.get(snapshot["session_id"])
        old = first["conversation"]["summary"]
        old_span = (old["source_from_sequence"], old["source_through_sequence"])
        # Grow past the hard band again; the replacement covers the old span.
        self._grow_text(snapshot, 8)
        self._scaled_counts(1)
        self._distill_route("Second summary, covering more.",
                            self._big_turn("kept going"))
        outcome = step(self.store, snapshot["session_id"], self.openai_key,
                       base_url=self.base, root=self.root)
        committed = outcome["snapshot"]
        summary = committed["conversation"]["summary"]
        self.assertNotEqual(summary["summary_id"], old["summary_id"])
        self.assertNotEqual(summary["validation_ref"], old["validation_ref"])
        self.assertLessEqual(summary["source_from_sequence"], old_span[0])
        self.assertGreaterEqual(summary["source_through_sequence"], old_span[1])
        # Old facts carry forward; old evidence stays reachable for
        # accounting even though nothing references it anymore.
        self.assertTrue(set(tuple(r.values())
                            for r in old["required_fact_refs"])
                        <= set(tuple(r.values())
                               for r in summary["required_fact_refs"]))
        self.assertEqual(len(self.store.artifacts_by_media(
            snapshot["session_id"], session_inference.SUMMARY_MEDIA)), 2)
        validate_snapshot(committed)

    def test_summary_survives_a_model_switch(self):
        snapshot = self.open_session()
        self._grow_text(snapshot, 8)
        self._scaled_counts(1)
        self._distill_route("A stable summary.", self._big_turn("kept going"))
        step(self.store, snapshot["session_id"], self.openai_key,
             base_url=self.base, root=self.root)
        self.route("/v1/messages/count_tokens", 200, b'{"input_tokens": 9}')
        session_inference.swap_model(
            self.store, snapshot["session_id"], "claude-haiku-5-5",
            self.anthropic_key, base_url=self.base, root=self.root)
        committed = self.store.get(snapshot["session_id"])
        self.assertIsNotNone(committed["conversation"]["summary"])
        self.route("/v1/messages", 200, json.dumps(ANTHROPIC_MESSAGE).encode())
        step(self.store, snapshot["session_id"], self.anthropic_key,
             base_url=self.base, root=self.root)
        sent = json.loads(StubProvider.calls[-1][3])
        rendered = json.dumps(sent["messages"])
        self.assertIn("earlier-work summary", rendered)
        self.assertIn("A stable summary.", rendered)

    # --- swap recovery --------------------------------------------------------

    def test_resolve_releases_a_terminal_fence_on_the_source_binding(self):
        snapshot = self.open_session()
        # The target's window refuses the projection — a terminal block
        # keeps the fence recorded until the recovery action releases it.
        self.route("/v1/messages/count_tokens", 200,
                   b'{"input_tokens": 999999999}')
        session_inference.swap_model(
            self.store, snapshot["session_id"], "claude-haiku-5-5",
            self.anthropic_key, base_url=self.base, root=self.root)
        committed = self.store.get(snapshot["session_id"])
        self.assertEqual(committed["metadata"]["swap"]["status"], "blocked")
        self.assertEqual(committed["metadata"]["model_profile_ref"]["id"],
                         "gpt-6.1-sol")
        self.serve()
        with self.assertRaises(InvalidSnapshot):
            step(self.store, snapshot["session_id"], self.openai_key,
                 base_url=self.base, root=self.root)
        self.assertEqual(session_inference.swap_resolve(
            self.store, snapshot["session_id"]), "released")
        committed = self.store.get(snapshot["session_id"])
        self.assertIsNone(committed["metadata"]["swap"])
        self.assertEqual(committed["model_epoch"], 0)
        outcome = step(self.store, snapshot["session_id"], self.openai_key,
                       base_url=self.base, root=self.root)
        self.assertEqual(outcome["state_version"],
                         committed["state_version"] + 1)

    def test_resolve_settles_orphaned_coordinator_phases(self):
        real = session_inference._commit_swap

        def orphan(*statuses):
            def crash(store, snap, swap, **kwargs):
                if swap["status"] in statuses:
                    raise Conflict("coordinator died")
                return real(store, snap, swap, **kwargs)
            return mock.patch.object(session_inference, "_commit_swap", crash)

        # `preparing` orphan: died before the rebind — abort then release.
        snapshot = self.open_session()
        self.route("/v1/messages/count_tokens", 200, b'{"input_tokens": 9}')
        with orphan("committed"):
            with self.assertRaises(Conflict):
                session_inference.swap_model(
                    self.store, snapshot["session_id"], "claude-haiku-5-5",
                    self.anthropic_key, base_url=self.base, root=self.root)
        stuck = self.store.get(snapshot["session_id"])
        self.assertEqual(stuck["metadata"]["swap"]["status"], "preparing")
        self.assertEqual(session_inference.swap_resolve(
            self.store, snapshot["session_id"]), "released")
        committed = self.store.get(snapshot["session_id"])
        self.assertIsNone(committed["metadata"]["swap"])
        self.assertEqual(committed["model_epoch"], 0)

        # `committed` orphan: the rebind is durable — completing is truth.
        snapshot = self.open_session(task_id="task-2", run_id="run-2")
        with orphan("completed", "failed_after_commit"):
            with self.assertRaises(Conflict):
                session_inference.swap_model(
                    self.store, snapshot["session_id"], "claude-haiku-5-5",
                    self.anthropic_key, base_url=self.base, root=self.root)
        stuck = self.store.get(snapshot["session_id"])
        self.assertEqual(stuck["metadata"]["swap"]["status"], "committed")
        self.assertEqual(stuck["model_epoch"], 1)
        self.assertEqual(session_inference.swap_resolve(
            self.store, snapshot["session_id"]), "completed")
        committed = self.store.get(snapshot["session_id"])
        self.assertEqual(committed["metadata"]["swap"]["status"], "completed")
        self.assertEqual(committed["metadata"]["model_profile_ref"]["id"],
                         "claude-haiku-5-5")

        # `failed_after_commit`: the rebind stands; the record completes.
        snapshot = self.open_session(task_id="task-3", run_id="run-3")
        with orphan("completed"):
            outcome = session_inference.swap_model(
                self.store, snapshot["session_id"], "claude-haiku-5-5",
                self.anthropic_key, base_url=self.base, root=self.root)
        self.assertEqual(outcome["status"], "failed_after_commit")
        self.assertEqual(session_inference.swap_resolve(
            self.store, snapshot["session_id"]), "completed")
        committed = self.store.get(snapshot["session_id"])
        self.assertEqual(committed["metadata"]["swap"]["status"], "completed")
        self.assertEqual(committed["model_epoch"], 1)
        # Idempotent: a resolved or absent record resolves to nothing.
        self.assertEqual(session_inference.swap_resolve(
            self.store, snapshot["session_id"]), "none")
        validate_snapshot(committed)


if __name__ == "__main__":
    unittest.main()
