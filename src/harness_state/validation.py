"""Canonical shape and the cross-record invariants supported by this slice.

This is not an authorization engine or a validator of a summary's meaning.
External configuration, approval, and invocation references remain opaque.
"""

import json
import re
from datetime import datetime
from functools import lru_cache
from importlib.resources import files

from jsonschema import Draft202012Validator, FormatChecker

from .errors import InvalidSnapshot

MAX_COUNTER = 9007199254740991
ARTIFACT_KEYS = {"id", "sha256", "media_type", "byte_length"}


def canonical_json(value):
    """Reject Python-only values instead of silently coercing them into JSON."""
    def check(item):
        if type(item) is dict:
            if any(type(key) is not str for key in item):
                raise InvalidSnapshot("JSON object keys must be strings")
            for child in item.values():
                check(child)
        elif type(item) is list:
            for child in item:
                check(child)
        elif item is not None and type(item) not in (str, int, bool):
            raise InvalidSnapshot("Canonical records require JSON values and integer numbers")

    check(value)
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False,
                          sort_keys=True, separators=(",", ":"))
        text.encode("utf-8")
        return text
    except (TypeError, ValueError, UnicodeError) as exc:
        raise InvalidSnapshot("Record cannot be encoded as canonical UTF-8 JSON") from exc


@lru_cache(maxsize=2)
def schema_validator(version=1):
    if type(version) is not int or version not in (1, 2):
        raise InvalidSnapshot("Unsupported snapshot schema version")
    schema = json.loads(files("harness_state").joinpath(
        "session-state.v%d.schema.json" % version).read_text(encoding="utf-8"))
    if version == 2:
        Draft202012Validator.check_schema(schema)
        return Draft202012Validator(schema)
    checker = FormatChecker()
    timestamp_pattern = re.compile(schema["$defs"]["timestamp"]["pattern"])

    @checker.checks("date-time")
    def valid_timestamp(value):
        if not isinstance(value, str):
            return True
        if timestamp_pattern.fullmatch(value) is None:
            return False
        try:
            # Validate calendar components without Python-version-dependent ISO
            # parsing. The schema checks 0–9 fractional digits; preserve them
            # verbatim instead of rounding to datetime's microsecond precision.
            datetime(int(value[:4]), int(value[5:7]), int(value[8:10]),
                     int(value[11:13]), int(value[14:16]), int(value[17:19]))
            return True
        except ValueError:
            return False

    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=checker)


def validate_reference(reference):
    canonical_json(reference)
    root = schema_validator().schema
    validator = Draft202012Validator({
        "$defs": root["$defs"], "$ref": "#/$defs/artifactRef"
    })
    if not validator.is_valid(reference):
        raise InvalidSnapshot("Invalid artifact reference")


def artifact_references(value):
    if isinstance(value, dict):
        if set(value) == ARTIFACT_KEYS:
            yield value
        else:
            for child in value.values():
                yield from artifact_references(child)
    elif isinstance(value, list):
        for child in value:
            yield from artifact_references(child)


def _unique(items, field):
    indexed = {item[field]: item for item in items}
    if len(indexed) != len(items):
        raise InvalidSnapshot("Duplicate " + field)
    return indexed


def _ref_key(ref):
    return (ref["id"], ref["version"])


def _error_leaves(error):
    if error.context:
        for child in error.context:
            yield from _error_leaves(child)
    else:
        yield error


