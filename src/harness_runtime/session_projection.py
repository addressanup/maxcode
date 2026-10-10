"""Evidence-only operation/resource views of immutable diagnostic checkpoints.

No record in this module is a live handle, command argument bundle or authority
to dispatch, recover, signal or release capacity. Operation identity is derived
from the admitted root resource; adoption does not imply another invocation.
"""

import json
from functools import lru_cache
from importlib.resources import files

from jsonschema import Draft202012Validator

from harness_state import IntegrityError, InvalidSnapshot
from harness_state.validation import canonical_json
from .terminal_state import decode_input


@lru_cache(maxsize=1)
def projection_validator():
    schema = json.loads(files("harness_runtime").joinpath(
        "diagnostic-session-projection.v1.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


@lru_cache(maxsize=2)
def _source_validator(definition="snapshot"):
    schema = json.loads(files("harness_runtime").joinpath(
        "diagnostic-cli.v1.schema.json").read_text(encoding="utf-8"))
    definitions = schema["$defs"]
    # The in-process claim API accepts a nonempty token; the CLI's generated
    # owner-UUID spelling is not a requirement for existing stored checkpoints.
    definitions["processResource"]["properties"]["owner_token"] = {"type": "string", "minLength": 1}
    definitions["snapshot"]["required"] += [
        "session", "workspace", "process_resources", "process_tracking", "execution_scope", "owner_generation"]
    return Draft202012Validator({"$defs": definitions, "$ref": "#/$defs/" + definition})


def validate_checkpoint_event(event, checkpoint, state):
    """Reject broken correspondence even when its foreign keys still resolve."""
    metadata = checkpoint["metadata"]
    if (not _source_validator("event").is_valid(event)
            or event["task_id"] != checkpoint["task_id"] or event["run_id"] != checkpoint["run_id"]
            or event["event_id"] != metadata["task_event_id"]
            or event["sequence"] != metadata["task_control_cursor"]["sequence"]
            or event["payload"]["state_version"] != checkpoint["state_version"]
            or event["payload"].get("session") != state["session"]
            or event["payload"]["run_state"] != state["run_state"]
            or event["payload"]["reason_code"] != state["reason_code"]
            or event["timestamp"] != state["updated_at"]):
        raise IntegrityError("Diagnostic checkpoint has no matching task event")
    terminal = state.get("terminal")
    if event["type"].startswith("terminal."):
        if terminal is None or event["payload"].get("terminal_id") != terminal["terminal_id"]:
            raise IntegrityError("Terminal event has no matching identity")
        if event["type"] == "terminal.eof" and not terminal["eof"]:
            raise IntegrityError("Terminal EOF event has no matching observation")
        if event["type"].startswith("terminal.input_"):
            request = next((r for r in terminal["inputs"]
                            if r["operation_id"] == event["payload"].get("input_id")), None)
            if request is None or request["state"] != event["type"][15:]:
                raise IntegrityError("Terminal input event has no matching outcome")
    elif "terminal_id" in event["payload"] or "input_id" in event["payload"]:
        raise IntegrityError("Unexpected terminal event identity")
    resource_id = event["payload"].get("resource_id")
    process_states = {"process.admitted": "launching", "process.adopted": "running",
                      "process.running": "running", "process.stopping": "stopping",
                      "process.exited": "exited", "process.not_started": "not_started",
                      "process.unknown": "unknown"}
    if resource_id is not None or event["type"] in process_states:
        record = next((r for r in state["process_resources"] if r["resource_id"] == resource_id), None)
        if (record is None or record["state"] != process_states.get(event["type"])
                or (event["type"] == "process.adopted" and record["scope"] != "adopted_child")):
            raise IntegrityError("Diagnostic process event has no matching resource observation")
    if event["type"].startswith("workspace.cleanup_"):
        cleanup = (state["workspace"] or {}).get("cleanup")
        if cleanup is None or event["type"] != "workspace.cleanup_" + cleanup["state"]:
            raise IntegrityError("Cleanup event has no matching durable outcome")


def _operation_state(root):
    if root["state"] != "exited":
        return root["state"]
    if root["reason_code"] == "cancellation_requested":
        return "cancelled"
    return "succeeded" if root["exit_code"] == 0 and root["reason_code"] is None else "failed"


def _validate_terminal(state):
    terminal = state.get("terminal")
    if terminal is None:
        return
    records = [r for r in state["process_resources"] if r["purpose"] == "terminal_fixture"]
    root = records[0] if len(records) == 1 else None
    if (len(records) > 1 or (terminal["process_resource_id"] is None) != (root is None) or
            (root is not None and root["resource_id"] != terminal["process_resource_id"]) or
            (terminal["state"] == "pending" and root is not None) or
            (terminal["state"] in ("launching", "open") and root is None)):
        raise IntegrityError("Terminal identity has no matching process resource")
    inputs = terminal["inputs"]
    if len({r["operation_id"] for r in inputs}) != len(inputs) or sum(r["byte_length"] for r in inputs) > 65536:
        raise IntegrityError("Terminal input history exceeds its identity or byte bounds")
    pending = [r for r in inputs if r["state"] in ("queued", "dispatching")]
    if (len(pending) > 16 or sum(r["byte_length"] for r in pending) > 32768 or
            sum(r["state"] == "dispatching" for r in inputs) > 1 or
            (terminal["state"] in ("closed", "unknown") and pending)):
        raise IntegrityError("Terminal input queue contradicts its terminal state")
    for request in inputs:
        try:
            data = decode_input(request["data_base64"])
        except InvalidSnapshot as exc:
            raise IntegrityError("Invalid recorded terminal bytes") from exc
        status, count, size = request["state"], request["accepted_bytes"], request["byte_length"]
        if (len(data) != size or request["owner_generation"] != state["owner_generation"] or
                (status in ("queued", "rejected") and count != 0) or
                (status == "written" and count != size) or
                (status == "partial" and (count is None or not 0 < count < size)) or
                (status in ("dispatching", "unknown") and count is not None)):
            raise IntegrityError("Terminal input bytes, ownership or write outcome differ")


def project_checkpoint(checkpoint, state):
    """Project already integrity-checked bytes from one read transaction."""
    try:
        canonical_json(state)
    except InvalidSnapshot as exc:
        raise IntegrityError("Invalid diagnostic projection source") from exc
    if not _source_validator().is_valid(state):
        raise IntegrityError("Invalid diagnostic projection source")
    _validate_terminal(state)
    scope = state["execution_scope"]
    expected_tracking = "linux_subreaper" if scope["mode"] == "linux_subreaper" else "direct_children"
    records = state["process_resources"]
    if state["process_tracking"] == "legacy_untracked":
        if records or scope != {"mode": "direct_child", "state": "untracked", "reason_code": None}:
            raise IntegrityError("Untracked legacy execution cannot establish resource or scope evidence")
    elif state["process_tracking"] != expected_tracking:
        raise IntegrityError("Diagnostic tracking and execution scope differ")
    if scope["mode"] == "linux_subreaper" and (
            (scope["state"] in {"pending", "unsupported"} and records)
            or (scope["state"] == "empty" and any(r["state"] not in {"exited", "not_started"} for r in records))):
        raise IntegrityError("Diagnostic scope contradicts its resource observations")
    indexed = {record["resource_id"]: record for record in records}
    if len(indexed) != len(records):
        raise IntegrityError("Duplicate diagnostic resource identity")
    roots = {key: record for key, record in indexed.items() if record["scope"] == "direct_child"}
    groups: dict[str, list[str]] = {key: [] for key in roots}
    resources = []
    seen = set()
    for index, record in enumerate(records):
        if (record["task_id"], record["run_id"], record["owner_token"], record["owner_generation"]) != (
                checkpoint["task_id"], checkpoint["run_id"], state["owner_token"], state["owner_generation"]):
            raise IntegrityError("Diagnostic resource identity or ownership differs")
        root_id = record.get("origin_resource_id", record["resource_id"])
        root = roots.get(root_id)
        if root is None or (root["owner_token"], root["owner_generation"]) != (
                record["owner_token"], record["owner_generation"]):
            raise IntegrityError("Diagnostic descendant has no matching root owner")
        if record["scope"] == "adopted_child" and (scope["mode"] != "linux_subreaper" or root_id not in seen):
            raise IntegrityError("Diagnostic descendant has no Linux execution scope")
        seen.add(record["resource_id"])
        groups[root_id].append(record["resource_id"])
        observed = record["state"]
        resources.append({
            "resource_id": record["resource_id"], "operation_id": "operation:" + root_id,
            "kind": "process", "owner_ref": record["owner_token"],
            "owner_generation": record["owner_generation"], "codec_version": 1,
            "state": {"launching": "unknown", "running": "live", "stopping": "live",
                      "exited": "closed", "not_started": "closed", "unknown": "unknown"}[observed],
            "recovery_class": "retained_by_owner", "owner_loss": "not_recoverable",
            "source_pointer": "/process_resources/%d" % index,
            "descriptor": {"scope": record["scope"], "purpose": record["purpose"],
                           "origin_resource_id": record.get("origin_resource_id"),
                           "command_digest": record["command_digest"], "observed_state": observed,
                           "pid": record["pid"], "exit_code": record["exit_code"],
                           "reason_code": record["reason_code"], "created_at": record["created_at"],
                           "updated_at": record["updated_at"]},
        })
    operations = []
    for resource in resources:
        root = roots.get(resource["resource_id"])
        if root is None:
            continue
        operations.append({
            "operation_id": resource["operation_id"], "root_resource_id": root["resource_id"],
            "tool_name": {"fixture": "diagnostic.counter", "workspace_git": "diagnostic.git",
                          "terminal_fixture": "diagnostic.terminal"}[root["purpose"]],
            "codec_version": 1, "origin_model_epoch": 0,
            "owner_ref": root["owner_token"], "owner_generation": root["owner_generation"],
            "state": _operation_state(root), "outcome_scope": "root_process",
            "arguments": {"availability": "digest_only", "command_digest": root["command_digest"]},
            "exit_code": root["exit_code"], "reason_code": root["reason_code"],
            "resource_ids": groups[root["resource_id"]], "source_pointer": resource["source_pointer"],
        })
    metadata = checkpoint["metadata"]
    projection = {
        "schema_version": 1, "kind": "diagnostic_execution_projection", "evidence_only": True,
        "task_id": checkpoint["task_id"], "run_id": checkpoint["run_id"],
        "session_id": checkpoint["session_id"], "state_version": checkpoint["state_version"],
        "model_epoch": 0, "task_event_id": metadata["task_event_id"],
        "task_control_cursor": metadata["task_control_cursor"], "runtime_state_ref": metadata["runtime_state_ref"],
        "run_state": state["run_state"], "reason_code": state["reason_code"],
        "process_tracking": state["process_tracking"],
        "execution_scope": state["execution_scope"], "operations": operations, "resources": resources,
    }
    if "terminal" in state:
        projection["terminal"] = state["terminal"]
    if not projection_validator().is_valid(projection):
        raise IntegrityError("Invalid diagnostic execution projection")
    return projection
