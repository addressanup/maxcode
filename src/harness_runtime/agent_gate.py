"""The tool gate: decide proposals, execute allowed tools, commit outcomes.

Every proposed operation crosses this gate before any effect. Decisions and
results land as canonical records: denials fail with an observable denial
blob, approvals park at awaiting_approval, and allowed tools run through the
operation's legal chain. The repetition control replays recorded proposal
history after each outcome, so a restarted loop reaches the same stop.
"""

import hashlib
import json
from pathlib import Path

from harness_agent.repetition import repetition_decision, repetition_notice
from harness_state import InvalidSnapshot

from . import session_inference

# The only tool this gate can execute today. Declaring other tools is legal;
# proposals for them are denied honestly.
EXECUTABLE = {"read_file"}
READ_CAP = 65536
NOTICE_AFTER = 5
STOP_AFTER_FAILURES = 8


def _descriptor(store, snapshot, ref_key):
    ref = snapshot["metadata"][ref_key]
    if ref["id"] == "none":
        return None
    resource = next((r for r in snapshot["metadata"]["resources"]
                     if r["resource_id"] == ref["id"]), None)
    if resource is None:
        raise InvalidSnapshot("The %s record is missing" % ref_key)
    return json.loads(store.get_artifact(snapshot["session_id"],
                                         resource["descriptor_ref"]))


def _call_id(store, snapshot, operation_id):
    """The model's call ID for a proposal: positional in its message's calls."""
    for message in snapshot["conversation"]["messages"]:
        if operation_id not in message["operation_ids"]:
            continue
        document = json.loads(store.get_artifact(
            snapshot["session_id"], message["content_ref"]))
        calls = [block for block in document["blocks"]
                 if block.get("type") == "tool_call"]
        index = message["operation_ids"].index(operation_id)
        return calls[index]["id"]
    raise InvalidSnapshot("No message proposes this operation")


def _outcome_map(store, snapshot):
    """op_id → denied, for operations whose recorded result is a denial."""
    denials = set()
    for message in snapshot["conversation"]["messages"]:
        if message["role"] != "tool":
            continue
        document = json.loads(store.get_artifact(
            snapshot["session_id"], message["content_ref"]))
        if document.get("outcome") == "denied":
            denials.update(message["operation_ids"])
    return denials


def _history(store, snapshot):
    """Recorded proposals in order, with their decided outcomes."""
    denials = _outcome_map(store, snapshot)
    entries = []
    for op in snapshot["metadata"]["operations"]:
        if op["state"] == "proposed":
            continue  # Being decided now; the loop appends its true outcome.
        if op["state"] == "succeeded":
            outcome = "succeeded"
        elif op["state"] == "failed":
            outcome = "denied" if op["operation_id"] in denials else "failed"
        else:
            outcome = "unknown"
        entries.append({"tool": op["tool_name"],
                        "arguments_sha256": hashlib.sha256(store.get_artifact(
                            snapshot["session_id"], op["arguments_ref"])).hexdigest(),
                        "outcome": outcome})
    return entries


def _read_file(store, snapshot, operation, policy):
    """Resolve the read_file proposal: ("ok", text), ("deny"|"error", reason).

    A deny is a policy refusal that never touches the filesystem; an error is
    an executed read that failed — only errors count as failures.
    """
    root = policy.get("read_root")
    if root is None:
        return "deny", "read_file requires a declared read_root"
    arguments = json.loads(store.get_artifact(
        snapshot["session_id"], operation["arguments_ref"]))
    path = arguments.get("path")
    if type(path) is not str:
        return "deny", "read_file needs a path string"
    base = Path(root).resolve()
    target = (base / path).resolve()
    if base != target and base not in target.parents:
        return "deny", "path resolves outside the declared read_root"
    try:
        data = target.read_bytes()
    except OSError as exc:
        return "error", "read failed: %s" % (exc.strerror or exc)
    if len(data) > READ_CAP:
        return "error", "file exceeds the %d byte read cap" % READ_CAP
    try:
        return "ok", data.decode("utf-8")
    except UnicodeDecodeError:
        return "error", "file is not valid UTF-8"


def _await_approval(store, snapshot, operation):
    """Park a proposal at awaiting_approval with its approval record."""
    document = dict(snapshot)
    document["state_version"] = snapshot["state_version"] + 1
    metadata = dict(snapshot["metadata"])
    approval_id = "approval-" + operation["operation_id"]
    metadata["approval_refs"] = snapshot["metadata"]["approval_refs"] + [
        {"id": approval_id, "version": 1}]
    metadata["operations"] = [
        dict(op, state="awaiting_approval", approval_ref=approval_id)
        if op["operation_id"] == operation["operation_id"] else op
        for op in snapshot["metadata"]["operations"]]
    document["metadata"] = metadata
    receipt = store.commit(document, expected_version=snapshot["state_version"],
                           expected_epoch=snapshot["model_epoch"],
                           idempotency_key="approve-%s" % operation["operation_id"])
    return receipt.snapshot


