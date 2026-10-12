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

## Verified

- 8 tests (`tests/test_session_inference.py`) against the stub provider and
  a real SQLite store: create/reload validity; a committed turn with its
  proposal and evidence; the second step replaying the reasoning blob
  byte-for-byte; tool registry projection; a tool result appended through
  the legal operation chain projecting as `function_call_output`;
  `usage_limit` and a raced commit each committing nothing; wrong-provider
  credential refusal before the network; an Anthropic session end to end.
- No secret material appears in snapshots, artifacts or events.

## Honest limits

- Sessions are created in-process by tests; no CLI or run owns one yet.
- Proposed operations never dispatch — the policy gate is A2.
- `usage_limit` aborts the step cleanly but nothing yet *pauses* a run.
- A raced step may dispatch twice before its commit is refused — the
  single-writer run loop will serialize this; the record keeps honesty
  (two billed calls produce at most one committed turn).
- Model switching (`swap`) is schema-checked but unimplemented.
