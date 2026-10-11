"""Repeated-proposal control for the future execution loop.

The decision depends only on the recorded proposal history, so a restarted
loop reaches the same result by replaying it. Callers record rejected
proposals as failed; denied and unknown outcomes never count as failures.
"""

import re

from harness_state import InvalidSnapshot

from .checks import is_count, is_id

OUTCOMES = ("succeeded", "failed", "denied", "unknown")
STOP_REASON = "repeated_failing_proposal"
_SHA256 = re.compile(r"[a-f0-9]{64}")


def repetition_decision(history, notice_after, stop_after_failures):
    """Decide whether the latest recorded proposal needs a notice or a stop."""
    if not (is_count(notice_after, 2) and is_count(stop_after_failures)
            and notice_after < stop_after_failures):
        raise InvalidSnapshot("Repetition thresholds require 2 <= notice_after < stop_after_failures")
    if type(history) is not list or not history:
        raise InvalidSnapshot("Proposal history must be a nonempty list")
    for entry in history:
        if (type(entry) is not dict or set(entry) != {"tool", "arguments_sha256", "outcome"}
                or not is_id(entry["tool"]) or type(entry["arguments_sha256"]) is not str
                or _SHA256.fullmatch(entry["arguments_sha256"]) is None
                or entry["outcome"] not in OUTCOMES):
            raise InvalidSnapshot("Each proposal needs a tool ID, argument SHA-256 and known outcome")
    key = (history[-1]["tool"], history[-1]["arguments_sha256"])
    streak = failures = 0
    for entry in reversed(history):
        if (entry["tool"], entry["arguments_sha256"]) != key:
            break
        streak += 1
        if entry["outcome"] == "failed" and failures == streak - 1:
            failures += 1
    if failures >= stop_after_failures:
        action, notice = "stop", None
    elif streak == notice_after:
        action, notice = "notice", "failing" if failures == streak else "repeating"
    else:
        action, notice = "continue", None
    return {"action": action, "notice": notice, "reason": STOP_REASON if action == "stop" else None,
            "streak": streak, "failures": failures}


def repetition_notice(tool_name, decision):
    """Render reference notice text for a notice decision."""
    if (not is_id(tool_name) or type(decision) is not dict or decision.get("action") != "notice"
            or decision.get("notice") not in ("failing", "repeating") or not is_count(decision.get("streak"), 2)):
        raise InvalidSnapshot("A repetition notice needs a tool ID and a notice decision")
    if decision["notice"] == "failing":
        return ("You have called `%s` with the same arguments %d times and it keeps failing. "
                "Repeating it will not work. Read the actual error, then try a different command, "
                "inspect more context, or reconsider your plan." % (tool_name, decision["streak"]))
    return ("You have called `%s` with the same arguments %d times. You already have this result. "
            "Move on to the next concrete step instead of repeating it." % (tool_name, decision["streak"]))
