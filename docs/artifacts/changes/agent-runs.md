# Agent runs: sessions driven by owned runs

2026-05, built-in agent A1, work in progress.

`harness run --fixture agent` submits the first run whose execution is a
canonical session, not a child process. The run claims like any other
(claim → started → finish/failed/cancelled/interrupted under the per-run
lock), but the supervisor drives `session_inference.drive` instead of a
fixture broker.

## What is implemented

- `store.agent_config` validates the durable config: pinned `model`
  profile, `cred-…` credential reference, bounded `task` and
  `instructions` (system/developer authority), optional `tools`,
  `max_steps` and `output_limit`. Agent runs spawn no processes, so
  `required_limits`, `--sandbox` and workspaces are refused at submit.
- `submit` leaves `session_id` NULL for agent tasks: the column
  references the sessions table, so the row binds only after the owning
  supervisor creates the session. `bind_agent_session` records it under
  owner fencing; the session ID derives from the run ID
  (`session-<run-uuid>`) so a retried create binds the same session.
- Task-control events still carry `payload.session` once bound, but
  `_event` never writes schema-v2 diagnostic checkpoints into an agent
  session — those are schema-v1 documents owned by `session_inference`
  commits. `session_projection` refuses agent tasks with a clear
  `Conflict` (uncorrupted) and the legacy `bind_session` refuses them.
- `agent_run.run_agent` is the supervisor-side driver: create session
  (idempotent on the run ID) → `inference_started` (starting→running, no
  PID) → loop `drive` → mirror assistant text into bounded run output →
  `finish_inference` maps the verdict to a terminal state.
- Outcomes: `completed` → finished `inference_completed`;
  `awaiting_dispatch` → finished `awaiting_tool_dispatch` (proposals are
  committed; nothing can run them until the A2 gate);
  `stopped` → finished `step_limit`; `paused` `usage_limit` → the run
  stays `running`, waits and retries (30 s × 4, both injectable), then
  fails `usage_limit` honestly; `paused` `authentication_required` and
  other failures → failed with the provider/harness reason code.
- Cancellation is the durable store decision polled before every billed
  call and during pause sleeps — a `stopping` run settles `cancelled`
  even mid-pause.
- CLI: `harness run --fixture agent --model … --credential … --task …`
  with `--task-file`, `--instructions`, `--tools` (files or `-` for
  stdin) and `--max-steps`. `doctor` reports `model_calls` and
  `agent_runs`.
- Schema: `execution_profile` gains `session_inference`, `config` gains
  the agent shape; responses stay `kind: diagnostic`.

## Verified

- 10 tests (`tests/test_agent_run.py`): config validation; submit binds
  `session_inference` with no session row; a text turn ends
  `inference_completed` with the committed message, invocation ref and
  mirrored output and **no** diagnostic checkpoint rows; tool calls end
  `awaiting_tool_dispatch` with proposals committed; `usage_limit`
  pauses twice then fails with state_version untouched; durable cancel
  during a 30 s pause settles `cancelled`; `session_projection` refuses;
  CLI submit + schema-valid response + supervised completion; CLI
  rejection of missing fields.

## Honest limits

- An interrupted agent run cannot be relaunched (one run per task); its
  session is committed and resumable by a future resume path, but none
  exists yet.
- `awaiting_tool_dispatch` ends the run rather than waiting for a tool
  gate — A2 will either dispatch within the run or end it with this
  reason.
- Pause tuning (30 s × 4) is a placeholder policy, not a studied one.
- Assistant text mirrors into output only at committed-turn boundaries;
  no streaming deltas.
- The spawned supervisor resolves credentials through the normal user
  config; only in-process tests can redirect `base_url`/credential root.
  There is no durable endpoint override by design — a stored URL would
  receive bearer tokens.
- The model cannot see the workspace; there is no filesystem for it yet.
