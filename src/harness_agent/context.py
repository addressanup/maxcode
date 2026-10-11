"""Staged context-management selection for one model projection.

Callers supply rendered token counts from the model profile's counting method
and classify protected records as fixed items. This module never counts tokens,
calls a model, writes a summary or reads stored records; the projector applies
its selection and records every elided item in the projection manifest.
"""

from harness_state import InvalidSnapshot

from .checks import is_count, is_id

POLICY_KEYS = ("window_tokens", "soft_permille", "hard_permille", "recent_permille",
               "recent_turns", "bulky_tokens", "summary_tokens")
OPERATION_STATES = ("proposed", "awaiting_approval", "authorized", "dispatched", "running",
                    "succeeded", "failed", "cancelled", "unknown", "superseded")
ELIDABLE_STATES = ("succeeded", "failed")
BLOCKED_REASON = "context_not_representable"
_ITEM_KEYS = {
    "fixed": ({"id", "kind", "tokens"}, set()),
    "summary": ({"id", "kind", "tokens"}, set()),
    "message": ({"id", "kind", "tokens", "turn"}, {"pinned"}),
    "tool_result": ({"id", "kind", "tokens", "turn", "state"}, {"stub_tokens", "pinned", "elided"}),
}


def validate_context_policy(policy):
    if type(policy) is not dict or set(policy) != set(POLICY_KEYS):
        raise InvalidSnapshot("Context policy must contain exactly %s" % ", ".join(POLICY_KEYS))
    if not is_count(policy["recent_permille"]) or not all(
            is_count(policy[key], 1) for key in POLICY_KEYS if key != "recent_permille"):
        raise InvalidSnapshot("Context policy values must be positive integers; recent_permille can be 0")
    if not policy["recent_permille"] < policy["soft_permille"] < policy["hard_permille"] <= 1000:
        raise InvalidSnapshot("Context policy requires recent < soft < hard <= 1000 per mille")
    if policy["recent_turns"] < 2:
        raise InvalidSnapshot("Context policy must keep at least two recent turns verbatim")
    if policy["summary_tokens"] >= policy["window_tokens"] * policy["soft_permille"] // 1000:
        raise InvalidSnapshot("Context policy summary reserve must be below the soft limit")
    return dict(policy)


def _validate_items(items):
    if type(items) is not list:
        raise InvalidSnapshot("Context items must be a list")
    seen = set()
    last_turn = 0
    summaries = 0
    for item in items:
        if type(item) is not dict or type(item.get("kind")) is not str or item["kind"] not in _ITEM_KEYS:
            raise InvalidSnapshot("Each context item must be an object with a known kind")
        required, optional = _ITEM_KEYS[item["kind"]]
        if not required <= set(item) <= required | optional:
            raise InvalidSnapshot("Context item has missing or unsupported keys for kind %s" % item["kind"])
        if not is_id(item["id"]) or item["id"] in seen:
            raise InvalidSnapshot("Context item IDs must be unique canonical IDs")
        seen.add(item["id"])
        summaries += item["kind"] == "summary"
        if not is_count(item["tokens"]) or ("stub_tokens" in item and not is_count(item["stub_tokens"])):
            raise InvalidSnapshot("Context token counts must be nonnegative integers")
        if "turn" in item:
            if not is_count(item["turn"]) or item["turn"] < last_turn:
                raise InvalidSnapshot("History turns must be nondecreasing counters")
            last_turn = item["turn"]
        if type(item.get("pinned", False)) is not bool or type(item.get("elided", False)) is not bool:
            raise InvalidSnapshot("Context item flags must be booleans")
        if item["kind"] == "tool_result" and item["state"] not in OPERATION_STATES:
            raise InvalidSnapshot("Tool-result state must be a known operation state")
        if item.get("elided") and (item.get("pinned") or "stub_tokens" not in item
                                   or item["state"] not in ELIDABLE_STATES):
            raise InvalidSnapshot("An elided result needs its stub size, a completed state and no pin")
    if summaries > 1:
        raise InvalidSnapshot("A projection can contain at most one running summary")


