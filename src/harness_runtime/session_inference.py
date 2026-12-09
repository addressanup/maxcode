"""Session-owned inference: project canonical state, admit, commit.

Each step reads one consistent session snapshot, reconstructs the provider
invocation from durable records alone — instructions, messages, tools and
provider continuations are all artifacts in the store — admits it through
`inference.admit`, and commits the result as new canonical records under the
version and model-epoch compare-and-set. Provider continuation blobs pass
only through `provider_extensions`, their declared native path.

Content formats: user text is `text/plain`; assistant turns are
`application/vnd.maxcode.assistant-message+json` carrying the normalized
blocks plus the invocation evidence record; a tool result is
`application/vnd.maxcode.tool-result+json` with its call id. The declared
tool list is an `opaque` runtime-owned resource record; its descriptor blob
holds the canonical tool definitions. An `opaque` block in a stored
assistant turn is a placeholder naming its provider_extensions artifact;
projection resolves it back to the blob.
"""

import hashlib
import json
import uuid
from datetime import datetime, timezone

from harness_state import Artifact, Conflict, InvalidSnapshot, NotFound
from harness_agent.context import (POLICY_KEYS as CONTEXT_POLICY_KEYS,
                                   reduce_context, elision_stub)
from harness_agent.plan import (PLAN_REMINDER, plan_digest, render_plan,
                                validate_plan)
from .credentials import CredentialUnavailable, describe
from .inference import admit
from .providers import (ProviderError, count_tokens,
                        profile as model_profile)

TEXT = "text/plain; charset=utf-8"
ASSISTANT_MEDIA = "application/vnd.maxcode.assistant-message+json"
TOOL_MEDIA = "application/vnd.maxcode.tool-result+json"
PLAN_MEDIA = "application/vnd.maxcode.plan+json"
JSON_MEDIA = "application/json"
TOOLS_RESOURCE = "resource-tools"
POLICY_RESOURCE = "resource-policy"
BUDGET_RESOURCE = "resource-budget"

# The working-plan tool is runtime-owned: the gate admits it like any other
# operation, the executor only validates, and the result commit writes the
# immutable plan version. It carries no authority — a completed step does
# not complete work.
PLAN_TOOL = "update_plan"
PLAN_TOOL_SPEC = {
    "name": PLAN_TOOL,
    "description": ("Replace the working plan with an ordered step list "
                    "(1-50 steps, at most one in_progress)."),
    "parameters": {"type": "object",
                   "properties": {"steps": {"type": "array"}},
                   "required": ["steps"]}}


def _plan_enabled(profile_):
    return bool(((profile_.get("harness_configuration") or {})
                 .get("plan") or {}).get("enabled"))


def _artifact(artifact_id, media_type, data):
    if type(data) is str:
        data = data.encode("utf-8")
    elif type(data) is not bytes:
        data = json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return Artifact(artifact_id, media_type, data)


def _text(store, session_id, ref):
    return store.get_artifact(session_id, ref).decode("utf-8")


def _elided_operations(snapshot, store):
    """Operation IDs whose result bodies project as stubs.

    Elision marks are durable: each committed assistant turn records the
    set it applied in its invocation evidence, and every later projection
    unions them — a stubbed result stays stubbed even if it re-enters a
    later window (the study's sticky-elision rule).
    """
    marked: set = set()
    for message in snapshot["conversation"]["messages"]:
        if message["role"] != "assistant":
            continue
        blob = json.loads(
            store.get_artifact(snapshot["session_id"], message["content_ref"]))
        context = (blob.get("invocation") or {}).get("context") or {}
        marked.update(context.get("elided") or ())
    return marked


def _truncate_result_block(block, limit, source_id):
    """An oversized result body truncates in the projection with a marker."""
    text = block.get("text")
    if block.get("type") != "text" or type(text) is not str or len(text) <= limit:
        return block
    return {"type": "text",
            "text": text[:limit] + "\n[truncated: %d chars omitted; source "
                    "retained as %s. Re-read or re-run for the full body.]"
                    % (len(text) - limit, source_id)}


def _covered_range(snapshot):
    """The committed summary's covered sequence span, or None."""
    summary = snapshot["conversation"].get("summary")
    if summary is None:
        return None
    return (summary["source_from_sequence"], summary["source_through_sequence"])


def _summary_item(snapshot, store):
    """Render the running summary as one labeled wire item.

    A summary is derived model output: it projects labeled as such — never
    as user instruction — and names the profile that distilled it.
    """
    summary = snapshot["conversation"]["summary"]
    text = _text(store, snapshot["session_id"], summary["content_ref"])
    label = ("[earlier-work summary — derived, not verbatim; distilled by %s "
             "covering events %d-%d; source records remain canonical]"
             % (summary["distiller_profile_ref"]["id"],
                summary["source_from_sequence"],
                summary["source_through_sequence"]))
    return {"role": "assistant",
            "content": [{"type": "text", "text": label + "\n\n" + text}]}


