import unittest

from harness_agent.repetition import STOP_REASON, repetition_decision, repetition_notice
from harness_state import InvalidSnapshot


DIGEST_A = "a" * 64
DIGEST_B = "b" * 64


def proposal(outcome, digest=DIGEST_A, tool="bash"):
    return {"tool": tool, "arguments_sha256": digest, "outcome": outcome}


def replay(entries, notice_after=5, stop_after_failures=8):
    """Decide after each recorded proposal, as a restarted loop would."""
    return [repetition_decision(entries[:index], notice_after, stop_after_failures)
            for index in range(1, len(entries) + 1)]


def actions(decisions):
    return [decision["action"] for decision in decisions]


class RepetitionDecisionTests(unittest.TestCase):
    def test_identical_successes_get_one_repeating_notice(self):
        decisions = replay([proposal("succeeded")] * 9)
        self.assertEqual(actions(decisions), ["continue"] * 4 + ["notice"] + ["continue"] * 4)
        self.assertEqual(decisions[4], {"action": "notice", "notice": "repeating", "reason": None,
                                        "streak": 5, "failures": 0})

    def test_identical_failures_get_a_failing_notice_then_stop(self):
        decisions = replay([proposal("failed")] * 8)
        self.assertEqual(actions(decisions), ["continue"] * 4 + ["notice"] + ["continue"] * 2 + ["stop"])
        self.assertEqual(decisions[4]["notice"], "failing")
        self.assertEqual(decisions[7], {"action": "stop", "notice": None, "reason": STOP_REASON,
                                        "streak": 8, "failures": 8})

    def test_denied_and_unknown_outcomes_are_not_failures(self):
        for outcome in ("denied", "unknown"):
            with self.subTest(outcome=outcome):
                decisions = replay([proposal(outcome)] * 12)
                self.assertNotIn("stop", actions(decisions))
                self.assertEqual(decisions[4]["notice"], "repeating")
                entries = [proposal("failed")] * 7 + [proposal(outcome)] + [proposal("failed")] * 7
                decisions = replay(entries)
                self.assertNotIn("stop", actions(decisions))
                self.assertEqual(actions(decisions).count("notice"), 1)
                self.assertEqual(decisions[-1]["streak"], 15)
                self.assertEqual(decisions[-1]["failures"], 7)

    def test_changed_arguments_or_tool_end_the_streak(self):
        alternating = [proposal("failed", DIGEST_A if index % 2 else DIGEST_B) for index in range(12)]
        self.assertEqual(set(actions(replay(alternating))), {"continue"})
        tools = [proposal("failed", tool="bash" if index % 2 else "read_file") for index in range(12)]
        self.assertEqual(set(actions(replay(tools))), {"continue"})
        entries = [proposal("failed")] * 7 + [proposal("failed", DIGEST_B)]
        self.assertEqual(repetition_decision(entries, 5, 8)["streak"], 1)

    def test_failures_after_mixed_outcomes_stop_once_trailing_failures_reach_threshold(self):
        decisions = replay([proposal("succeeded")] * 5 + [proposal("failed")] * 8)
        self.assertEqual(actions(decisions), ["continue"] * 4 + ["notice"] + ["continue"] * 7 + ["stop"])
        self.assertEqual(decisions[4]["notice"], "repeating")
        self.assertEqual(decisions[-1]["streak"], 13)

    def test_invalid_inputs_fail(self):
        good = [proposal("failed")]
        for notice_after, stop_after in ((1, 8), (5, 5), (5, 4), (True, 8), (5.0, 8), (5, None)):
            with self.subTest(notice_after=notice_after, stop_after=stop_after), self.assertRaises(InvalidSnapshot):
                repetition_decision(good, notice_after, stop_after)
        invalid = [
            None, [], {}, [None], [dict(proposal("failed"), extra=1)], [{"tool": "bash", "outcome": "failed"}],
            [proposal("failed", tool="bad tool")], [proposal("failed", tool="")],
            [proposal("failed", digest="A" * 64)], [proposal("failed", digest="a" * 63)],
            [proposal("failed", digest=None)], [proposal("rejected")], [proposal(None)],
        ]
        for history in invalid:
            with self.subTest(history=history), self.assertRaises(InvalidSnapshot):
                repetition_decision(history, 5, 8)


class RepetitionNoticeTests(unittest.TestCase):
    def test_reference_notice_texts(self):
        failing = repetition_decision([proposal("failed")] * 5, 5, 8)
        self.assertEqual(
            repetition_notice("bash", failing),
            "You have called `bash` with the same arguments 5 times and it keeps failing. Repeating it "
            "will not work. Read the actual error, then try a different command, inspect more context, "
            "or reconsider your plan.")
        repeating = repetition_decision([proposal("succeeded")] * 5, 5, 8)
        self.assertEqual(
            repetition_notice("read_file", repeating),
            "You have called `read_file` with the same arguments 5 times. You already have this result. "
            "Move on to the next concrete step instead of repeating it.")

    def test_notice_requires_a_notice_decision(self):
        continuing = repetition_decision([proposal("failed")], 5, 8)
        stopping = repetition_decision([proposal("failed")] * 8, 5, 8)
        notice = repetition_decision([proposal("failed")] * 5, 5, 8)
        for tool, decision in (("bash", continuing), ("bash", stopping), ("bad tool", notice),
                               ("bash", dict(notice, notice="other")), ("bash", dict(notice, streak=1)),
                               ("bash", None)):
            with self.subTest(tool=tool, decision=decision), self.assertRaises(InvalidSnapshot):
                repetition_notice(tool, decision)


if __name__ == "__main__":
    unittest.main()
