import copy
import unittest

from harness_agent import TEMPLATE_REVISION
from harness_agent.context import BLOCKED_REASON, elision_stub, reduce_context, validate_context_policy
from harness_state import InvalidSnapshot
from harness_state.validation import canonical_json


POLICY = {"window_tokens": 1000, "soft_permille": 600, "hard_permille": 850, "recent_permille": 300,
          "recent_turns": 2, "bulky_tokens": 50, "summary_tokens": 100}


def fixed(item_id, tokens):
    return {"id": item_id, "kind": "fixed", "tokens": tokens}


def message(item_id, turn, tokens, **extra):
    return dict({"id": item_id, "kind": "message", "turn": turn, "tokens": tokens}, **extra)


def result(item_id, turn, tokens, state="succeeded", stub_tokens=10, **extra):
    item = {"id": item_id, "kind": "tool_result", "turn": turn, "tokens": tokens, "state": state}
    if stub_tokens is not None:
        item["stub_tokens"] = stub_tokens
    return dict(item, **extra)


def policy(**changes):
    return dict(POLICY, **changes)


def history(r1_tokens=200):
    """Turns 1-2 fall outside the recent window; turns 3-5 fit its 300-token budget."""
    return [
        fixed("system", 100),
        message("m1", 1, 20), result("r1", 1, r1_tokens),
        message("m2", 2, 20), result("r2", 2, 150, state="failed", stub_tokens=15),
        message("m3", 3, 20), result("r3", 3, 40),
        message("m4", 4, 20), result("r4", 4, 30),
        message("m5", 5, 20), result("r5", 5, 30),
    ]


class ContextPolicyTests(unittest.TestCase):
    def test_valid_policy_is_copied(self):
        value = dict(POLICY)
        copied = validate_context_policy(value)
        self.assertEqual(copied, POLICY)
        copied["window_tokens"] = 1
        self.assertEqual(value["window_tokens"], 1000)
        self.assertEqual(validate_context_policy(policy(recent_permille=0))["recent_permille"], 0)

    def test_invalid_policies_fail(self):
        invalid = [None, [], {}, dict(POLICY, extra=1), {k: v for k, v in POLICY.items() if k != "recent_turns"}]
        for key in POLICY:
            invalid.extend(policy(**{key: value}) for value in (None, True, 1.0, "1", -1, 2**53))
        invalid.extend([
            policy(window_tokens=0), policy(bulky_tokens=0), policy(summary_tokens=0),
            policy(soft_permille=850), policy(hard_permille=1001), policy(recent_permille=600),
            policy(recent_turns=1), policy(summary_tokens=600),
        ])
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(InvalidSnapshot):
                validate_context_policy(value)


class ContextItemValidationTests(unittest.TestCase):
    def test_invalid_items_fail(self):
        invalid = [
            None, {}, [None], [{"id": "x", "kind": "other", "tokens": 1}], [{"id": "x", "kind": [], "tokens": 1}],
            [{"id": "x", "kind": "fixed"}], [dict(fixed("x", 1), turn=1)],
            [message("x", 1, 1, state="succeeded")], [message("x", 1, 1, elided=True)],
            [message("x", 1, 1, stub_tokens=1)], [result("x", 1, 1, pinned=None)],
            [{"id": "x", "kind": "tool_result", "turn": 1, "tokens": 1}],
            [fixed("bad id", 1)], [fixed("", 1)], [fixed("-x", 1)], [fixed("x" * 257, 1)],
            [fixed("x", 1), fixed("x", 1)], [fixed("x", -1)], [fixed("x", True)], [fixed("x", 1.0)],
            [message("x", -1, 1)], [message("x", None, 1)], [message("a", 2, 1), message("b", 1, 1)],
            [result("x", 1, 1, state="finished")], [result("x", 1, 1, state=["succeeded"])],
            [result("x", 1, 1, stub_tokens=-1)], [result("x", 1, 1, stub_tokens=None, elided=True)],
            [result("x", 1, 100, state="running", elided=True)],
            [result("x", 1, 100, elided=True, pinned=True)], [result("x", 1, 100, elided=1)],
            [{"id": "s", "kind": "summary", "tokens": 1}, {"id": "t", "kind": "summary", "tokens": 1}],
        ]
        for items in invalid:
            with self.subTest(items=items), self.assertRaises(InvalidSnapshot):
                reduce_context(POLICY, items)

    def test_input_is_not_mutated_and_result_is_canonical_json(self):
        items = history()
        before = copy.deepcopy(items)
        reduction = reduce_context(POLICY, items)
        self.assertEqual(items, before)
        canonical_json(reduction)