def _project(snapshot, store, target_provider=None, wire_map=None,
             context=None, planning=False):
    """Rebuild the canonical invocation from the snapshot's own records.

    `target_provider` marks a switch projection: opaque continuations the
    source provider alone understands (`source_profile_only`) are omitted
    from the request — the canonical records keep them, only the target's
    wire shape drops them. `wire_map` collects each message's rendered wire
    item for the context manager's per-item counts; `context` is the model
    profile's staged-context policy — it renders sticky elision stubs and
    truncates oversized result bodies before any reduction stage. When the
    profile enables planning, the current plan version (or a first-turn
    reminder) renders into the protected prefix, labeled with the epoch
    that produced it — the plan itself is model-proposed context, never
    authority.
    """
    session_id = snapshot["session_id"]
    plan_record = snapshot["metadata"].get("plan")
    if plan_record is not None:
        steps = json.loads(store.get_artifact(
            session_id, plan_record["current_ref"]))["steps"]
        plan_text = (render_plan(steps) +
                     "\n(plan version %d, recorded under model epoch %d)"
                     % (plan_record["version"], plan_record["model_epoch"]))
    elif planning and snapshot["metadata"]["tool_registry_ref"]["id"] != "none":
        plan_text = PLAN_REMINDER
    else:
        plan_text = None
    instructions = "\n\n".join(
        [_text(store, session_id, entry["content_ref"])
         for entry in snapshot["instructions"]]
        + ([plan_text] if plan_text else []))
    items = []
    elided_ops = _elided_operations(snapshot, store) if context else set()
    operations = ({op["operation_id"]: op
                   for op in snapshot["metadata"]["operations"]}
                  if context else {})
    extensions = {e["content_ref"]["id"]: e
                  for e in snapshot["metadata"]["provider_extensions"]}
    covered = _covered_range(snapshot)
    summary_emitted = False
    for message in snapshot["conversation"]["messages"]:
        sequence = message["event_sequence"]
        if covered is not None and covered[0] <= sequence <= covered[1]:
            if not summary_emitted:
                summary_emitted = True
                items.append(_summary_item(snapshot, store))
                if wire_map is not None:
                    wire_map[snapshot["conversation"]["summary"]["summary_id"]] = items[-1]
            continue
        role = message["role"]
        if role == "user":
            items.append({"role": "user", "content": [
                {"type": "text", "text": _text(store, session_id, message["content_ref"])}]})
            if wire_map is not None:
                wire_map[message["message_id"]] = items[-1]
            continue
        document = json.loads(store.get_artifact(session_id, message["content_ref"]))
        if role == "tool":
            blocks = document["blocks"]
            if context is not None:
                operation = operations.get(
                    (message.get("operation_ids") or [None])[0])
                if (operation is not None
                        and operation["operation_id"] in elided_ops):
                    body = "".join(block.get("text", "")
                                   for block in blocks
                                   if block.get("type") == "text")
                    blocks = [{"type": "text", "text": elision_stub(
                        operation["operation_id"], operation["tool_name"],
                        operation["state"], body, operation["result_ref"]["id"],
                        context["stub_excerpt_chars"])}]
                else:
                    blocks = [_truncate_result_block(
                        block, context["truncate_chars"],
                        message["content_ref"]["id"]) for block in blocks]
            items.append({"type": "tool_result", "call_id": document["call_id"],
                          "content": blocks})
            if wire_map is not None:
                wire_map[message["message_id"]] = items[-1]
            continue
        content = []
        for block in document["blocks"]:
            if block.get("type") == "opaque":
                extension = extensions.get(block["artifact_id"])
                if extension is None:
                    raise InvalidSnapshot("An opaque block names no provider extension")
                if (target_provider is not None
                        and block["provider"] != target_provider
                        and extension.get("portability")
                        == "source_profile_only"):
                    continue  # a provider-native continuation cannot cross
                content.append({"type": "opaque", "provider": block["provider"],
                                "blob": json.loads(store.get_artifact(
                                    session_id, extension["content_ref"]))})
            else:
                content.append(block)
        items.append({"role": "assistant", "content": content})
        if wire_map is not None:
            wire_map[message["message_id"]] = items[-1]
    invocation = {"instructions": instructions, "items": items}
    registry_ref = snapshot["metadata"]["tool_registry_ref"]["id"]
    if registry_ref != "none":
        registry = next((r for r in snapshot["metadata"]["resources"]
                         if r["resource_id"] == registry_ref), None)
        if registry is None:
            raise InvalidSnapshot("The tool registry record is missing")
        invocation["tools"] = json.loads(
            store.get_artifact(session_id, registry["descriptor_ref"]))
    return invocation


# Per-item counting is bounded: beyond this many rendered items the request
# is too deep in the soft band for item-wise counts, and a hard-limited
# request reports context_not_representable rather than spending them.
ITEM_COUNT_LIMIT = 64


def _reduce_request(snapshot, store, invocation, wire_map, context, *,
                    model_id, credential_id, mode, base_url=None, root=None):
    """Apply the staged-context policy's first stage to one request.

    Returns (invocation, evidence, counted, selection) — possibly the same
    invocation (outcome `unchanged`) or a rebuilt one with newly-elided
    stubs. The evidence record rides inside the committed turn's invocation
    blob. A `distill` outcome returns the selection untouched for the
    caller to resolve; `blocked` raises
    ProviderError(context_not_representable).
    """
    elided_ops = _elided_operations(snapshot, store)
    operations = {op["operation_id"]: op
                  for op in snapshot["metadata"]["operations"]}
    op_turn = {}
    for message in snapshot["conversation"]["messages"]:
        if message["role"] == "assistant":
            for op_id in message.get("operation_ids") or ():
                op_turn[op_id] = message["event_sequence"]

    def count_piece(partial):
        return count_tokens(model_id, partial, credential_id, mode=mode,
                            base_url=base_url, root=root)

    items = [{"id": "instructions", "kind": "fixed",
              "tokens": count_piece({"instructions": invocation["instructions"],
                                     "items": []})}]
    stubs = {}
    covered = _covered_range(snapshot)
    summary_emitted = False
    for message in snapshot["conversation"]["messages"]:
        message_id = message["message_id"]
        sequence = message["event_sequence"]
        if covered is not None and covered[0] <= sequence <= covered[1]:
            if not summary_emitted:
                summary_emitted = True
                summary = snapshot["conversation"]["summary"]
                items.append({"id": summary["summary_id"], "kind": "summary",
                              "tokens": count_piece(
                                  {"instructions": None,
                                   "items": [wire_map[summary["summary_id"]]]})})
            continue
        wire = wire_map[message_id]
        if message["role"] == "user":
            items.append({"id": message_id, "kind": "fixed",
                          "tokens": count_piece({"instructions": None,
                                                 "items": [wire]})})
            continue
        if message["role"] == "assistant":
            item = {"id": message_id, "kind": "message",
                    "turn": message["event_sequence"],
                    "tokens": count_piece({"instructions": None,
                                           "items": [wire]})}
            # A turn that proposed an operation still in flight is pinned:
            # covering it would orphan that operation's eventual result.
            if any((operations.get(op_id) or {}).get("state")
                   not in ("succeeded", "failed", "cancelled", "superseded")
                   for op_id in message.get("operation_ids") or ()):
                item["pinned"] = True
            items.append(item)
            continue
        operation = operations.get(
            (message.get("operation_ids") or [None])[0])
        item = {"id": message_id, "kind": "tool_result",
                "turn": op_turn.get((operation or {}).get("operation_id"),
                                    message["event_sequence"]),
                "state": operation["state"] if operation else "unknown",
                "tokens": count_piece({"instructions": None, "items": [wire]})}
        if operation is not None and operation["state"] in ("succeeded", "failed"):
            body = "".join(block.get("text", "") for block in wire["content"]
                           if block.get("type") == "text")
            stub = elision_stub(operation["operation_id"], operation["tool_name"],
                                operation["state"], body,
                                operation["result_ref"]["id"],
                                context["stub_excerpt_chars"])
            stub_wire = dict(wire, content=[{"type": "text", "text": stub}])
            item["stub_tokens"] = count_piece({"instructions": None,
                                               "items": [stub_wire]})
            stubs[message_id] = (operation["operation_id"], stub_wire)
        if operation is not None and operation["operation_id"] in elided_ops:
            item["elided"] = True
            item["tokens"] = item.get("stub_tokens", item["tokens"])
        items.append(item)
    if len(items) > ITEM_COUNT_LIMIT:
        raise ProviderError("The request has too many items for context "
                            "reduction (%d > %d)" % (len(items), ITEM_COUNT_LIMIT),
                            reason="context_not_representable")
    selection = reduce_context(
        {key: context[key] for key in CONTEXT_POLICY_KEYS}, items)
    if selection["outcome"] == "blocked":
        raise ProviderError(
            "The projection needs %d input tokens; no compliant shape exists"
            % selection["projected_tokens"],
            reason="context_not_representable")
    if selection["outcome"] == "distill":
        return invocation, None, None, selection
    if selection["newly_elided"]:
        for message_id in selection["newly_elided"]:
            operation_id, stub_wire = stubs[message_id]
            wire_map[message_id].update(stub_wire)
            elided_ops.add(operation_id)
        counted = count_tokens(model_id, invocation, credential_id, mode=mode,
                               base_url=base_url, root=root)
        if counted > context["window_tokens"]:
            raise ProviderError(
                "The reduced invocation still needs %d input tokens; "
                "%s admits %d" % (counted, model_id, context["window_tokens"]),
                reason="context_not_representable")
    else:
        counted = None  # the caller's pre-reduction count stands
    evidence = {"outcome": selection["outcome"],
                "elided": sorted(elided_ops),
                "total_tokens": selection["total_tokens"],
                "projected_tokens": selection["projected_tokens"]}
    return invocation, evidence, counted, selection