def reduce_context(policy, items):
    """Select elision and distillation for one projection without changing it."""
    policy = validate_context_policy(policy)
    _validate_items(items)
    window = policy["window_tokens"]
    soft, hard, recent_budget = (window * policy[key] // 1000
                                 for key in ("soft_permille", "hard_permille", "recent_permille"))
    size = {item["id"]: item["stub_tokens"] if item.get("elided") else item["tokens"] for item in items}
    total = sum(size.values())
    turns: dict = {}
    for item in items:
        if "turn" in item:
            turns.setdefault(item["turn"], []).append(item)
    order = sorted(turns)

    recent: set = set()
    used = 0
    for turn in reversed(order):
        turn_size = sum(size[item["id"]] for item in turns[turn])
        if len(recent) >= policy["recent_turns"] and used + turn_size > recent_budget:
            break
        recent.add(turn)
        used += turn_size

    newly_elided = []
    if total >= soft:
        for item in items:
            if (item["kind"] == "tool_result" and item["turn"] not in recent
                    and not item.get("pinned") and not item.get("elided")
                    and item["state"] in ELIDABLE_STATES and "stub_tokens" in item
                    and item["stub_tokens"] < item["tokens"] and item["tokens"] >= policy["bulky_tokens"]):
                newly_elided.append(item["id"])
                size[item["id"]] = item["stub_tokens"]
    after_elision = sum(size.values())

    distill_turns = []
    projected = after_elision
    if after_elision >= hard:
        replaced = sum(size[item["id"]] for item in items if item["kind"] == "summary")
        chosen = []
        covered = 0
        estimate = after_elision
        for turn in order:
            if turn in recent or any(item.get("pinned") for item in turns[turn]):
                continue
            chosen.append(turn)
            covered += sum(size[item["id"]] for item in turns[turn])
            estimate = after_elision - covered - replaced + policy["summary_tokens"]
            if estimate <= soft:
                break
        if estimate < after_elision:
            distill_turns = chosen
            projected = estimate

    blocked = projected > window
    new_ids = set(newly_elided)
    return {
        "outcome": ("blocked" if blocked else "distill" if distill_turns
                    else "elided" if newly_elided else "unchanged"),
        "reason": BLOCKED_REASON if blocked else None,
        "total_tokens": total,
        "projected_tokens": projected,
        "recent_turns": sorted(recent),
        "newly_elided_tokens": total - after_elision,
        "elided": [item["id"] for item in items if item.get("elided") or item["id"] in new_ids],
        "newly_elided": newly_elided,
        "distill": [item["id"] for turn in distill_turns for item in turns[turn]],
        "distill_turns": distill_turns,
    }


def elision_stub(operation_id, tool_name, state, body, source_id, excerpt_chars):
    """Render reference stub text; a failed result keeps the tail of its output."""
    if not (is_id(operation_id) and is_id(tool_name) and is_id(source_id)):
        raise InvalidSnapshot("Elision stub identifiers must be canonical IDs")
    if state not in ELIDABLE_STATES or type(body) is not str or not is_count(excerpt_chars, 1):
        raise InvalidSnapshot("Elision stubs need a completed state, text body and positive excerpt size")
    text = ("[tool output elided: operation %s (%s, %s), %d lines / %d chars; source retained as %s. "
            "Re-read or re-run it if you need the content again.]"
            % (operation_id, tool_name, state, len(body.splitlines()), len(body), source_id))
    excerpt = body.rstrip()
    if state == "failed" and excerpt:
        if len(excerpt) > excerpt_chars:
            tail = excerpt[-excerpt_chars:]
            start = tail.find("\n") + 1
            excerpt = "..." + (tail[start:] if start else tail)
        text += "\nLast error output:\n" + excerpt
    return text
