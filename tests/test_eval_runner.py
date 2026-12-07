import json
import subprocess
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from harness_agent.plan import PLAN_REMINDER
from harness_runtime import eval_runner, providers, sandbox
from harness_state import InvalidSnapshot, NotFound

from test_providers import ProviderTestCase, StubProvider, sse


def _openai_event(output, *, usage=None, response_id="resp_1"):
    return {
        "type": "response.completed",
        "response": {
            "id": response_id,
            "status": "completed",
            "model": "gpt-6.1-sol",
            "output": output,
            "usage": usage or {
                "input_tokens": 1000,
                "output_tokens": 100,
                "input_tokens_details": {"cached_tokens": 500},
            },
        },
    }


def _openai_tool(name, call_id, arguments, *, usage=None, response_id="resp_tool"):
    return _openai_event(
        [{
            "type": "function_call",
            "call_id": call_id,
            "name": name,
            "arguments": json.dumps(arguments),
        }],
        usage=usage,
        response_id=response_id,
    )


def _openai_done(text="Fixed the issue.", *, usage=None, response_id="resp_done"):
    return _openai_event(
        [{
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text}],
        }],
        usage=usage,
        response_id=response_id,
    )


def _anthropic_done(text="Done.", *, usage=None):
    return json.dumps({
        "id": "msg_done",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "usage": usage or {
            "input_tokens": 400,
            "output_tokens": 80,
            "cache_read_input_tokens": 200,
            "cache_creation_input_tokens": 100,
        },
    }).encode("utf-8")


class ProfileOverrideAndManifestTests(unittest.TestCase):
    def test_setup_specs_match_evaluation_plan(self):
        s0_sol = eval_runner.setup_spec("gpt-6.1-sol", "S0")
        s1_sol = eval_runner.setup_spec("gpt-6.1-sol", "S1")
        s2_sol = eval_runner.setup_spec("gpt-6.1-sol", "S2")
        s3_sol = eval_runner.setup_spec("gpt-6.1-sol", "S3")
        self.assertEqual(
            {t["name"] for t in s0_sol["tools"]},
            {"list_files", "read_file", "edit_file", "write_file", "run_command"},
        )
        self.assertEqual([t["name"] for t in s1_sol["tools"]], ["run_command"])
        self.assertTrue(s0_sol["plan_enabled"])
        self.assertTrue(s1_sol["plan_enabled"])
        self.assertFalse(s2_sol["plan_enabled"])
        self.assertTrue(s3_sol["plan_enabled"])
        self.assertEqual(s0_sol["usable_window_tokens"], 256_000)
        self.assertEqual(s3_sol["usable_window_tokens"], 128_000)

        s0_haiku = eval_runner.setup_spec("claude-haiku-5-5", "S0")
        s3_haiku = eval_runner.setup_spec("claude-haiku-5-5", "S3")
        self.assertEqual(s0_haiku["usable_window_tokens"], 96_000)
        self.assertEqual(s3_haiku["usable_window_tokens"], 48_000)

    def test_profile_override_is_scoped_validated_and_thread_isolated(self):
        with self.assertRaises(NotFound):
            with providers.profile_override("unknown-model", plan_enabled=False):
                pass
        with self.assertRaises(InvalidSnapshot):
            with providers.profile_override("gpt-6.1-sol", plan_enabled="no"):
                pass
        with self.assertRaises(InvalidSnapshot):
            with providers.profile_override("claude-haiku-5-5", usable_window_tokens=96_001):
                pass
        with self.assertRaises(InvalidSnapshot):
            with providers.profile_override("claude-haiku-5-5", usable_window_tokens=0):
                pass

        observed = {}
        barrier = threading.Barrier(2)

        def worker(name, window, plan_flag):
            with providers.profile_override(
                "claude-haiku-5-5", plan_enabled=plan_flag, usable_window_tokens=window
            ):
                barrier.wait(timeout=5)
                prof = providers.profile("claude-haiku-5-5")
                observed[name] = (
                    prof["usable_window_tokens"],
                    prof["harness_configuration"]["context"]["window_tokens"],
                    prof["harness_configuration"]["plan"]["enabled"],
                )

        t1 = threading.Thread(target=worker, args=("a", 48_000, True))
        t2 = threading.Thread(target=worker, args=("b", 96_000, False))
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        self.assertEqual(observed["a"], (48_000, 48_000, True))
        self.assertEqual(observed["b"], (96_000, 96_000, False))
        # Global profile remains completely untouched.
        restored = providers.profile("claude-haiku-5-5")
        self.assertEqual(restored["usable_window_tokens"], 96_000)
        self.assertEqual(restored["harness_configuration"]["context"]["window_tokens"], 96_000)
        self.assertTrue(restored["harness_configuration"]["plan"]["enabled"])

    def test_dataset_manifest_covers_all_20_tasks_deterministically(self):
        first = eval_runner.dataset_manifest()
        second = eval_runner.dataset_manifest()
        self.assertEqual(first["task_count"], 20)
        self.assertEqual(first["dataset_sha256"], second["dataset_sha256"])
        subset = eval_runner.dataset_manifest(task_ids=["ascii-slug", "semver-ordering"])
        self.assertEqual(subset["task_count"], 2)
        self.assertEqual([t["id"] for t in subset["tasks"]], ["ascii-slug", "semver-ordering"])
        with self.assertRaises(eval_runner.EvalError):
            eval_runner.dataset_manifest(task_ids=["does-not-exist"])


