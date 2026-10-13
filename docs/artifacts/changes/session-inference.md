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
  keeps the target — terminal outcomes release the slot but hold their
  fence until the recorded recovery action settles them.
- `swap_resolve(store, session_id)` is that recovery action. It never
  rolls a binding back: `committed`/`failed_after_commit` records
  complete (the rebound model stands), `preparing` aborts with reason
  `coordinator_lost` then clears the slot, `blocked`/`aborted` clear
  directly. Each settle uses the coordinator-fenced compare-and-set, so
  a racing live writer conflicts rather than being overwritten. The run
  loop calls it at a turn boundary whenever the session still carries a
  non-completed swap, records `model.swap.resolved` on the task, and
  adopts the target credential from the original `model.swap` request
  when the rebind had already landed.
- Switch projection is provider-aware: a cross-provider target receives
  the request without `source_profile_only` continuations (the canonical
  records keep them — only the wire shape drops them), and `step` applies
  the same rule for every later turn under the new binding. Same-provider
  switches keep continuations verbatim.
- `commit_swap` on the session store is the only write path allowed to
  change `model_epoch`, `model_profile_ref` or `metadata.swap`; ordinary
  commits still refuse model-binding changes.
- Working plan: when the active profile enables planning
  (`harness_configuration.plan.enabled`), `create` declares the
  runtime-owned `update_plan` tool alongside the session's tools, and the
  first request carries the plan reminder. A successful `update_plan`
  result commit writes an immutable `metadata.plan` version —
  `{version, current_ref, digest, operation_ref, model_epoch}` — where
  `current_ref` is the validated step list's artifact, the digest is the
  canonical-plan SHA-256, and the record binds the operation and epoch
  that produced it. Every later projection renders the current version
  into the protected instruction prefix labeled with its epoch; it is
  model-proposed context with no authority. The schema rejects removal,
  version jumps and operation references that do not exist; the executor
  is validation-only, so a malformed list fails the operation and records
  nothing.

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
- `swap_resolve` verified: a `blocked` fence refuses `step` until the
  resolve clears it and the source binding drives a clean turn; an
  orphaned `preparing` aborts `coordinator_lost` and releases; an
  orphaned `committed` completes with the target binding already
  durable; `failed_after_commit` completes the same way; resolve is a
  no-op once a swap is `completed` or absent. Run-level: a refused
  switch settles `blocked`, records `model.swap.resolved`
  (`from_status=blocked`, `action=released`), frees the slot, and the
  run continues on the source profile to `inference_completed`.
- Working plan verified: a declared `update_plan` call succeeds through
  the gate and lands `metadata.plan` version 1 bound to its operation and
  epoch; the next request's protected prefix renders the plan with its
  epoch label and drops the reminder; a second update bumps to version 2;
  an invalid list fails the operation and leaves no record; a plan
  recorded under epoch 0 survives an OpenAI→Anthropic switch and projects
  under the new binding with its original label.
- Context reduction verified end to end: a bulky succeeded result outside
  the recent window is replaced on the wire by the deterministic
  `elision_stub`, the turn's committed invocation blob records
  `context: {outcome, elided, total_tokens, projected_tokens}`, and the
  next projection keeps the stub without re-running reduction (sticky
  elision); a 30 KB result body truncates at the profile's
  `truncate_chars` with an explicit retained-source marker; fixed content
  that cannot fit any stage fails admission with
  `context_not_representable` and commits nothing. `step` and the swap
  coordinator share `_reduce_request`, so a swap validates the target
  model's window under the target's own context policy.
- Validated distillation verified end to end: when elision leaves the
  request at the hard band, one admitted distiller call reads the covered
  messages' rendered pieces and its answer lands as an immutable
  `conversation.summary` — exact contiguous source range, per-message
  `source_refs`, `required_fact_refs`, `distiller_profile_ref`, and a
  `validation_ref` naming the bound invocation (whose full record rides
  inside the summary artifact and `metadata.invocation_refs`). Later
  projections render the summary once, labeled as derived and
  non-verbatim, and omit the covered messages; canonical records stay
  untouched. A turn that proposed an unresolved operation is pinned out
  of coverage so its eventual result never dangles; a second distillation
  replaces the summary with a new id, a new validation record, a range
  that subsumes the old one, and inherited fact references — the old
  artifact stays reachable through `artifacts_by_media` for token
  accounting. A malformed or oversized distiller answer and a provider
  failure each commit nothing, and a switch projection that would need
  distillation inside the swap fence blocks as `context_not_representable`.
- No secret material appears in snapshots, artifacts or events.

## How context reduction works

- The model profile carries `harness_configuration.context`: window plus
  the policy's permille thresholds, per-model and pinned (starting values
  from the harness-design study, not evaluated constants).
- Every step counts the rendered request once through the profile's own
  counting endpoint. At the soft threshold, `_reduce_request` counts each
  rendered piece (`instructions`, each message, each tool result and its
  stub) through the same endpoint — the provider never sees a guessed
  number.
- `harness_agent.context.reduce_context` selects only elidable items:
  bulky (`>= bulky_tokens`) tool results in `succeeded`/`failed` state,
  outside the recent window (`recent_turns` plus `recent_permille` of the
  window), unpinned, whose stub is smaller. Selection is pure — it never
  touches stored records.
- The projector rewrites only the wire items; canonical message and
  result bytes are untouched, and the stub points at the retained source
  artifact. A result once elided stays elided in later projections via
  the `context.elided` list each committed turn records.
- A single oversized result body truncates to `truncate_chars` with a
  `[truncated: N chars omitted; source retained as ...]` marker — still
  faithful about what the model actually saw.
- If the request still sits at the hard band after elision, stage 2 runs:
  `_distill_range` closes one contiguous covered range over the selected
  turns (tool call/result pairs close inside it or the turn is dropped),
  dispatches those rendered pieces through `admit` under the session's
  epoch fence, checks the answer is non-empty and within
  `SUMMARY_TEXT_CAP`, and commits the summary atomically with the same
  version/epoch compare-and-set as any turn. `step` then re-projects and
  re-selects once; a second `distill` outcome in the same step fails
  admission rather than looping.
- If nothing fits after both stages the dispatch is blocked with
  `ProviderError(reason="context_not_representable")` and nothing
  commits; `admit` takes the already-computed count so no call is billed
  twice.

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
  boundary where nothing is in flight). Interrupted coordinators and
  terminal fences settle through `swap_resolve`, which the run loop
  applies automatically at each boundary; a resolve only ever completes
  or releases, so a committed rebind is never rolled back.
  `agent-runs.md` covers the task-facing request path.
- Distillation is one bounded pass per step: if the fresh projection
  still lands at the hard band after a summary commits, the step fails
  `context_not_representable` rather than chaining summaries. Reduction
  is bounded by `ITEM_COUNT_LIMIT = 64` pieces — a request with more
  items fails honestly rather than spending unbounded counting calls.
- The swap fence admits only one atomic transition, so a target profile
  whose projection needs distillation blocks the switch — distill first
  under the source binding, then switch.
- A summary covers a contiguous range by design; selections that would
  need holes (a pinned open operation splitting the only eligible turns,
  or no closed run at all) refuse `context_not_representable` instead of
  covering history dishonestly.