def validate_snapshot(snapshot):
    """Return a detached snapshot after shape and local semantic validation."""
    document = json.loads(canonical_json(snapshot))
    if type(document) is not dict:
        raise InvalidSnapshot("Expected a snapshot object")
    version = document.get("schema_version")
    if type(version) is not int or version not in (1, 2):
        raise InvalidSnapshot("Unsupported snapshot schema version")
    error = next(schema_validator(version).iter_errors(document), None)
    if error is not None:
        # Nullable objects use oneOf. Report the actual failing field, not the
        # parent union or the alternative branch's "not null" diagnostic.
        error = max(_error_leaves(error), key=lambda item: len(item.absolute_path))
        # Do not include rejected values; they may contain sensitive input.
        path = "/" + "/".join(str(part) for part in error.absolute_path)
        raise InvalidSnapshot("Schema violation at " + path + " (" + error.validator + ")")
    metadata = document["metadata"]
    conversation = document["conversation"]
    if document["schema_version"] == 2:
        if metadata["task_control_cursor"]["task_id"] != document["task_id"]:
            raise InvalidSnapshot("Diagnostic checkpoint references another task")
        return document
    _unique(document["instructions"], "instruction_id")
    _unique(conversation["messages"], "message_id")
    operations = _unique(metadata["operations"], "operation_id")
    resources = _unique(metadata["resources"], "resource_id")
    approvals = _unique(metadata["approval_refs"], "id")
    _unique(metadata["invocation_refs"], "id")

    for operation in operations.values():
        if operation["origin_model_epoch"] > document["model_epoch"]:
            raise InvalidSnapshot("Operation originates from a future model epoch")
        if operation["approval_ref"] is not None and operation["approval_ref"] not in approvals:
            raise InvalidSnapshot("Operation references an absent approval")
        if operation["state"] in {"proposed", "awaiting_approval", "authorized", "superseded"}:
            if operation["dispatch_record_ref"] is not None:
                raise InvalidSnapshot("Undispatched operation has a dispatch record")
        if operation["state"] not in {"succeeded", "failed", "cancelled", "unknown"}:
            if operation["result_ref"] is not None:
                raise InvalidSnapshot("Unfinished operation has a terminal result")
        for resource_id in operation["resource_ids"]:
            resource = resources.get(resource_id)
            if resource is None:
                raise InvalidSnapshot("Operation references an absent resource")
            if (operation["owner_ref"], operation["owner_generation"]) != (
                    resource["owner_ref"], resource["owner_generation"]):
                raise InvalidSnapshot("Operation and resource ownership differ")

    previous_sequence = -1
    proposed: set[str] = set()
    results: set[str] = set()
    for message in conversation["messages"]:
        sequence = message["event_sequence"]
        if not previous_sequence < sequence <= conversation["through_sequence"]:
            raise InvalidSnapshot("Conversation sequences must increase within the cursor")
        previous_sequence = sequence
        ids = set(message["operation_ids"])
        if not ids <= operations.keys():
            raise InvalidSnapshot("Message references an absent operation")
        if message["role"] == "user" and ids:
            raise InvalidSnapshot("User content cannot declare runtime tool operations")
        if message["role"] == "assistant":
            if ids & proposed:
                raise InvalidSnapshot("Operation is proposed by more than one message")
            proposed.update(ids)
        if message["role"] == "tool":
            if not ids <= proposed or ids & results:
                raise InvalidSnapshot("Tool result lacks a unique preceding proposal")
            if any(operations[op]["result_ref"] is None for op in ids):
                raise InvalidSnapshot("Tool result has no recorded result artifact")
            results.update(ids)

    summary = conversation["summary"]
    if summary is not None:
        start, end = summary["source_from_sequence"], summary["source_through_sequence"]
        if not start <= end <= conversation["through_sequence"]:
            raise InvalidSnapshot("Summary coverage is outside retained conversation")
        covered = {_ref_key(m["source_ref"]) for m in conversation["messages"]
                   if start <= m["event_sequence"] <= end}
        if not covered or covered != {_ref_key(ref) for ref in summary["source_refs"]}:
            raise InvalidSnapshot("Summary sources must match the covered message records")
        # required_fact_refs describes evidence used when this summary was
        # produced. A future projector resolves current authoritative facts and
        # the missing task-event delta; a stale summary is valid stored history.

    swap = metadata["swap"]
    if swap is not None:
        committed = swap["status"] in {"committed", "completed", "failed_after_commit"}
        if swap["to_epoch"] != swap["from_epoch"] + 1:
            raise InvalidSnapshot("A switch must advance exactly one model epoch")
        if swap["from_profile_ref"] == swap["to_profile_ref"]:
            raise InvalidSnapshot("A switch must identify a different target profile")
        if document["model_epoch"] != swap["to_epoch" if committed else "from_epoch"]:
            raise InvalidSnapshot("Switch and active model epochs differ")
        if metadata["model_profile_ref"] != swap["to_profile_ref" if committed else "from_profile_ref"]:
            raise InvalidSnapshot("Switch and active model profiles differ")
        if swap["base_state_version"] >= document["state_version"]:
            raise InvalidSnapshot("Switch base version must precede the saved state")

    plan = metadata.get("plan")
    if plan is not None:
        if plan["operation_ref"]["id"] not in {op["operation_id"]
                                               for op in metadata["operations"]}:
            raise InvalidSnapshot("A plan version must reference a recorded operation")
        if plan["model_epoch"] > document["model_epoch"]:
            raise InvalidSnapshot("A plan cannot come from a future model epoch")
    return document


OPERATION_TRANSITIONS = {
    "proposed": {"awaiting_approval", "authorized", "failed", "cancelled", "superseded"},
    "awaiting_approval": {"authorized", "failed", "cancelled", "superseded"},
    "authorized": {"dispatched", "failed", "cancelled", "superseded"},
    "dispatched": {"running", "succeeded", "failed", "cancelled", "unknown"},
    "running": {"succeeded", "failed", "cancelled", "unknown"},
    "unknown": {"succeeded", "failed", "cancelled"},
    "succeeded": set(), "failed": set(), "cancelled": set(), "superseded": set(),
}