class PricingAndStatisticsTests(unittest.TestCase):
    def test_turn_cost_handles_cache_and_repricing_tiers(self):
        # GPT-6.1 Sol below 272K: 500k input total, 400k cached -> wait, >272k reprices!
        # First test below 272K: 100,000 input (80,000 cached, 20,000 uncached) + 10,000 output.
        cost_normal = eval_runner.turn_cost_usd(
            "gpt-6.1-sol",
            {"input_tokens": 100_000, "cached_input_tokens": 80_000, "output_tokens": 10_000},
        )
        # uncached: 0.02M * $2 = $0.04; cached: 0.08M * $0.10 = $0.008; out: 0.01M * $10 = $0.10 -> $0.148
        self.assertAlmostEqual(cost_normal, 0.148, places=6)

        # GPT-6.1 Sol above 272K (300,000 total: 200,000 cached, 100,000 uncached, 10,000 output):
        # 2x input/cache, 1.5x output.
        cost_repriced = eval_runner.turn_cost_usd(
            "gpt-6.1-sol",
            {"input_tokens": 300_000, "cached_input_tokens": 200_000, "output_tokens": 10_000},
        )
        # uncached: 0.1M * $4 = $0.40; cached: 0.2M * $0.20 = $0.04; out: 0.01M * $15 = $0.15 -> $0.59
        self.assertAlmostEqual(cost_repriced, 0.59, places=6)

        # Claude Haiku 5.5 below 100K: 20k uncached + 50k cached + 10k cache_write + 10k output.
        haiku_normal = eval_runner.turn_cost_usd(
            "claude-haiku-5-5",
            {
                "input_tokens": 20_000,
                "cached_input_tokens": 50_000,
                "cache_write_tokens": 10_000,
                "output_tokens": 10_000,
            },
        )
        # 0.02*0.10 + 0.05*0.01 + 0.01*0.125 + 0.01*0.50 = 0.002 + 0.0005 + 0.00125 + 0.005 = 0.00875
        self.assertAlmostEqual(haiku_normal, 0.00875, places=6)

        # Claude Haiku 5.5 above 100K (60k + 50k = 110k prompt): 5x all rates.
        haiku_repriced = eval_runner.turn_cost_usd(
            "claude-haiku-5-5",
            {
                "input_tokens": 60_000,
                "cached_input_tokens": 50_000,
                "cache_write_tokens": 0,
                "output_tokens": 10_000,
            },
        )
        # 5 * (0.06*0.10 + 0.05*0.01 + 0.01*0.50) = 5 * (0.006 + 0.0005 + 0.005) = 0.0575
        self.assertAlmostEqual(haiku_repriced, 0.0575, places=6)

    def test_mcnemar_bh_and_decision_rule(self):
        self.assertEqual(eval_runner.mcnemar_exact_p(0, 0), 1.0)
        self.assertAlmostEqual(eval_runner.mcnemar_exact_p(10, 0), 2.0 / 1024.0, places=8)
        self.assertEqual(eval_runner.mcnemar_exact_p(3, 9), eval_runner.mcnemar_exact_p(9, 3))

        bh = eval_runner.benjamini_hochberg([0.01, 0.04, 0.20])
        self.assertAlmostEqual(bh[0], 0.03, places=6)
        self.assertAlmostEqual(bh[1], 0.06, places=6)
        self.assertAlmostEqual(bh[2], 0.20, places=6)

        # Build 20 paired tasks comparing S1 (cheaper, equal pass), S2 (cheaper, 10 pts worse),
        # and S3 (pricier, significantly better: 10 discordant wins) against S0.
        records = []
        for idx in range(20):
            tid = "task-%02d" % idx
            s0_pass = idx < 10  # 50%
            records.append({"task_id": tid, "model": "claude-haiku-5-5", "setup": "S0",
                            "passed": s0_pass, "edited": True, "cost_usd": 0.20, "turns": 5})
            # S1: same 50% pass rate, cheaper ($0.10) -> S1 wins (within 2-point margin).
            records.append({"task_id": tid, "model": "claude-haiku-5-5", "setup": "S1",
                            "passed": s0_pass, "edited": True, "cost_usd": 0.10, "turns": 4})
            # S2: 40% pass rate (10 pts lower, p not sig), cheaper ($0.10) -> S0 wins (>2-point drop).
            records.append({"task_id": tid, "model": "claude-haiku-5-5", "setup": "S2",
                            "passed": idx < 8, "edited": True, "cost_usd": 0.10, "turns": 4})
            # S3: 100% pass rate (10-0 discordant -> p_exact ~ 0.00195, BH < 0.05), pricier ($0.50, over cap).
            records.append({"task_id": tid, "model": "claude-haiku-5-5", "setup": "S3",
                            "passed": True, "edited": True, "cost_usd": 0.50, "turns": 6})

        report = eval_runner.analyze_results(records, resamples=400, seed=42)
        haiku = report["models"]["claude-haiku-5-5"]
        self.assertFalse(haiku["setups"]["S0"]["exceeds_pilot_cost_cap"])
        self.assertTrue(haiku["setups"]["S3"]["exceeds_pilot_cost_cap"])

        by_treatment = {c["treatment"]: c for c in haiku["comparisons"]}
        self.assertEqual(by_treatment["S1"]["winner"], "S1")
        self.assertEqual(by_treatment["S2"]["winner"], "S0")
        self.assertEqual(by_treatment["S3"]["winner"], "S3")
        self.assertLess(by_treatment["S3"]["p_adjusted"], 0.05)

        summary = eval_runner.format_summary(report)
        self.assertIn("Model: claude-haiku-5-5", summary)
        self.assertIn("OVER PILOT COST CAP", summary)