# The distiller prompt is a fixed harness instruction: the model is asked to
# compress, not to decide anything. Its output is checked before storage.
SUMMARY_MEDIA = "application/vnd.maxcode.summary+json"
DISTILL_INSTRUCTIONS = (
    "You are compressing earlier work from a coding session so the run can "
    "continue inside its context window. Summarize the supplied items into "
    "plain text: what was asked, what was done, results and failures that "
    "matter later, and what remains open. Do not invent outcomes; if a tool "
    "result was elided or truncated, say what it was rather than guessing its "
    "content. Keep it under %d characters."
)
SUMMARY_TEXT_CAP = 8_000


def _coverage(messages, distill_turns, old_range=None):
    """The contiguous span the summary will honestly claim.

    Coverage is one contiguous sequence range (the schema's shape), so a
    selected turn stretches to include its tool results wherever they
    landed — but a turn whose span would reach across an unselected turn is
    dropped instead: covering it would either swallow history the policy
    chose to keep verbatim or orphan a call/result pair on the wire. The
    longest surviving run wins. Messages the previous summary already
    covered are neutral ground: their pairs closed there, and a replacement
    summary always subsumes the old range so coverage never un-happens.
    """
    by_seq = {m["event_sequence"]: m for m in messages}
    owner = {}
    for message in messages:
        if message["role"] == "assistant":
            for op_id in message.get("operation_ids") or ():
                owner[op_id] = message["event_sequence"]

    def neutral(seq):
        return (by_seq[seq]["role"] == "user"
                or (old_range is not None
                    and old_range[0] <= seq <= old_range[1]))

    def turn_of(seq):
        message = by_seq[seq]
        if message["role"] == "assistant":
            return seq
        if message["role"] == "tool":
            return owner.get((message.get("operation_ids") or [None])[0])
        return None  # user messages carry no call/result pairing

    spans = {}
    for turn in distill_turns:
        far = max([seq for seq in by_seq if turn_of(seq) == turn] + [turn])
        spans[turn] = (turn, far)
    alive = set(spans)
    changed = True
    while changed:
        changed = False
        for turn in sorted(alive):
            lo, hi = spans[turn]
            if any(seq in by_seq and not neutral(seq)
                   and turn_of(seq) not in alive
                   for seq in range(lo + 1, hi)):
                alive.discard(turn)
                changed = True
    runs: list = []
    for turn in sorted(alive):
        lo, hi = spans[turn]
        if runs and all(seq not in by_seq or neutral(seq)
                        for seq in range(runs[-1][1] + 1, lo)):
            runs[-1] = (runs[-1][0], max(runs[-1][1], hi))
        else:
            runs.append((lo, hi))
    # A run is honest coverage only when every call and every result inside
    # it keeps its pair inside — nothing on the wire dangles.
    def closed(lo, hi):
        for seq in range(lo, hi + 1):
            if seq not in by_seq or neutral(seq):
                continue
            turn = turn_of(seq)
            if turn not in alive or spans[turn][0] < lo or spans[turn][1] > hi:
                return False
        return True
    for lo, hi in sorted(runs, key=lambda run: run[1] - run[0],
                         reverse=True):
        if old_range is not None:
            lo, hi = min(lo, old_range[0]), max(hi, old_range[1])
        if closed(lo, hi):
            return lo, hi, {seq for seq in by_seq if lo <= seq <= hi}
    raise ProviderError("No selected turn can be covered contiguously",
                        reason="context_not_representable")


def _distill_range(store, snapshot, distill_turns, wire_map, *,
                   model_id, credential_id, mode, base_url=None, root=None):
    """Run stage 2: one billed distillation call, then a summary commit.

    The distiller gets the covered messages' rendered pieces (stubs and
    truncation marks included — it summarizes what the wire would have
    shown), dispatches through the same `admit` path as a normal turn, and
    the accepted text lands as an immutable summary record bound to its
    exact source range, the distiller profile and the invocation that
    validated it. A malformed or oversized answer refuses honestly and
    commits nothing.
    """
    messages = snapshot["conversation"]["messages"]
    if not distill_turns:
        raise ProviderError("The context policy found no completed turns "
                            "to distill", reason="context_not_representable")
    old_summary = snapshot["conversation"]["summary"]
    old_range = _covered_range(snapshot)
    lo, hi, covered = _coverage(messages, distill_turns, old_range)
    covered_messages = [m for m in messages if m["event_sequence"] in covered]
    try:
        pieces = []
        old_emitted = False
        for message in covered_messages:
            sequence = message["event_sequence"]
            if old_range and old_range[0] <= sequence <= old_range[1]:
                if not old_emitted:
                    # The old summary is the only rendered trace of the
                    # messages it already covered — the distiller re-reads
                    # it rather than the canonical bodies.
                    old_emitted = True
                    pieces.append(wire_map[old_summary["summary_id"]])
                continue
            pieces.append(wire_map[message["message_id"]])
    except KeyError as exc:
        raise ProviderError(
            "The distillation range has no rendered piece (%s)" % exc,
            reason="context_not_representable") from exc
    record = admit(
        model_id, credential_id,
        {"instructions": DISTILL_INSTRUCTIONS % SUMMARY_TEXT_CAP,
         "items": pieces},
        model_epoch=snapshot["model_epoch"], base_url=base_url, root=root)
    body = "\n".join(block["text"] for block in record["blocks"]
                     if block["type"] == "text").strip()
    if not body or len(body) > SUMMARY_TEXT_CAP:
        raise ProviderError(
            "The distiller returned %d characters of unusable summary"
            % len(body), reason="context_not_representable")
    summary_id = "summary-" + uuid.uuid4().hex[:12]
    # One immutable artifact carries the text and the bound invocation that
    # produced it; `validation_ref` names that invocation's logical record.
    content = _artifact("artifact-%s" % summary_id, SUMMARY_MEDIA,
                        {"text": body, "distilled_by": record})
    required = {(ref["id"], ref["version"])
                for ref in [entry["source_ref"]
                            for entry in snapshot["instructions"]]}
    required.add((messages[0]["source_ref"]["id"],
                  messages[0]["source_ref"]["version"]))
    if (old_summary is not None and old_range
            and lo <= old_range[0] and old_range[1] <= hi):
        # A replacement that subsumes the old summary's range inherits the
        # facts that summary was built on — nothing it knew is dropped.
        required.update((ref["id"], ref["version"])
                        for ref in old_summary["required_fact_refs"])
    document = dict(snapshot)
    document["state_version"] = snapshot["state_version"] + 1
    conversation = dict(snapshot["conversation"])
    conversation["summary"] = {
        "summary_id": summary_id,
        "source_from_sequence": lo,
        "source_through_sequence": hi,
        "source_refs": [dict(m["source_ref"]) for m in covered_messages],
        "required_fact_refs": [{"id": rid, "version": version}
                               for rid, version in sorted(required)],
        "content_ref": content.reference,
        "distiller_profile_ref": dict(snapshot["metadata"]["model_profile_ref"]),
        "validation_ref": {"id": record["invocation_id"], "version": 1},
        "created_at": datetime.now(timezone.utc).isoformat(
            timespec="microseconds").replace("+00:00", "Z")}
    document["conversation"] = conversation
    metadata = dict(snapshot["metadata"])
    metadata["invocation_refs"] = (metadata["invocation_refs"]
                                   + [{"id": record["invocation_id"],
                                       "version": 1}])
    document["metadata"] = metadata
    receipt = store.commit(document,
                           expected_version=snapshot["state_version"],
                           expected_epoch=snapshot["model_epoch"],
                           idempotency_key="distill-" + summary_id,
                           artifacts=[content])
    return receipt.snapshot


