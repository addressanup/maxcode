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

from harness_state import Artifact, InvalidSnapshot
from .inference import admit
from .providers import profile as model_profile

TEXT = "text/plain; charset=utf-8"
ASSISTANT_MEDIA = "application/vnd.maxcode.assistant-message+json"
TOOL_MEDIA = "application/vnd.maxcode.tool-result+json"
JSON_MEDIA = "application/json"
TOOLS_RESOURCE = "resource-tools"


def _artifact(artifact_id, media_type, data):
    if type(data) is str:
        data = data.encode("utf-8")
    elif type(data) is not bytes:
        data = json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return Artifact(artifact_id, media_type, data)


def _text(store, session_id, ref):
    return store.get_artifact(session_id, ref).decode("utf-8")


def _project(snapshot, store):
    """Rebuild the canonical invocation from the snapshot's own records."""
    session_id = snapshot["session_id"]
    instructions = "\n\n".join(
        _text(store, session_id, entry["content_ref"])
        for entry in snapshot["instructions"])
    items = []
    extensions = {e["content_ref"]["id"]: e["content_ref"]
                  for e in snapshot["metadata"]["provider_extensions"]}
    for message in snapshot["conversation"]["messages"]:
        role = message["role"]
        if role == "user":
            items.append({"role": "user", "content": [
                {"type": "text", "text": _text(store, session_id, message["content_ref"])}]})
            continue
        document = json.loads(store.get_artifact(session_id, message["content_ref"]))
        if role == "tool":
            items.append({"type": "tool_result", "call_id": document["call_id"],
                          "content": document["blocks"]})
            continue
        content = []
        for block in document["blocks"]:
            if block.get("type") == "opaque":
                ref = extensions.get(block["artifact_id"])
                if ref is None:
                    raise InvalidSnapshot("An opaque block names no provider extension")
                content.append({"type": "opaque", "provider": block["provider"],
                                "blob": json.loads(store.get_artifact(session_id, ref))})
            else:
                content.append(block)
        items.append({"role": "assistant", "content": content})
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


def create(store, *, task_id, run_id, task_request, instructions, model_id,
           tools=None, session_id=None, idempotency_key=None, refs=None):
    """Open a schema-v1 session: the task request is message 1.

    `instructions` is a list of (authority, text) pairs recorded verbatim as
    protected records; `tools` is the declared tool list, stored as an
    opaque resource's descriptor so later steps rebuild the identical
    request. `refs` supplies the opaque record references (workspace,
    policy, contract, budget); missing ones get explicit `none` placeholders.
    """
    model_profile(model_id)  # sessions pin evaluated profiles only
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
    if tools is not None:
        resources.append({
            "resource_id": TOOLS_RESOURCE, "kind": "opaque",
            "owner_ref": run_id, "owner_generation": 1, "state": "live",
            "recovery_class": "retained_by_owner", "codec_version": 1,
            "descriptor_ref": blob("artifact-tools", JSON_MEDIA, tools),
            "checkpoint_ref": None, "credential_ref": None})
    refs = refs or {}
    snapshot = {
        "schema_version": 1, "session_id": session_id, "task_id": task_id,
        "run_id": run_id, "state_version": 1, "model_epoch": 0,
        "instructions": instruction_records,
        "conversation": {
            "through_sequence": 1,
            "messages": [{
                "message_id": "message-0001", "event_sequence": 1,
                "role": "user", "trust": "user_instruction",
                "source_ref": {"id": "task-request", "version": 1},
                "content_ref": blob("artifact-message-0001", TEXT, task_request),
                "operation_ids": []}],
            "summary": None},
        "metadata": {
            "workspace_ref": refs.get("workspace_ref", placeholder),
            "policy_ref": refs.get("policy_ref", placeholder),
            "completion_contract_ref": refs.get("completion_contract_ref", placeholder),
            "tool_registry_ref": ({"id": TOOLS_RESOURCE, "version": 1} if tools is not None
                                  else placeholder),
            "model_profile_ref": {"id": model_id, "version": 1},
            "budget_ref": refs.get("budget_ref", placeholder),
            "approval_refs": [], "invocation_refs": [],
            "operations": [], "resources": resources, "provider_extensions": [],
            "swap": None},
    }
    store.create(snapshot, artifacts=artifacts,
                 idempotency_key=idempotency_key or "session-create-" + session_id)
    return snapshot


def _operation_id(sequence, call_id):
    return "operation-" + hashlib.sha256(
        ("%d:%s" % (sequence, call_id)).encode("utf-8")).hexdigest()[:16]


def step(store, session_id, credential_id, *, base_url=None, root=None):
    """One admitted model turn: project → count → dispatch → commit.

    The commit's compare-and-set on version and epoch means a step raced by
    another writer commits nothing; a provider failure commits nothing. The
    returned record is the bound admission result plus the new state version.
    """
    snapshot = store.get(session_id)
    if snapshot["schema_version"] != 1:
        raise InvalidSnapshot("Only canonical sessions accept inference steps")
    model_id = snapshot["metadata"]["model_profile_ref"]["id"]
    model_profile(model_id)
    invocation = _project(snapshot, store)
    record = admit(model_id, credential_id, invocation,
                   model_epoch=snapshot["model_epoch"], base_url=base_url, root=root)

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