class EvalRunnerEndToEndTests(ProviderTestCase):
    def _serve_openai_turns(self, *events, count_tokens=120):
        queue = list(events)
        self.route(
            "/v1/responses/input_tokens",
            200,
            json.dumps({"input_tokens": count_tokens}).encode("utf-8"),
        )
        StubProvider.routes["/v1/responses"] = lambda: (
            200,
            "text/event-stream",
            sse(queue.pop(0) if len(queue) > 1 else queue[0]),
        )

    def _ascii_slug_dir(self):
        return eval_runner.default_tasks_root() / "ascii-slug"

    def _stub_grader_checks_marker(self, marker):
        def _grade(manifest, grading_dir):
            # Confirm hidden checks were overlaid ONLY during grading.
            hidden_files = list((grading_dir / "Tests").rglob("*Hidden*.swift"))
            if not hidden_files:
                return False, "hidden checks missing during grading"
            source = (grading_dir / "Sources" / "SlugKit" / "Slug.swift").read_text(
                encoding="utf-8"
            )
            return (marker in source), "checked marker"
        return _grade

    def test_s0_end_to_end_isolates_hidden_checks_edits_and_grades(self):
        task_dir = self._ascii_slug_dir()
        original = (task_dir / "repo" / "Sources" / "SlugKit" / "Slug.swift").read_text(
            encoding="utf-8"
        )
        self._serve_openai_turns(
            _openai_tool("list_files", "call_list", {"path": "."}),
            _openai_tool(
                "edit_file",
                "call_edit",
                {
                    "path": "Sources/SlugKit/Slug.swift",
                    "old": original[:40],
                    "new": "// eval-fixed-marker\n" + original[:40],
                },
            ),
            _openai_done("Applied fix."),
        )

        record = eval_runner.run_task(
            task_dir,
            "gpt-6.1-sol",
            "S0",
            self.openai_key,
            base_url=self.base,
            credential_root=self.root,
            grader=self._stub_grader_checks_marker("// eval-fixed-marker"),
        )
        self.assertTrue(record["passed"], record)
        self.assertTrue(record["edited"])
        self.assertEqual(record["changed_files"], ["Sources/SlugKit/Slug.swift"])
        self.assertEqual(record["turns"], 3)
        self.assertEqual(record["tool_calls"], 2)
        self.assertEqual(record["stop_reason"], "inference_completed")
        self.assertGreater(record["cost_usd"], 0.0)

        # Inspect wire request: S0 includes structured tools + update_plan + PLAN_REMINDER,
        # and the list_files tool output returned to the model never exposed hidden checks.
        response_calls = [
            json.loads(body.decode("utf-8"))
            for method, path, _headers, body in StubProvider.calls
            if method == "POST" and path == "/v1/responses"
        ]
        tool_names = {tool["name"] for tool in response_calls[0]["tools"]}
        self.assertIn("read_file", tool_names)
        self.assertIn("edit_file", tool_names)
        self.assertIn("run_command", tool_names)
        self.assertIn("update_plan", tool_names)
        self.assertIn(PLAN_REMINDER, response_calls[0]["instructions"])
        second_wire = json.dumps(response_calls[1])
        self.assertNotIn("Hidden", second_wire)
        # Source task repository in the project checkout stays untouched.
        after = (task_dir / "repo" / "Sources" / "SlugKit" / "Slug.swift").read_text(
            encoding="utf-8"
        )
        self.assertEqual(after, original)

    def test_s1_sends_shell_only_and_s2_disables_plan(self):
        task_dir = self._ascii_slug_dir()
        # S1: only run_command (+ update_plan because plan is ON).
        StubProvider.calls.clear()
        self._serve_openai_turns(_openai_done("No edit."))
        s1_record = eval_runner.run_task(
            task_dir,
            "gpt-6.1-sol",
            "S1",
            self.openai_key,
            base_url=self.base,
            credential_root=self.root,
            grader=self._stub_grader_checks_marker("// eval-fixed-marker"),
        )
        self.assertFalse(s1_record["passed"])
        self.assertFalse(s1_record["edited"])
        s1_req = next(
            json.loads(body.decode("utf-8"))
            for method, path, _h, body in StubProvider.calls
            if method == "POST" and path == "/v1/responses"
        )
        self.assertEqual({t["name"] for t in s1_req["tools"]}, {"run_command", "update_plan"})

        # S2: structured tools + run_command, NO update_plan and NO PLAN_REMINDER.
        StubProvider.calls.clear()
        self._serve_openai_turns(_openai_done("No edit."))
        eval_runner.run_task(
            task_dir,
            "gpt-6.1-sol",
            "S2",
            self.openai_key,
            base_url=self.base,
            credential_root=self.root,
            grader=self._stub_grader_checks_marker("// eval-fixed-marker"),
        )
        s2_req = next(
            json.loads(body.decode("utf-8"))
            for method, path, _h, body in StubProvider.calls
            if method == "POST" and path == "/v1/responses"
        )
        self.assertNotIn("update_plan", {t["name"] for t in s2_req["tools"]})
        self.assertNotIn(PLAN_REMINDER, s2_req["instructions"])

    @unittest.skipUnless(sandbox.capability()["available"], "Host sandbox unavailable")
    def test_s1_shell_tool_can_edit_inside_sandbox(self):
        task_dir = self._ascii_slug_dir()
        self._serve_openai_turns(
            _openai_tool(
                "run_command",
                "call_sh",
                {
                    "argv": [
                        "/bin/sh",
                        "-c",
                        "printf '\\n// shell-fixed-marker\\n' >> Sources/SlugKit/Slug.swift",
                    ]
                },
            ),
            _openai_done("Edited via shell."),
        )
        record = eval_runner.run_task(
            task_dir,
            "gpt-6.1-sol",
            "S1",
            self.openai_key,
            base_url=self.base,
            credential_root=self.root,
            grader=self._stub_grader_checks_marker("// shell-fixed-marker"),
        )
        self.assertTrue(record["passed"], record)
        self.assertTrue(record["edited"])

    def test_s3_enforces_halved_context_window_on_haiku(self):
        task_dir = self._ascii_slug_dir()
        # 50,000 tokens fits S0 (96K) but exceeds S3 (48K) before dispatch.
        self.route("/v1/messages/count_tokens", 200, b'{"input_tokens": 50000}')
        self.route("/v1/messages", 200, _anthropic_done())

        s0_rec = eval_runner.run_task(
            task_dir,
            "claude-haiku-5-5",
            "S0",
            self.anthropic_key,
            base_url=self.base,
            credential_root=self.root,
            grader=lambda _m, _d: (True, "ok"),
        )
        self.assertEqual(s0_rec["stop_reason"], "inference_completed")
        self.assertEqual(s0_rec["turns"], 1)

        s3_rec = eval_runner.run_task(
            task_dir,
            "claude-haiku-5-5",
            "S3",
            self.anthropic_key,
            base_url=self.base,
            credential_root=self.root,
            grader=lambda _m, _d: (False, "no edits"),
        )
        self.assertEqual(s3_rec["turns"], 0)
        self.assertIn(s3_rec["stop_reason"], ("context_window", "context_not_representable"))

    def test_suite_resume_budget_cap_and_cli(self):
        tasks = [
            eval_runner.default_tasks_root() / "ascii-slug",
            eval_runner.default_tasks_root() / "semver-ordering",
        ]
        output_file = self.root / "results.jsonl"
        self._serve_openai_turns(_openai_done("Done."))

        first = eval_runner.run_suite(
            tasks,
            [("gpt-6.1-sol", self.openai_key)],
            ["S0"],
            output_path=output_file,
            resume=True,
            base_url=self.base,
            credential_root=self.root,
            grader=lambda _m, _d: (True, "ok"),
        )
        self.assertEqual(first["executed"], 2)
        self.assertEqual(first["skipped"], 0)
        self.assertEqual(len(eval_runner.load_jsonl(output_file)), 2)

        # Resume skips already completed entries with zero new executions.
        second = eval_runner.run_suite(
            tasks,
            [("gpt-6.1-sol", self.openai_key)],
            ["S0"],
            output_path=output_file,
            resume=True,
            base_url=self.base,
            credential_root=self.root,
            grader=lambda _m, _d: (True, "ok"),
        )
        self.assertEqual(second["executed"], 0)
        self.assertEqual(second["skipped"], 2)

        # Budget cap stops before launching a second task once spend exceeds cap.
        capped_file = self.root / "capped.jsonl"
        capped = eval_runner.run_suite(
            tasks,
            [("gpt-6.1-sol", self.openai_key)],
            ["S0"],
            output_path=capped_file,
            resume=False,
            max_cost_usd=0.0001,
            base_url=self.base,
            credential_root=self.root,
            grader=lambda _m, _d: (True, "ok"),
        )
        self.assertEqual(capped["executed"], 1)
        self.assertEqual(capped["stopped_reason"], "budget_cap")

        # Exercise evals/macos-native/run.py --dry-run and --analyze.
        runner_script = Path(__file__).resolve().parent.parent / "evals" / "macos-native" / "run.py"
        dry = subprocess.run(
            [sys.executable, str(runner_script), "--dry-run", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        dry_data = json.loads(dry.stdout)
        self.assertTrue(dry_data["dry_run"])
        self.assertEqual(dry_data["dataset"]["task_count"], 20)

        analyzed = subprocess.run(
            [sys.executable, str(runner_script), "--analyze", str(output_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(analyzed.returncode, 0, analyzed.stderr)
        self.assertIn("Model: gpt-6.1-sol", analyzed.stdout)
        self.assertIn("2/2 passed", analyzed.stdout)


if __name__ == "__main__":
    unittest.main()