def _authorize(store, snapshot, operation):
    """Record a granted approval: awaiting_approval → authorized."""
    document = dict(snapshot)
    document["state_version"] = snapshot["state_version"] + 1
    metadata = dict(snapshot["metadata"])
    metadata["operations"] = [
        dict(op, state="authorized")
        if op["operation_id"] == operation["operation_id"] else op
        for op in snapshot["metadata"]["operations"]]
    document["metadata"] = metadata
    receipt = store.commit(document, expected_version=snapshot["state_version"],
                           expected_epoch=snapshot["model_epoch"],
                           idempotency_key="grant-%s" % operation["operation_id"])
    return receipt.snapshot


def _resolve(store, snapshot, operation, declared, requires_approval, policy,
             *, approved=False):
    """Decide one proposal before any commit.

    Returns ("awaiting",), ("denied", reason), or ("dispatched", succeeded,
    text) — the read happens here so the repetition decision sees the true
    outcome before the result is recorded. `approved` skips the approval
    check: a granted decision was already the policy check.
    """
    name = operation["tool_name"]
    if name not in declared:
        return "denied", "undeclared tool"
    if not approved and name in requires_approval:
        return "awaiting",
    if name not in EXECUTABLE:
        return "denied", "no executor for this tool"
    status, text = _read_file(store, snapshot, operation, policy)
    if status == "deny":
        return "denied", text
    if status == "error":
        return "dispatched", False, text
    return "dispatched", True, text


def gate_and_dispatch(store, session_id, *, run_id, decisions=None,
                      notice_after=NOTICE_AFTER,
                      stop_after_failures=STOP_AFTER_FAILURES):
    """Decide every proposed operation and execute the authorized ones.

    `decisions` maps approval_id → {"decision", "reason"} or is a callable
    returning that map — a granted proposal re-reads it right before
    authorizing so a revoke that lands first wins. Granted proposals
    authorize and dispatch; denied/revoked ones fail as recorded denials.
    Returns {"executed": [ids], "pending_approval": [ids], "stopped": reason|None}.
    """

    def fetch():
        return decisions() if callable(decisions) else (decisions or {})

    snapshot = store.get(session_id)
    decided = fetch()
    queue = [(op, None) for op in snapshot["metadata"]["operations"]
             if op["state"] == "proposed"]
    queue += [(op, decided[op["approval_ref"]])
              for op in snapshot["metadata"]["operations"]
              if op["state"] == "awaiting_approval" and op["approval_ref"] in decided]
    if not queue:
        return {"executed": [],
                "pending_approval": [op["operation_id"]
                                     for op in snapshot["metadata"]["operations"]
                                     if op["state"] == "awaiting_approval"],
                "stopped": None}
    policy = _descriptor(store, snapshot, "policy_ref") or {}
    declared = _descriptor(store, snapshot, "tool_registry_ref") or []
    declared_names = {tool["name"] for tool in declared}
    requires_approval = set(policy.get("requires_approval") or ())
    history = _history(store, snapshot)
    executed, stopped = [], None
    for operation, source in queue:
        call_id = _call_id(store, snapshot, operation["operation_id"])
        if source is None:
            resolved = _resolve(store, snapshot, operation, declared_names,
                                requires_approval, policy)
        elif source["decision"] in ("denied", "revoked"):
            label = "approval denied" if source["decision"] == "denied" else "approval revoked"
            reason = source.get("reason")
            resolved = ("denied", label + (": " + reason if reason else ""))
        else:
            # Re-read right before authorizing: a revocation that lands
            # first wins; one after dispatch cannot promise reversal.
            latest = fetch().get(operation["approval_ref"]) or source
            if latest["decision"] == "revoked":
                reason = latest.get("reason")
                resolved = ("denied", "approval revoked" + (": " + reason if reason else ""))
            else:
                snapshot = _authorize(store, snapshot, operation)
                resolved = _resolve(store, snapshot, operation, declared_names,
                                    requires_approval, policy, approved=True)
        decision_kind, *detail = resolved
        if decision_kind == "denied":
            outcome = "denied"
        elif decision_kind == "awaiting":
            outcome = "unknown"
        else:
            outcome = "succeeded" if detail[0] else "failed"
        history.append({"tool": operation["tool_name"],
                        "arguments_sha256": hashlib.sha256(store.get_artifact(
                            session_id, operation["arguments_ref"])).hexdigest(),
                        "outcome": outcome})
        decision = repetition_decision(history, notice_after, stop_after_failures)
        notice = (repetition_notice(operation["tool_name"], decision)
                  if decision["action"] == "notice" else None)
        if decision_kind == "awaiting":
            snapshot = _await_approval(store, snapshot, operation)
            continue
        if decision_kind == "denied":
            session_inference.record_denial(
                store, session_id, operation["operation_id"], call_id=call_id,
                reason=detail[0], notice=notice, decision_ref="policy-gate")
        else:
            blocks = ([{"type": "text", "text": notice}] if notice else []) + [
                {"type": "text", "text": detail[1]}]
            session_inference.record_tool_result(
                store, session_id, operation["operation_id"],
                succeeded=detail[0], blocks=blocks, call_id=call_id,
                dispatch_record_ref="dispatch-" + run_id)
            if detail[0]:
                executed.append(operation["operation_id"])
        if decision["action"] == "stop":
            stopped = decision["reason"]
            break
        snapshot = store.get(session_id)
    snapshot = store.get(session_id)
    return {"executed": executed,
            "pending_approval": [op["operation_id"]
                                 for op in snapshot["metadata"]["operations"]
                                 if op["state"] == "awaiting_approval"],
            "stopped": stopped}