def validate_transition(previous, current, *, coordinator=False):
    """Validate trusted runtime writes; policy decisions happen before this API.

    `coordinator` marks the switch coordinator's writes: model epoch,
    profile and swap fields may change under its handover protocol.
    Every other rule — identity, append-only conversation, operation
    lifecycle — applies unchanged.
    """
    for key in ("session_id", "task_id", "run_id"):
        if previous[key] != current[key]:
            raise InvalidSnapshot("A session cannot change " + key)
    if current["state_version"] != previous["state_version"] + 1:
        raise InvalidSnapshot("A commit must advance exactly one state version")
    if previous["schema_version"] != current["schema_version"]:
        raise InvalidSnapshot("Snapshot schema changes require a migration; not implemented")
    old, new = previous["metadata"], current["metadata"]
    if current["schema_version"] == 2:
        if (new["task_control_cursor"]["sequence"] != old["task_control_cursor"]["sequence"] + 1
                or new["task_event_id"] == old["task_event_id"]):
            raise InvalidSnapshot("A diagnostic checkpoint must follow its next task event")
        return
    if (previous["model_epoch"] != current["model_epoch"] or
            old["model_profile_ref"] != new["model_profile_ref"] or old["swap"] != new["swap"]):
        if not coordinator:
            raise InvalidSnapshot("Model binding changes require a swap coordinator")
    if previous["instructions"] != current["instructions"]:
        raise InvalidSnapshot("Protected instruction changes require a configuration boundary; not implemented")
    old_plan, new_plan = old.get("plan"), new.get("plan")
    if new_plan is None and old_plan is not None:
        raise InvalidSnapshot("A recorded plan cannot be removed")
    if new_plan is not None and new_plan != old_plan:
        expected = (old_plan["version"] + 1) if old_plan is not None else 1
        if new_plan["version"] != expected:
            raise InvalidSnapshot("A plan update must advance exactly one version")
    before, after = previous["conversation"], current["conversation"]
    if before["summary"] is not None and after["summary"] is not None:
        if before["summary"]["summary_id"] == after["summary"]["summary_id"] and before["summary"] != after["summary"]:
            raise InvalidSnapshot("An existing summary record is immutable; create a new summary")
        if before["summary"] != after["summary"] and before["summary"]["validation_ref"] == after["summary"]["validation_ref"]:
            raise InvalidSnapshot("A replacement summary requires its own validation record")
    if after["through_sequence"] < before["through_sequence"]:
        raise InvalidSnapshot("Conversation cursor cannot move backwards")
    retained = after["messages"][:len(before["messages"])]
    if retained != before["messages"]:
        raise InvalidSnapshot("Recorded conversation is append-only")
    if any(m["event_sequence"] <= before["through_sequence"]
           for m in after["messages"][len(before["messages"]):]):
        raise InvalidSnapshot("New messages must follow the previous conversation cursor")

    old_ops = {op["operation_id"]: op for op in old["operations"]}
    new_ops = {op["operation_id"]: op for op in new["operations"]}
    if not old_ops.keys() <= new_ops.keys():
        raise InvalidSnapshot("Recorded operations cannot be removed")
    immutable = ("tool_name", "codec_version", "arguments_ref", "origin_model_epoch",
                 "owner_ref", "owner_generation", "resource_ids")
    for op_id, operation in new_ops.items():
        prior = old_ops.get(op_id)
        if prior is None:
            if operation["state"] != "proposed" or operation["origin_model_epoch"] != current["model_epoch"]:
                raise InvalidSnapshot("New operations must be proposals from the active epoch")
            continue
        if any(prior[key] != operation[key] for key in immutable):
            raise InvalidSnapshot("An existing operation's identity and ownership are immutable")
        if operation["state"] != prior["state"] and operation["state"] not in OPERATION_TRANSITIONS[prior["state"]]:
            raise InvalidSnapshot("Invalid operation state transition")
        for key in ("dispatch_record_ref", "approval_ref", "result_ref"):
            if prior[key] is not None and prior[key] != operation[key]:
                raise InvalidSnapshot("Recorded operation evidence cannot be replaced")
        if prior["state"] in {"succeeded", "failed", "cancelled", "superseded"} and operation != prior:
            raise InvalidSnapshot("Terminal operations are immutable")

    old_resources = {r["resource_id"]: r for r in old["resources"]}
    new_resources = {r["resource_id"]: r for r in new["resources"]}
    if not old_resources.keys() <= new_resources.keys():
        raise InvalidSnapshot("Recorded resources cannot be removed")
    for resource_id, prior in old_resources.items():
        resource = new_resources[resource_id]
        if any(prior[key] != resource[key] for key in prior if key not in {"state", "checkpoint_ref"}):
            raise InvalidSnapshot("Resource rebinding requires a recovery coordinator; not implemented")
        if prior["state"] == "closed" and resource["state"] != "closed":
            raise InvalidSnapshot("A closed resource cannot become live again")