class ElisionTests(unittest.TestCase):
    def test_below_soft_limit_is_unchanged(self):
        reduction = reduce_context(POLICY, history(r1_tokens=149))
        self.assertEqual(reduction["outcome"], "unchanged")
        self.assertEqual(reduction["total_tokens"], 599)
        self.assertEqual(reduction["projected_tokens"], 599)
        self.assertEqual(reduction["elided"], [])
        self.assertEqual(reduction["recent_turns"], [3, 4, 5])

    def test_soft_limit_elides_every_bulky_completed_middle_result(self):
        for r1_tokens in (150, 200):
            with self.subTest(r1_tokens=r1_tokens):
                reduction = reduce_context(POLICY, history(r1_tokens))
                saved = r1_tokens - 10 + 150 - 15
                self.assertEqual(reduction["outcome"], "elided")
                self.assertIsNone(reduction["reason"])
                self.assertEqual(reduction["elided"], ["r1", "r2"])
                self.assertEqual(reduction["newly_elided"], ["r1", "r2"])
                self.assertEqual(reduction["newly_elided_tokens"], saved)
                self.assertEqual(reduction["projected_tokens"], reduction["total_tokens"] - saved)
                self.assertEqual(reduction["distill"], [])

    def test_ineligible_results_and_protected_items_stay_verbatim(self):
        items = [
            fixed("system", 300), message("m1", 1, 200),
            result("running", 1, 100, state="running"), result("unknown", 1, 100, state="unknown"),
            result("cancelled", 1, 100, state="cancelled"), result("nostub", 1, 100, stub_tokens=None),
            result("pinned", 1, 100, pinned=True), result("bigstub", 1, 100, stub_tokens=100),
            result("small", 1, 49), result("eligible", 1, 50),
            message("m2", 2, 10), result("recent", 2, 200), message("m3", 3, 10),
        ]
        reduction = reduce_context(POLICY, items)
        self.assertEqual(reduction["recent_turns"], [2, 3])
        self.assertEqual(reduction["newly_elided"], ["eligible"])

    def test_recent_window_keeps_floor_then_contiguous_budget(self):
        sizes = {1: 10, 2: 500, 3: 10, 4: 10, 5: 10}
        items = [fixed("system", 100)] + [message("m%d" % turn, turn, size) for turn, size in sizes.items()]
        self.assertEqual(reduce_context(POLICY, items)["recent_turns"], [3, 4, 5])
        items = [message("m1", 1, 10), message("m2", 2, 400), message("m3", 3, 400)]
        self.assertEqual(reduce_context(POLICY, items)["recent_turns"], [2, 3])
        self.assertEqual(reduce_context(POLICY, [fixed("system", 10)])["recent_turns"], [])

    def test_earlier_elision_stays_in_effect_below_the_soft_limit(self):
        items = [fixed("system", 100), message("m1", 1, 20), result("r1", 1, 200, elided=True),
                 message("m2", 2, 20), message("m3", 3, 20)]
        reduction = reduce_context(POLICY, items)
        self.assertEqual(reduction["outcome"], "unchanged")
        self.assertEqual(reduction["total_tokens"], 170)
        self.assertEqual(reduction["elided"], ["r1"])
        self.assertEqual(reduction["newly_elided"], [])


