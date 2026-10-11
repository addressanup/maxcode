import hashlib
import json
import unittest

from harness_agent.plan import MAX_CONTENT_CHARS, MAX_STEPS, PLAN_REMINDER, plan_digest, render_plan, validate_plan
from harness_state import InvalidSnapshot


PLAN = [
    {"content": "Reproduce the failing test", "status": "completed"},
    {"content": "Fix the parser in foo.py", "status": "in_progress"},
    {"content": "Run the focused tests", "status": "pending"},
]


class WorkingPlanTests(unittest.TestCase):
    def test_valid_plans_are_copied_without_repair(self):
        copied = validate_plan(PLAN)
        self.assertEqual(copied, PLAN)
        self.assertIsNot(copied, PLAN)
        copied[0]["status"] = "pending"
        self.assertEqual(PLAN[0]["status"], "completed")
        boundary = [{"content": "x" * MAX_CONTENT_CHARS, "status": "pending"}] * MAX_STEPS
        self.assertEqual(len(validate_plan(boundary)), MAX_STEPS)
        for steps in ([{"content": "Résumé café step", "status": "completed"}],
                      [{"content": "One", "status": "pending"}, {"content": "One", "status": "pending"}]):
            with self.subTest(steps=steps):
                self.assertEqual(validate_plan(steps), steps)

    def test_invalid_plans_fail(self):
        step = PLAN[0]
        invalid = [
            None, {}, [], "plan", [None], [[]], [dict(step, extra=1)], [{"content": "x"}],
            [{"status": "pending"}], [{"content": "", "status": "pending"}],
            [{"content": " padded", "status": "pending"}], [{"content": "padded\t", "status": "pending"}],
            [{"content": "two\nlines", "status": "pending"}], [{"content": "nul\x00", "status": "pending"}],
            [{"content": "\ud800", "status": "pending"}], [{"content": 1, "status": "pending"}],
            [{"content": "x" * (MAX_CONTENT_CHARS + 1), "status": "pending"}],
            [{"content": "x", "status": "done"}], [{"content": "x", "status": None}],
            [{"content": "x", "status": ["pending"]}], [step] * (MAX_STEPS + 1),
            [{"content": "a", "status": "in_progress"}, {"content": "b", "status": "in_progress"}],
        ]
        for steps in invalid:
            with self.subTest(steps=steps), self.assertRaises(InvalidSnapshot):
                validate_plan(steps)

    def test_digest_covers_canonical_content(self):
        expected = hashlib.sha256(json.dumps(PLAN, ensure_ascii=False, sort_keys=True,
                                             separators=(",", ":")).encode("utf-8")).hexdigest()
        self.assertEqual(plan_digest(PLAN), expected)
        reordered = [{"status": item["status"], "content": item["content"]} for item in PLAN]
        self.assertEqual(plan_digest(reordered), expected)
        changed = [dict(PLAN[0], status="pending")] + PLAN[1:]
        self.assertNotEqual(plan_digest(changed), expected)
        with self.assertRaises(InvalidSnapshot):
            plan_digest([])

    def test_reference_texts(self):
        self.assertEqual(render_plan(PLAN), "\n".join([
            "Current plan (update it with the plan tool as you work; keep at most one step in progress, "
            "and mark a step completed as soon as it is done):",
            "1. [completed] Reproduce the failing test",
            "2. [in_progress] Fix the parser in foo.py",
            "3. [pending] Run the focused tests",
        ]))
        self.assertIn("call the plan tool", PLAN_REMINDER)
        with self.assertRaises(InvalidSnapshot):
            render_plan([{"content": "x", "status": "skipped"}])


if __name__ == "__main__":
    unittest.main()