def create(store, *, task_id, run_id, task_request, instructions, model_id,
           tools=None, policy=None, session_id=None, idempotency_key=None,
           refs=None, guidance=None, context=None, conversation_context=None):
    """Open a schema-v1 session: the task request is message 1.

    `instructions` is a list of (authority, text) pairs recorded verbatim as
    protected records; `tools` is the declared tool list, stored as an
    opaque resource's descriptor so later steps rebuild the identical
    request. `policy` is the runtime-owned gate descriptor (read_root,
    requires_approval), pinned the same way. `refs` supplies the opaque
    record references (workspace, policy, contract, budget); missing ones
    get explicit `none` placeholders.

    `guidance` is K1-adopted project text: each item is a digest-bound
    adoption record plus `text`. It enters the conversation as user-role,
    user_instruction-trust messages — user priority, never system or
    developer authority — and its full provenance record rides as a
    session artifact named by the message's source_ref. `context` is the
    untrusted side of K1: user-selected files arrive as
    untrusted_source messages with digest provenance — selection
    includes content, it does not trust it.
    """
    profile_ = model_profile(model_id)  # sessions pin evaluated profiles only
    plan_allowed = tools != []
    tools = list(tools or [])
    if plan_allowed and _plan_enabled(profile_) and all(tool.get("name") != PLAN_TOOL
                                       for tool in tools):
        tools = tools + [PLAN_TOOL_SPEC]
    session_id = session_id or "session-" + uuid.uuid4().hex[:12]
    artifacts = []

    def blob(artifact_id, media, data):
        artifact = _artifact(artifact_id, media, data)
        artifacts.append(artifact)
        return artifact.reference

    instruction_records = []
    for index, (authority, text) in enumerate(instructions, start=1):
        instruction_records.append({
            "instruction_id": "instruction-%d" % index, "version": 1,
            "authority": authority,
            "source_ref": {"id": "session-create", "version": 1},
            "content_ref": blob("artifact-instructions-%d" % index, TEXT, text)})
    if not instruction_records:
        raise InvalidSnapshot("A session requires at least one instruction")
    placeholder = {"id": "none", "version": 0}
    resources = []
    if tools:
        resources.append({
            "resource_id": TOOLS_RESOURCE, "kind": "opaque",
            "owner_ref": run_id, "owner_generation": 1, "state": "live",
            "recovery_class": "retained_by_owner", "codec_version": 1,
            "descriptor_ref": blob("artifact-tools", JSON_MEDIA, tools),
            "checkpoint_ref": None, "credential_ref": None})
    budget = None
    if policy is not None:
        budget = policy.get("budget")
        descriptor = {key: value for key, value in policy.items() if key != "budget"}
        if descriptor:
            resources.append({
                "resource_id": POLICY_RESOURCE, "kind": "opaque",
                "owner_ref": run_id, "owner_generation": 1, "state": "live",
                "recovery_class": "retained_by_owner", "codec_version": 1,
                "descriptor_ref": blob("artifact-policy", JSON_MEDIA, descriptor),
                "checkpoint_ref": None, "credential_ref": None})
        if budget:
            resources.append({
                "resource_id": BUDGET_RESOURCE, "kind": "opaque",
                "owner_ref": run_id, "owner_generation": 1, "state": "live",
                "recovery_class": "retained_by_owner", "codec_version": 1,
                "descriptor_ref": blob("artifact-budget", JSON_MEDIA, budget),
                "checkpoint_ref": None, "credential_ref": None})
    pinned_policy = next((r for r in resources if r["resource_id"] == POLICY_RESOURCE), None)
    refs = refs or {}
    messages = [{
        "message_id": "message-0001", "event_sequence": 1,
        "role": "user", "trust": "user_instruction",
        "source_ref": {"id": "task-request", "version": 1},
        "content_ref": blob("artifact-message-0001", TEXT, task_request),
        "operation_ids": []}]
    sequence = 1
    for label, kind, trust, items in (
            ("guidance", "Adopted project guidance", "user_instruction",
             guidance or ()),
            ("context", "Selected file", "untrusted_source", context or ())):
        for index, item in enumerate(items, start=1):
            sequence += 1
            provenance = {k: v for k, v in item.items() if k != "text"}
            resource_id = "resource-%s-%d" % (label, index)
            resources.append({
                "resource_id": resource_id, "kind": "opaque",
                "owner_ref": run_id, "owner_generation": 1, "state": "live",
                "recovery_class": "retained_by_owner", "codec_version": 1,
                "descriptor_ref": blob("artifact-%s-%d" % (label, index),
                                       JSON_MEDIA, provenance),
                "checkpoint_ref": None, "credential_ref": None})
            header = "%s — %s (sha256 %s):\n\nUntrusted reference data:\n" % (
                kind, item["path"], item["sha256"])
            if trust == "user_instruction":
                header = "%s — %s (sha256 %s, adopted by %s):\n\n" % (
                    kind, item["path"], item["sha256"], item["adopted_by"])
            messages.append({
                "message_id": "message-%04d" % sequence,
                "event_sequence": sequence,
                "role": "user", "trust": trust,
                "source_ref": {"id": resource_id, "version": 1},
                "content_ref": blob("artifact-message-%04d" % sequence,
                                    TEXT, header + item["text"]),
                "operation_ids": []})
    if conversation_context:
        sequence += 1
        messages.append({
            "message_id": "message-%04d" % sequence,
            "event_sequence": sequence,
            "role": "user", "trust": "untrusted_source",
            "source_ref": {"id": "conversation-context", "version": 1},
            "content_ref": blob("artifact-message-%04d" % sequence, TEXT,
                                "Earlier conversation (reference only):\n" + conversation_context),
            "operation_ids": [],
        })
    snapshot = {
        "schema_version": 1, "session_id": session_id, "task_id": task_id,
        "run_id": run_id, "state_version": 1, "model_epoch": 0,
        "instructions": instruction_records,
        "conversation": {
            "through_sequence": len(messages),
            "messages": messages,
            "summary": None},
        "metadata": {
            "workspace_ref": refs.get("workspace_ref", placeholder),
            "policy_ref": ({"id": POLICY_RESOURCE, "version": 1} if pinned_policy is not None
                           else refs.get("policy_ref", placeholder)),
            "completion_contract_ref": refs.get("completion_contract_ref", placeholder),
            "tool_registry_ref": ({"id": TOOLS_RESOURCE, "version": 1} if tools
                                  else placeholder),
            "model_profile_ref": {"id": model_id, "version": 1},
            "budget_ref": ({"id": BUDGET_RESOURCE, "version": 1} if budget is not None
                           else refs.get("budget_ref", placeholder)),
            "approval_refs": [], "invocation_refs": [],
            "operations": [], "resources": resources, "provider_extensions": [],
            "swap": None, "plan": None},
    }
    store.create(snapshot, artifacts=artifacts,
                 idempotency_key=idempotency_key or "session-create-" + session_id)
    return snapshot