class DistillationTests(unittest.TestCase):
    def messages(self, *sizes, start=1):
        return [message("m%d" % turn, turn, size) for turn, size in enumerate(sizes, start)]

    def test_hard_limit_distills_fewest_oldest_turns_to_reach_soft_limit(self):
        items = [fixed("system", 100)] + self.messages(300, 300, 120, 100, 50, 50)
        reduction = reduce_context(POLICY, items)
        self.assertEqual(reduction["recent_turns"], [4, 5, 6])
        self.assertEqual(reduction["outcome"], "distill")
        self.assertEqual(reduction["distill_turns"], [1, 2])
        self.assertEqual(reduction["distill"], ["m1", "m2"])
        self.assertEqual(reduction["projected_tokens"], 520)

    def test_previous_summary_is_replaced_in_the_estimate(self):
        items = [fixed("system", 100), {"id": "summary", "kind": "summary", "tokens": 80}]
        reduction = reduce_context(POLICY, items + self.messages(300, 300, 100, 50, 50))
        self.assertEqual(reduction["total_tokens"], 980)
        self.assertEqual(reduction["distill_turns"], [1, 2])
        self.assertEqual(reduction["projected_tokens"], 400)

    def test_pinned_turns_are_skipped(self):
        items = [fixed("system", 100), message("m1", 1, 300, pinned=True)] + self.messages(300, 100, 50, 50, start=2)
        reduction = reduce_context(POLICY, items)
        self.assertEqual(reduction["distill_turns"], [2])
        self.assertEqual(reduction["projected_tokens"], 700)

    def test_unreachable_target_distills_every_middle_turn(self):
        items = [fixed("system", 500)] + self.messages(200, 150, 10, 10)
        reduction = reduce_context(policy(recent_permille=0), items)
        self.assertEqual(reduction["outcome"], "distill")
        self.assertEqual(reduction["distill_turns"], [1, 2])
        self.assertEqual(reduction["projected_tokens"], 620)

    def test_distillation_that_cannot_shrink_is_skipped(self):
        items = [fixed("system", 830)] + self.messages(20, 10, 10)
        reduction = reduce_context(policy(recent_permille=0), items)
        self.assertEqual(reduction["outcome"], "unchanged")
        self.assertEqual(reduction["distill"], [])
        self.assertEqual(reduction["projected_tokens"], 870)

    def test_elision_then_distillation_covers_whole_turns(self):
        items = [fixed("system", 100), message("m1", 1, 300), result("r1", 1, 200),
                 message("m2", 2, 400), message("m3", 3, 20), message("m4", 4, 20)]
        reduction = reduce_context(POLICY, items)
        self.assertEqual(reduction["total_tokens"], 1040)
        self.assertEqual(reduction["outcome"], "distill")
        self.assertEqual(reduction["newly_elided"], ["r1"])
        self.assertEqual(reduction["distill"], ["m1", "r1", "m2"])
        self.assertEqual(reduction["projected_tokens"], 240)

    def test_projection_that_cannot_fit_is_blocked(self):
        cases = [
            ([fixed("system", 950)] + self.messages(40, 40), POLICY, 1030),
            ([fixed("system", 990)] + self.messages(100, 5, 5), policy(recent_permille=0), 1100),
        ]
        for items, value, projected in cases:
            with self.subTest(projected=projected):
                reduction = reduce_context(value, items)
                self.assertEqual(reduction["outcome"], "blocked")
                self.assertEqual(reduction["reason"], BLOCKED_REASON)
                self.assertEqual(reduction["projected_tokens"], projected)


class ElisionStubTests(unittest.TestCase):
    def test_reference_stub_text(self):
        self.assertEqual(TEMPLATE_REVISION, 1)
        self.assertEqual(
            elision_stub("op-1", "read_file", "succeeded", "a\nb\nc\n", "blob-7", 20),
            "[tool output elided: operation op-1 (read_file, succeeded), 3 lines / 6 chars; "
            "source retained as blob-7. Re-read or re-run it if you need the content again.]")

    def test_failed_stub_keeps_a_bounded_error_tail(self):
        head = ("[tool output elided: operation op-2 (bash, failed), %d lines / %d chars; source retained "
                "as blob-8. Re-read or re-run it if you need the content again.]")
        body = "first line\nsecond line\nthird line\nValueError: boom\n"
        cases = [
            (body, 100, "\nLast error output:\nfirst line\nsecond line\nthird line\nValueError: boom"),
            (body, 20, "\nLast error output:\n...ValueError: boom"),
            ("x" * 50, 10, "\nLast error output:\n..." + "x" * 10),
            ("", 10, ""),
            (" \n", 10, ""),
        ]
        for text, limit, suffix in cases:
            with self.subTest(text=text, limit=limit):
                expected = head % (len(text.splitlines()), len(text)) + suffix
                self.assertEqual(elision_stub("op-2", "bash", "failed", text, "blob-8", limit), expected)

    def test_invalid_stub_inputs_fail(self):
        valid = ["op-1", "read_file", "succeeded", "body", "blob-7", 20]
        replacements = [(0, "op 1"), (1, ""), (4, None), (2, "running"), (2, "unknown"),
                        (3, b"body"), (3, None), (5, 0), (5, True), (5, 1.0)]
        for index, value in replacements:
            arguments = list(valid)
            arguments[index] = value
            with self.subTest(arguments=arguments), self.assertRaises(InvalidSnapshot):
                elision_stub(*arguments)


if __name__ == "__main__":
    unittest.main()
