"""Model-free policy primitives for the future built-in agent.

Nothing here calls a model, counts tokens, executes a tool or opens storage,
and no runtime path imports this package yet. TEMPLATE_REVISION identifies the
reference stub, plan, reminder and notice texts.
"""

from .context import elision_stub, reduce_context, validate_context_policy
from .plan import PLAN_REMINDER, plan_digest, render_plan, validate_plan
from .repetition import STOP_REASON, repetition_decision, repetition_notice

TEMPLATE_REVISION = 1

__all__ = ["TEMPLATE_REVISION", "elision_stub", "reduce_context", "validate_context_policy",
           "PLAN_REMINDER", "plan_digest", "render_plan", "validate_plan",
           "STOP_REASON", "repetition_decision", "repetition_notice"]