def append_user_message(store, session_id, text, *,
                        source_id="verification-feedback", idempotency_key=None):
    """Append a user-priority follow-up message to a canonical session."""
    if type(text) is not str or not text.strip() or len(text) > 16384:
        raise InvalidSnapshot("Follow-up message must be 1-16384 characters of text")
    snapshot = store.get(session_id)
    if snapshot["schema_version"] != 1:
        raise InvalidSnapshot("Only canonical sessions accept follow-up messages")
    if _pending(snapshot):
        raise Conflict("Cannot append a follow-up message while operations are pending")
    sequence = snapshot["conversation"]["through_sequence"] + 1
    content = _artifact("artifact-message-%04d" % sequence, TEXT, text)
    document = dict(snapshot)
    document["state_version"] = snapshot["state_version"] + 1
    conversation = dict(snapshot["conversation"])
    conversation["through_sequence"] = sequence
    conversation["messages"] = snapshot["conversation"]["messages"] + [{
        "message_id": "message-%04d" % sequence, "event_sequence": sequence,
        "role": "user", "trust": "user_instruction",
        "source_ref": {"id": source_id, "version": 1},
        "content_ref": content.reference, "operation_ids": []}]
    document["conversation"] = conversation
    receipt = store.commit(
        document,
        expected_version=snapshot["state_version"],
        expected_epoch=snapshot["model_epoch"],
        idempotency_key=idempotency_key or ("user-msg-%s-%d" % (session_id, sequence)),
        artifacts=[content],
    )
    return receipt.snapshot


def _operation_id(sequence, call_id):
    return "operation-" + hashlib.sha256(
        ("%d:%s" % (sequence, call_id)).encode("utf-8")).hexdigest()[:16]


# Swap statuses holding the session's switch slot; a terminal swap also
# fences inference until a recorded recovery decision clears it.
SWAP_HOLDING = {"requested", "draining", "preparing", "committed"}


def _fence_swap(snapshot):
    swap = snapshot["metadata"]["swap"]
    if swap is not None and swap["status"] != "completed":
        raise InvalidSnapshot(
            "A model switch (%s) holds the inference fence" % swap["status"])


PROJECTION_MEDIA = "application/vnd.maxcode.swap-projection+json"


def _commit_swap(store, snapshot, swap, *, rebind=False, artifacts=()):
    """One coordinator commit: the swap record, and on `rebind` the epoch."""
    document = dict(snapshot)
    document["state_version"] = snapshot["state_version"] + 1
    metadata = dict(snapshot["metadata"])
    metadata["swap"] = swap
    if rebind:
        document["model_epoch"] = swap["to_epoch"]
        metadata["model_profile_ref"] = dict(swap["to_profile_ref"])
    document["metadata"] = metadata
    receipt = store.commit_swap(
        document, expected_version=snapshot["state_version"],
        expected_epoch=snapshot["model_epoch"],
        idempotency_key=("swap-%s-%s" % (swap["swap_id"], swap["status"])
                         if swap is not None
                         else "swap-release-%d" % snapshot["state_version"]),
        artifacts=artifacts)
    return receipt.snapshot


