# Session-owned inference

2026-05, built-in agent A1, work in progress.

`harness_runtime.session_inference` makes model calls belong to canonical
session state. A step reads one consistent snapshot, rebuilds the provider
request from durable records alone, admits it through the counting gate
(`inference-admission.md`), and commits the result as new canonical records
under the state-version and model-epoch compare-and-set.

## What is implemented

- `create(store, task_id, run_id, task_request, instructions, model_id,
  tools=…)` opens a schema-v1 session: the task request is message 1,
  instructions are protected verbatim records, the declared tool list is an
  `opaque` runtime-owned resource whose descriptor blob pins the exact
  definitions, and `model_profile_ref` names a pinned profile — sessions
  cannot address unevaluated models.
- `step(store, session_id, credential_id)` runs one turn:
  project → count → dispatch → commit.
- Projection is total: instructions text, user text, assistant blocks,
  tool results, the tool registry and provider continuations all come back
  out of content-addressed artifacts. Nothing is cached or remembered
  outside the store.
- Recording: the assistant turn's artifact carries its normalized blocks
  *and* the full invocation evidence (counted tokens, usage, provider
  request ID, credential profile/mode, epoch) — bound to the message and
  to `invocation_refs`. Opaque continuations are split into
  `provider_extensions` (`opaque_continuation`, `source_profile_only`)
  and stored as placeholders in the message; projection splices them back
  verbatim. Each tool call becomes a `proposed` operation owned by the run
  (generation 1) with its arguments as a blob — recorded, never executed.
- Fencing: the commit carries `expected_version` and `expected_epoch`; a
  raced or provider-failed step commits nothing. Operation IDs derive
  from (turn, call_id) so repeated provider call IDs cannot collide.
- `drive(store, session_id, credential_id, max_steps=…)` is the turn loop.
  It returns an honest outcome instead of looping silently:
  `completed` (model stopped: end, refusal or max_output),
  `awaiting_dispatch` (proposals wait on the tool gate — stepping again
  without results would only re-ask, so the loop refuses),
  `paused` (`usage_limit` or `authentication_required` — committed state
  replays on resume), `stopped` (`step_limit` — the limit counts the
  session's committed `invocation_refs`, so it survives restarts) and
  `failed` (other provider or snapshot errors). Nothing paused or failed
  commits anything, so a `drive` call is always resumable.
- `record_tool_result(store, session_id, operation_id, succeeded, blocks,
  call_id, dispatch_record_ref)` commits a tool outcome the legal way:
  the operation walks its state chain one commit at a time
  (proposed → authorized → dispatched → running → succeeded/failed),
  gets its dispatch record at `dispatched`, and the result blob lands as
  both `result_ref` and the next `tool` message — which the following
  step projects as a `function_call_output`/`tool_result`.
- `create` also accepts `policy`: the gate descriptor (`read_root`,
  `requires_approval`) is pinned as an opaque `resource-policy` record
  referenced by `metadata.policy_ref`, so the gate's rules are as stable
  as the tool registry.
- `record_denial(store, session_id, operation_id, call_id, reason,
  notice, decision_ref)` commits a policy denial in one step:
  `proposed → failed` with the denial blob (`outcome: denied`, optional
  repetition notice block) as result and tool message. Denials are
  observations, not silences.
- `swap_model(store, session_id, to_model_id, credential_id, swap_id=…)`
  is the switch coordinator. `preparing` installs the inference fence
  with the source binding intact; the target profile's own counting
  endpoint validates the projected request; `committed` rebinds profile
  and epoch in one compare-and-set, with the validated request preserved
  as the swap's `projection_ref` artifact; `completed` releases the slot.
  `blocked`/`aborted` keep the source binding, `failed_after_commit`
  keeps the target — every terminal outcome releases the slot and keeps
  its fence until a recorded recovery action exists.
- Switch projection is provider-aware: a cross-provider target receives
  the request without `source_profile_only` continuations (the canonical
  records keep them — only the wire shape drops them), and `step` applies
  the same rule for every later turn under the new binding. Same-provider
  switches keep continuations verbatim.
- `commit_swap` on the session store is the only write path allowed to
  change `model_epoch`, `model_profile_ref` or `metadata.swap`; ordinary
  commits still refuse model-binding changes.

## Verified

- 11 tests (`tests/test_session_inference.py`) against the stub provider
  and a real SQLite store: create/reload validity; a committed turn with
  its proposal and evidence; the second step replaying the reasoning blob
  byte-for-byte; tool registry projection; a tool result appended through
  the legal operation chain projecting as `function_call_output`;
  `usage_limit` and a raced commit each committing nothing; wrong-provider
  credential refusal before the network; an Anthropic session end to end.
- `drive` verified: text turn completes; proposals stop the loop and a
  re-entry makes no network call; `usage_limit` pauses with state_version
  unchanged and resume replays committed state; the step limit fires on
  committed invocation count; `record_tool_result` refuses a second
  result on a terminal operation and lets the next turn continue.
- `swap_model` verified: an OpenAI→Anthropic switch rebinds epoch and
  profile in one commit, preserves the validated request as
  `projection_ref`, drives a real turn under the new epoch, and a stale
  writer holding the old epoch is refused; a target window too small for
  the projection ends `blocked` with the source binding intact and the
  fence holding; a switch-back is a new swap advancing one more epoch;
  same-profile and unknown targets conflict before any network call.
- No secret material appears in snapshots, artifacts or events.

## Honest limits

- Runs now own sessions via `harness run --fixture agent`
  (agent-runs.md); sessions are still not created outside a run.
- `drive` can only advance one turn per call; the A2 gate
  (`agent_gate`, see agent-runs.md) feeds it results from
  `record_tool_result` and `record_denial` between calls.
- `usage_limit` pauses the loop; `agent_run` turns that into a bounded
  real pause (30 s × 4) before failing honestly.
- A raced step may dispatch twice before its commit is refused — the
  single-writer run loop will serialize this; the record keeps honesty
  (two billed calls produce at most one committed turn).
- Model switching now runs the coordinator above — `requested` and
  `draining` phases are elided (the run consumes requests only at a turn
  boundary where nothing is in flight). The interrupted-coordinator and
  fenced-terminal recovery paths are fail-closed but not yet replayable:
  a swap stuck in a holding phase, or a terminal fence, needs a recorded
  recovery action that does not exist yet. `agent-runs.md` covers the
  task-facing request path.
