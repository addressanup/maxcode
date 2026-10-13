# Task retention purge

2026-05, built-in agent O2, work in progress.

`harness purge TASK_ID` ends retention for one settled task. It deletes
the task's retained content — task-control events, spooled output, the
bound session's snapshots/artifacts/requests/events, candidate and
acceptance records, terminal and process-resource state — in one
transaction, and leaves a durable tombstone.

## What is implemented

- A `purged` column (runtime format 14) marks the tombstone. The task
  row survives: `task_id`, `run_id` and `launch_id` keep their global
  uniqueness forever, so an old id can never name new work.
- Only a terminal run purges — `queued`, `starting`, `running`,
  `stopping` all conflict. A task with a workspace must record cleanup
  `state=removed` first: retention never deletes a live checkout, and
  the workspace record (plan plus removal evidence) stays in the
  tombstone.
- Foreign-key-safe deletion order: `runtime_session_events` and
  `runtime_events` first, then the tombstone unlinks `session_id`, then
  session `requests`/`events`/`artifacts`/`snapshots`/`sessions` (the
  `requests → events → snapshots → sessions` reference chain deletes
  children first). Artifact bytes are inline blobs, so deleting the
  rows is the whole deletion — no orphan storage.
- The receipt carries deletion accounting (`events`, `output_bytes`,
  `artifacts`, `snapshots`) and is stored under the caller's
  idempotency key in `runtime_requests` — that table is deliberately
  not purged: an expired mutation key stays recognizable and can never
  recreate work. Replaying the same request returns the stored
  receipt, counts included; the same key under a different request
  conflicts.
- One `task.purged` marker event replaces the deleted history —
  `attach` on a tombstone replays the marker instead of silent
  emptiness, and the marker payload repeats the deletion accounting.
- Projection: `task_state=purged`, `purged=true`, session `null`,
  output counters zeroed. `resume`, `verify`, `accept` and `export`
  each refuse the tombstone with a named conflict before any content
  access; `cancel` refuses because the run is settled. `status`,
  `attach` and `tasks` keep working — a tombstone is inspectable, not
  invisible.
- The dispatch reconciles owner loss first (`status` before `purge`):
  a dead writer's task must settle before its retention can end.

## Verified

- Purging a finished fixture task deletes every runtime event, the
  bound session's snapshots/artifacts/requests/events and the session
  row; `PRAGMA foreign_key_check` is clean and the tombstone keeps
  `task_id`/`run_id`/`launch_id`.
- Replaying the purge key returns the identical receipt; the key under
  a different task id raises the idempotency conflict; a fresh purge
  key on the tombstone conflicts.
- A queued task and an unknown task id refuse; `resume` on a tombstone
  conflicts. `tasks` lists the tombstone as `purged`; the CLI response
  validates against the diagnostic schema.
- A workspace-bound task refuses until `workspace cleanup --apply`
  records `removed`, then purges and keeps the workspace plan and
  removal record; `verify` on the tombstone refuses.
- Format-6/7 migration fixtures and the shared downgrade helper drop
  `purged`; migrations from formats 1–13 all pass.

## Honest limits

- Purge is per-task and manual. Age/size-driven pruning, scheduled
  retention, and `runtime_requests` expiry are separate decisions — an
  idempotency key currently lives forever by design.
- `harness purge` removes database content only; an exported bundle or
  a copied artifact outside the store is the user's file.
- The tombstone keeps the workspace plan, cleanup record, config and
  id payload fields — audit metadata, not content. A task that must
  erase even metadata needs store deletion, which is out of scope.
- Purge does not reclaim pages (no `VACUUM`); SQLite freelist reuse is
  the documented behavior.