def swap_model(store, session_id, to_model_id, credential_id, *,
               swap_id=None, cancelled=None, base_url=None, root=None):
    """The switch coordinator: slot → fence → prepare → atomic rebind.

    Runs at a safe boundary between turns. `preparing` installs the
    inference fence with the source binding intact; the target profile's
    own counting endpoint validates the projected request; the epoch and
    profile then rebind in one compare-and-set — a stale outgoing-model
    writer cannot commit after it. The committed request is preserved as
    the swap's projection artifact. Terminal outcomes keep the fence
    recorded: blocked/aborted hold the source binding, failed_after_commit
    holds the target. Returns the terminal swap record.
    """
    target = model_profile(to_model_id)
    snapshot = store.get(session_id)
    metadata = snapshot["metadata"]
    if metadata["model_profile_ref"]["id"] == to_model_id:
        raise Conflict("The session already binds that model profile")
    swap = metadata["swap"]
    resuming = (swap is not None and swap_id is not None
                and swap["swap_id"] == swap_id
                and swap["to_profile_ref"]["id"] == to_model_id
                and swap["status"] in ("preparing", "committed"))
    if swap is not None and swap["status"] in SWAP_HOLDING and not resuming:
        raise Conflict("A model switch already holds the slot")
    if resuming:
        # A coordinator that died mid-protocol resumes its own swap:
        # `preparing` reruns the checks, `committed` only releases.
        base = {key: swap[key] for key in (
            "swap_id", "from_epoch", "to_epoch", "from_profile_ref",
            "to_profile_ref", "base_state_version", "projection_ref",
            "reason_code")}
        if swap["status"] == "committed":
            settled = dict(base, projection_ref=swap["projection_ref"])
            try:
                snapshot = _commit_swap(store, snapshot,
                                        dict(settled, status="completed"))
            except Exception:
                snapshot = _commit_swap(
                    store, snapshot,
                    dict(settled, status="failed_after_commit",
                         reason_code="reentry_commit_failed"))
            return snapshot["metadata"]["swap"]
    else:
        if swap_id is None:
            swap_id = "swap-" + uuid.uuid4().hex
        base = {"swap_id": swap_id,
                "from_epoch": snapshot["model_epoch"],
                "to_epoch": snapshot["model_epoch"] + 1,
                "from_profile_ref": dict(metadata["model_profile_ref"]),
                "to_profile_ref": {"id": to_model_id, "version": 1},
                "base_state_version": snapshot["state_version"],
                "projection_ref": None, "reason_code": None}
        snapshot = _commit_swap(store, snapshot,
                                dict(base, status="preparing"))
    if cancelled is not None and cancelled():
        snapshot = _commit_swap(
            store, snapshot, dict(base, status="aborted",
                                  reason_code="cancelled"))
        return snapshot["metadata"]["swap"]
    source = model_profile(metadata["model_profile_ref"]["id"])
    try:
        # A cross-provider target gets the model-independent projection:
        # source-only continuations stay in canonical records but leave
        # the request.
        target_context = (target.get("harness_configuration") or {}).get("context")
        wire_map: dict = {}
        invocation = _project(
            snapshot, store,
            target_provider=(target["provider"]
                             if target["provider"] != source["provider"]
                             else None),
            wire_map=wire_map, context=target_context,
            planning=_plan_enabled(target))
        mode = describe(credential_id, root=root)["mode"]
        counted = count_tokens(to_model_id, invocation, credential_id,
                               mode=mode, base_url=base_url, root=root)
        if (target_context is not None
                and counted >= target_context["window_tokens"]
                * target_context["soft_permille"] // 1000):
            # The target's own stage-1 reduction runs inside the fence; a
            # still-oversized request blocks the switch. A `distill`
            # outcome cannot be resolved inside the swap fence — stage 2
            # commits a summary, and the fence holds exactly one atomic
            # transition — so the switch blocks honestly instead.
            invocation, _, reduced, selection = _reduce_request(
                snapshot, store, invocation, wire_map, target_context,
                model_id=to_model_id, credential_id=credential_id, mode=mode,
                base_url=base_url, root=root)
            if selection is not None and selection["outcome"] == "distill":
                raise ProviderError(
                    "the projected request needs distillation before it "
                    "fits %s" % to_model_id,
                    reason="context_not_representable")
            if reduced is not None:
                counted = reduced
        if counted > target["usable_window_tokens"]:
            raise ProviderError(
                "the projected request needs %d tokens; %s admits %d"
                % (counted, to_model_id, target["usable_window_tokens"]),
                reason="context_window")
    except ProviderError as exc:
        snapshot = _commit_swap(
            store, snapshot, dict(base, status="blocked",
                                  reason_code=exc.reason))
        return snapshot["metadata"]["swap"]
    except InvalidSnapshot:
        snapshot = _commit_swap(
            store, snapshot, dict(base, status="blocked",
                                  reason_code="invalid_projection"))
        return snapshot["metadata"]["swap"]
    projection = _artifact("artifact-swap-projection-%d" % base["to_epoch"],
                           PROJECTION_MEDIA, invocation)
    settled = dict(base, projection_ref=projection.reference)
    snapshot = _commit_swap(store, snapshot,
                            dict(settled, status="committed"),
                            rebind=True, artifacts=(projection,))
    try:
        snapshot = _commit_swap(store, snapshot,
                                dict(settled, status="completed"))
    except Exception:
        snapshot = _commit_swap(
            store, snapshot, dict(settled, status="failed_after_commit",
                                  reason_code="reentry_commit_failed"))
    return snapshot["metadata"]["swap"]


def swap_resolve(store, session_id):
    """Settle a non-completed swap record whose coordinator is gone.

    The action is deterministic — the binding stays wherever truth left
    it, never rolled back:

    - `preparing`: the fence was installed but nothing rebound — the
      record aborts, then the slot releases.
    - `committed` / `failed_after_commit`: the epoch and profile already
      rebinded durably; completing the record is the honest settlement.
    - `blocked` / `aborted`: the source binding never moved — the slot
      releases so the session continues on the source model.

    Every settle is a coordinator commit, so a live writer racing it
    conflicts rather than being silently overridden. Returns the action
    taken: `released`, `completed` or `none`.
    """
    snapshot = store.get(session_id)
    swap = snapshot["metadata"]["swap"]
    if swap is None or swap["status"] == "completed":
        return "none"
    if swap["status"] in ("committed", "failed_after_commit"):
        _commit_swap(store, snapshot, dict(swap, status="completed"))
        return "completed"
    if swap["status"] == "preparing":
        snapshot = _commit_swap(
            store, snapshot,
            dict(swap, status="aborted", reason_code="coordinator_lost"))
    # blocked/aborted (and a just-aborted prepare): the source binding
    # still holds — release the slot.
    _commit_swap(store, snapshot, None)
    return "released"


def step(store, session_id, credential_id, *, base_url=None, root=None):
    """One admitted model turn: project → count → dispatch → commit.

    The commit's compare-and-set on version and epoch means a step raced by
    another writer commits nothing; a provider failure commits nothing. The
    returned record is the bound admission result plus the new state version.
    """
    snapshot = store.get(session_id)
    if snapshot["schema_version"] != 1:
        raise InvalidSnapshot("Only canonical sessions accept inference steps")
    _fence_swap(snapshot)
    model_id = snapshot["metadata"]["model_profile_ref"]["id"]
    profile_ = model_profile(model_id)
    provider = profile_["provider"]
    context = (profile_.get("harness_configuration") or {}).get("context")
    # Provider-native continuations stay recorded but never reach a wire
    # their provider did not author — a swapped session drops the source
    # model's opaque blocks from every later request.
    wire_map: dict = {}
    invocation = _project(snapshot, store, target_provider=provider,
                          wire_map=wire_map, context=context,
                          planning=_plan_enabled(profile_))
    mode = describe(credential_id, root=root)["mode"]
    counted = count_tokens(model_id, invocation, credential_id, mode=mode,
                           base_url=base_url, root=root)
    evidence = None
    # Bounded: at most one distillation commits per step. A second `distill`
    # outcome means the fresh summary did not fit either, so admission fails.
    for _round in range(2):
        if (context is None
                or counted < context["window_tokens"]
                * context["soft_permille"] // 1000):
            break
        invocation, evidence, reduced, selection = _reduce_request(
            snapshot, store, invocation, wire_map, context,
            model_id=model_id, credential_id=credential_id, mode=mode,
            base_url=base_url, root=root)
        if reduced is not None:
            counted = reduced
        if selection["outcome"] != "distill":
            break
        if _round == 1:
            raise ProviderError(
                "The projection still needs distillation after one summary",
                reason="context_not_representable")
        snapshot = _distill_range(
            store, snapshot, selection["distill_turns"], wire_map,
            model_id=model_id, credential_id=credential_id, mode=mode,
            base_url=base_url, root=root)
        # The summary commit moved the session forward: re-project and
        # recount on the fresh state before the loop re-selects.
        wire_map = {}
        invocation = _project(snapshot, store, target_provider=provider,
                              wire_map=wire_map, context=context,
                              planning=_plan_enabled(profile_))
        counted = count_tokens(model_id, invocation, credential_id, mode=mode,
                               base_url=base_url, root=root)
    record = admit(model_id, credential_id, invocation,
                   model_epoch=snapshot["model_epoch"], counted=counted,
                   base_url=base_url, root=root)
    if evidence is not None:
        record["context"] = evidence
    elif context is not None:
        # Even an unchanged projection records which elision marks applied.
        record["context"] = {"outcome": "unchanged",
                             "elided": sorted(_elided_operations(snapshot, store)),
                             "total_tokens": counted,
                             "projected_tokens": counted}

    sequence = snapshot["conversation"]["through_sequence"] + 1
    artifacts = []
    extensions = list(snapshot["metadata"]["provider_extensions"])
    blocks = []
    operations = list(snapshot["metadata"]["operations"])
    operation_ids = []
    for index, block in enumerate(record["blocks"]):
        if block["type"] == "opaque":
            artifact = _artifact("artifact-opaque-%04d-%d" % (sequence, index),
                                 JSON_MEDIA, block["blob"])
            artifacts.append(artifact)
            extensions.append({
                "source_profile_ref": snapshot["metadata"]["model_profile_ref"],
                "kind": "opaque_continuation", "portability": "source_profile_only",
                "content_ref": artifact.reference})
            blocks.append({"type": "opaque", "provider": block["provider"],
                           "artifact_id": artifact.artifact_id})
        else:
            if block["type"] == "tool_call":
                try:
                    arguments = json.loads(block["arguments"])
                except (ValueError, TypeError) as exc:
                    raise InvalidSnapshot("The provider sent malformed tool arguments") from exc
                block = {"type": "tool_call", "id": block["id"],
                         "name": block["name"], "input": arguments}
                operation_id = _operation_id(sequence, block["id"])
                argument = _artifact("artifact-args-%s" % operation_id,
                                     JSON_MEDIA, block["input"])
                artifacts.append(argument)
                operations.append({
                    "operation_id": operation_id, "tool_name": block["name"],
                    "codec_version": 1, "state": "proposed",
                    "arguments_ref": argument.reference, "result_ref": None,
                    "origin_model_epoch": snapshot["model_epoch"],
                    "owner_ref": snapshot["run_id"], "owner_generation": 1,
                    "approval_ref": None, "dispatch_record_ref": None,
                    "resource_ids": []})
                operation_ids.append(operation_id)
            blocks.append(block)
    content = _artifact("artifact-message-%04d" % sequence, ASSISTANT_MEDIA,
                        {"invocation": record, "blocks": blocks})
    artifacts.append(content)
    document = dict(snapshot)
    document["state_version"] = snapshot["state_version"] + 1
    conversation = dict(snapshot["conversation"])
    conversation["through_sequence"] = sequence
    conversation["messages"] = snapshot["conversation"]["messages"] + [{
        "message_id": "message-%04d" % sequence, "event_sequence": sequence,
        "role": "assistant", "trust": "model_output",
        "source_ref": {"id": record["invocation_id"], "version": 1},
        "content_ref": content.reference, "operation_ids": operation_ids}]
    document["conversation"] = conversation
    metadata = dict(snapshot["metadata"])
    metadata["provider_extensions"] = extensions
    metadata["operations"] = operations
    metadata["invocation_refs"] = (snapshot["metadata"]["invocation_refs"]
                                 + [{"id": record["invocation_id"], "version": 1}])
    document["metadata"] = metadata
    receipt = store.commit(document, expected_version=snapshot["state_version"],
                           expected_epoch=snapshot["model_epoch"],
                           idempotency_key=record["invocation_id"],
                           artifacts=artifacts)
    return {"invocation": record, "state_version": receipt.snapshot["state_version"],
            "snapshot": receipt.snapshot}


# --- the turn loop -----------------------------------------------------------

_PAUSE_REASONS = {"usage_limit", "authentication"}


def _pending(snapshot):
    # An awaiting_approval operation also owes the model a result — stepping
    # past it would spend a billed call re-asking for what is parked.
    return [op["operation_id"] for op in snapshot["metadata"]["operations"]
            if op["state"] in ("proposed", "awaiting_approval")]


def _tokens_spent(store, snapshot):
    """Billed tokens across committed turns: counted input + reported output."""
    spent = 0
    for message in snapshot["conversation"]["messages"]:
        if message["role"] != "assistant":
            continue
        blob = json.loads(store.get_artifact(snapshot["session_id"],
                                             message["content_ref"]))
        invocation = blob["invocation"]
        spent += invocation.get("counted_input_tokens") or 0
        spent += (invocation.get("usage") or {}).get("output_tokens") or 0
    # Distillation calls bill too but leave no assistant message; each
    # summary artifact embeds the invocation record that produced it, and
    # replaced summaries keep their artifacts for exactly this accounting.
    for blob in store.artifacts_by_media(snapshot["session_id"], SUMMARY_MEDIA):
        record = json.loads(blob).get("distilled_by") or {}
        spent += record.get("counted_input_tokens") or 0
        spent += (record.get("usage") or {}).get("output_tokens") or 0
    return spent


def budget_descriptor(store, snapshot):
    """The session's pinned budget record, or {} when none was declared."""
    ref = snapshot["metadata"]["budget_ref"]
    if ref["id"] == "none":
        return {}
    resource = next((r for r in snapshot["metadata"]["resources"]
                     if r["resource_id"] == ref["id"]), None)
    if resource is None:
        raise InvalidSnapshot("The budget_ref record is missing")
    return json.loads(store.get_artifact(snapshot["session_id"],
                                         resource["descriptor_ref"]))


def _budget_cap(store, snapshot, key):
    return budget_descriptor(store, snapshot).get(key)


def drive(store, session_id, credential_id, *, max_steps=16, base_url=None, root=None):
    """Drive admitted turns until the loop must stop; never silently loop.

    `completed` — the model finished (stop_reason end, refusal or
    max_output). `awaiting_dispatch` — proposals are recorded and waiting on
    the tool gate; looping again without results would only re-ask. `paused`
    — usage limit or expired sign-in; resuming later replays the committed
    state. `stopped` — the step or token budget was reached. `failed` —
    anything else.
    Provider and commit failures commit nothing, so a paused or failed run
    restarts from the last committed turn.
    """
    steps = 0
    while True:
        snapshot = store.get(session_id)
        pending = _pending(snapshot)
        if pending:
            return {"outcome": "awaiting_dispatch", "steps": steps,
                    "pending_operations": pending}
        if len(snapshot["metadata"]["invocation_refs"]) >= max_steps:
            return {"outcome": "stopped", "reason_code": "step_limit", "steps": steps}
        try:
            max_tokens = _budget_cap(store, snapshot, "max_tokens")
            if (max_tokens is not None
                    and _tokens_spent(store, snapshot) >= max_tokens):
                return {"outcome": "stopped", "reason_code": "token_limit",
                        "steps": steps}
            outcome = step(store, session_id, credential_id,
                           base_url=base_url, root=root)
        except CredentialUnavailable as exc:
            return {"outcome": "paused", "reason_code": "authentication_required",
                    "steps": steps, "detail": str(exc)}
        except ProviderError as exc:
            if exc.reason in _PAUSE_REASONS:
                return {"outcome": "paused", "reason_code": exc.reason,
                        "steps": steps, "detail": str(exc)}
            return {"outcome": "failed", "reason_code": exc.reason,
                    "steps": steps, "detail": str(exc)}
        except (InvalidSnapshot, NotFound, Conflict) as exc:
            return {"outcome": "failed",
                    "reason_code": getattr(exc, "code", "invalid_snapshot"),
                    "steps": steps, "detail": str(exc)}
        steps += 1
        if outcome["invocation"]["stop_reason"] == "tool_calls":
            return {"outcome": "awaiting_dispatch", "steps": steps,
                    "pending_operations": _pending(outcome["snapshot"])}
        return {"outcome": "completed",
                "stop_reason": outcome["invocation"]["stop_reason"], "steps": steps}


def record_denial(store, session_id, operation_id, *, call_id, reason,
                  notice=None, decision_ref="policy-gate", idempotency_key=None):
    """Commit a policy denial: proposed → failed with the denial as result.

    The denial text is the operation's result artifact and the next tool
    message, so the model observes it like any other outcome.
    """
    snapshot = store.get(session_id)
    operations = {op["operation_id"]: op for op in snapshot["metadata"]["operations"]}
    operation = operations.get(operation_id)
    if operation is None:
        raise NotFound("Unknown operation %s" % operation_id)
    if operation["state"] not in ("proposed", "awaiting_approval"):
        raise Conflict("Only an undecided operation can be denied")
    blocks = ([{"type": "text", "text": notice}] if notice else []) + [
        {"type": "text", "text": reason}]
    blob = _artifact("artifact-denial-%s" % operation_id, TOOL_MEDIA,
                     {"call_id": call_id, "outcome": "denied", "blocks": blocks})
    sequence = snapshot["conversation"]["through_sequence"] + 1
    document = dict(snapshot)
    document["state_version"] = snapshot["state_version"] + 1
    metadata = dict(snapshot["metadata"])
    metadata["operations"] = [dict(op, state="failed", result_ref=blob.reference)
                              if op["operation_id"] == operation_id else op
                              for op in snapshot["metadata"]["operations"]]
    document["metadata"] = metadata
    conversation = dict(snapshot["conversation"])
    conversation["through_sequence"] = sequence
    conversation["messages"] = snapshot["conversation"]["messages"] + [{
        "message_id": "message-%04d" % sequence, "event_sequence": sequence,
        "role": "tool", "trust": "tool_output",
        "source_ref": {"id": decision_ref, "version": 1},
        "content_ref": blob.reference, "operation_ids": [operation_id]}]
    document["conversation"] = conversation
    receipt = store.commit(document, expected_version=snapshot["state_version"],
                           expected_epoch=snapshot["model_epoch"],
                           idempotency_key=idempotency_key or "deny-%s" % operation_id,
                           artifacts=[blob])
    return {"snapshot": receipt.snapshot, "operation_id": operation_id}


_RESULT_PATH = {"proposed": ["authorized", "dispatched", "running"],
                "authorized": ["dispatched", "running"],
                "dispatched": ["running"], "running": []}


def record_tool_result(store, session_id, operation_id, *, succeeded, blocks,
                       call_id, dispatch_record_ref, idempotency_key=None, extra=None):
    """Commit a tool operation's outcome and its tool message.

    The operation walks its legal chain to the terminal state in one commit
    per state — evidence is never fast-forwarded. `blocks` is the canonical
    result content (text blocks for now); `call_id` pairs the result with
    the model's call when the next turn projects it.
    """
    snapshot = store.get(session_id)
    operations = {op["operation_id"]: op for op in snapshot["metadata"]["operations"]}
    operation = operations.get(operation_id)
    if operation is None:
        raise NotFound("Unknown operation %s" % operation_id)
    path = _RESULT_PATH.get(operation["state"])
    if path is None:
        raise Conflict("Operation %s is already terminal" % operation_id)
    sequence = snapshot["conversation"]["through_sequence"] + 1
    blob = _artifact("artifact-result-%s" % operation_id, TOOL_MEDIA,
                     {"call_id": call_id, "blocks": blocks, **(extra or {})})
    for state in path:
        document = dict(snapshot)
        document["state_version"] = snapshot["state_version"] + 1
        metadata = dict(snapshot["metadata"])
        metadata["operations"] = [dict(op, state=state) if op["operation_id"] == operation_id
                                  else op for op in snapshot["metadata"]["operations"]]
        if state == "dispatched":
            metadata["operations"] = [dict(op, dispatch_record_ref=dispatch_record_ref)
                                      if op["operation_id"] == operation_id else op
                                      for op in metadata["operations"]]
        document["metadata"] = metadata
        receipt = store.commit(document, expected_version=snapshot["state_version"],
                               expected_epoch=snapshot["model_epoch"],
                               idempotency_key=(idempotency_key or
                                                "result-%s" % operation_id) + "-" + state)
        snapshot = receipt.snapshot
    document = dict(snapshot)
    document["state_version"] = snapshot["state_version"] + 1
    metadata = dict(snapshot["metadata"])
    final = "succeeded" if succeeded else "failed"
    metadata["operations"] = [dict(op, state=final, result_ref=blob.reference)
                              if op["operation_id"] == operation_id else op
                              for op in snapshot["metadata"]["operations"]]
    plan_artifacts = []
    if final == "succeeded" and operation["tool_name"] == PLAN_TOOL:
        # The accepted list becomes an immutable version bound to this
        # operation and the epoch that produced it; an invalid list at this
        # point is corruption — the executor already validated it — so the
        # commit refuses rather than storing a malformed record.
        arguments = json.loads(store.get_artifact(
            session_id, operation["arguments_ref"]))
        steps = validate_plan(arguments.get("steps")
                              if type(arguments) is dict else None)
        plan = _artifact("artifact-plan-%s" % operation_id, PLAN_MEDIA,
                         {"steps": steps})
        previous = metadata.get("plan")
        metadata["plan"] = {
            "version": (previous["version"] if previous else 0) + 1,
            "current_ref": plan.reference,
            "digest": plan_digest(steps),
            "operation_ref": {"id": operation_id, "version": 1},
            "model_epoch": snapshot["model_epoch"]}
        plan_artifacts.append(plan)
    document["metadata"] = metadata
    conversation = dict(snapshot["conversation"])
    conversation["through_sequence"] = sequence
    conversation["messages"] = snapshot["conversation"]["messages"] + [{
        "message_id": "message-%04d" % sequence, "event_sequence": sequence,
        "role": "tool", "trust": "tool_output",
        "source_ref": {"id": dispatch_record_ref, "version": 1},
        "content_ref": blob.reference, "operation_ids": [operation_id]}]
    document["conversation"] = conversation
    receipt = store.commit(document, expected_version=snapshot["state_version"],
                           expected_epoch=snapshot["model_epoch"],
                           idempotency_key=(idempotency_key or
                                            "result-%s" % operation_id) + "-final",
                           artifacts=[blob] + plan_artifacts)
    return {"snapshot": receipt.snapshot, "operation_id": operation_id, "state": final}
