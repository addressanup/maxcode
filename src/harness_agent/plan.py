"""Working-plan validation and reference rendering.

A working plan is model-proposed context without authority. Nothing here marks
an operation complete, satisfies a check, resolves an approval or changes task
state; the runtime stores each validated plan as an immutable version.
"""

import hashlib
import unicodedata

from harness_state import InvalidSnapshot
from harness_state.validation import canonical_json

STATUSES = ("pending", "in_progress", "completed")
MAX_STEPS = 50
MAX_CONTENT_CHARS = 500
PLAN_REMINDER = ("No plan exists yet. Before any other action, call the plan tool to break this task "
                 "into concrete steps. Skip planning only for a single trivial step or a purely "
                 "informational request.")


def validate_plan(steps):
    """Return a validated copy of a complete replacement plan; never repair it."""
    if type(steps) is not list or not 1 <= len(steps) <= MAX_STEPS:
        raise InvalidSnapshot("A working plan must be a list of 1 to %d steps" % MAX_STEPS)
    result = []
    for step in steps:
        if type(step) is not dict or set(step) != {"content", "status"}:
            raise InvalidSnapshot("Each plan step must contain exactly content and status")
        content = step["content"]
        if (type(content) is not str or not 1 <= len(content) <= MAX_CONTENT_CHARS
                or content != content.strip()
                or any(unicodedata.category(char) in ("Cc", "Cs") for char in content)):
            raise InvalidSnapshot("Plan step content must be 1 to %d characters on one line without "
                                  "surrounding whitespace or control characters" % MAX_CONTENT_CHARS)
        if step["status"] not in STATUSES:
            raise InvalidSnapshot("Plan step status must be pending, in_progress or completed")
        result.append({"content": content, "status": step["status"]})
    if sum(step["status"] == "in_progress" for step in result) > 1:
        raise InvalidSnapshot("A working plan can have at most one step in progress")
    return result


def plan_digest(steps):
    return hashlib.sha256(canonical_json(validate_plan(steps)).encode("utf-8")).hexdigest()


def render_plan(steps):
    lines = ["Current plan (update it with the plan tool as you work; keep at most one step "
             "in progress, and mark a step completed as soon as it is done):"]
    lines.extend("%d. [%s] %s" % (number, step["status"], step["content"])
                 for number, step in enumerate(validate_plan(steps), 1))
    return "\n".join(lines)
