# Candidate capture and contract verification

2026-05, built-in agent A4, work in progress.

`harness_runtime.verification` gives a settled task a recorded candidate
and honest check evidence (Q1–Q3, G3, O1). `harness verify TASK_ID`
freezes the task's owned worktree as an immutable Git tree digest,
materializes a disposable copy of that exact tree, runs the task's
declared contract checks inside it, and records the outcome bound to the
candidate — all under a task-version compare-and-set.

## What is implemented

- Completion contract: `harness run --fixture agent --contract FILE|-`
  pins `contract.checks` — 1–16 entries of `{id, argv,
  timeout_seconds?}` — into the task config at submit. An absent or
  empty check set can never produce a pass (Q1): `verify` refuses a
  contractless task before touching the workspace.
- `Workspaces.capture` snapshots the owned worktree with a temporary
  index seeded from the recorded base revision: `add -A` covers tracked
  edits, deletions, file modes, symlink targets and included untracked
  files (ignored paths stay excluded), `write-tree` names the result.
  The worktree's own index and HEAD are untouched; a second `inspect`
  after capture re-proves workspace identity.
- Checks run on a disposable copy materialized by `git archive` of the
  captured tree — never in the live worktree — under a minimal scrubbed
  environment (`PATH`, `LANG`, `HOME`, `TMPDIR` only) with a bounded
  timeout and capped output. A check that writes cannot invalidate its
  own evidence or dirty the candidate; the copy is removed after the
  run. No `.git` rides the copy: checks see snapshot content, not VCS.
- Evidence per check: exact argv, outcome (`passed`/`failed`/`error`),
  exit code or the bounded-runner's stop reason, an 8 KB output tail,
  output-cap flag, elapsed milliseconds, and the recorded environment
  shape. Launch failures, timeouts and output-limit stops record
  `error` — `unresolved` is never a pass and never a completed failure
  (Q2).
- The verdict commits atomically as the task's `candidate` column via a
  task-version compare-and-set; a `verification.settled` event records
  it on the task-control stream. A task version that moved mid-verify
  conflicts and drops the stale evidence.
- Projection: a finished run with `passed` evidence shows
  `task_state=ready_for_review`, `failed` shows `failed`, and
  `unchecked`/`unresolved` stay `needs_verification`. `status` exposes
  the full candidate record; the CLI schema pins the record shape.
- Exit codes follow the contract: `passed` → 0, a completed failing
  check → 4, unresolved evidence → 12.

## Verified

- End-to-end agent run with a write, then `verify`: a passing check
  binds the record to the captured tree (`verification.settled` event,
  `ready_for_review` projection), and a second verify reproduces the
  same tree — the check's side effects never reached the worktree.
- A check exiting nonzero yields `failed`/`failed`; an unlaunchable argv
  and a timeout each record `error` and project `unresolved` /
  `needs_verification`.
- Refusals: queued tasks, contractless tasks, and tasks without a Git
  workspace each fail honestly before any capture.
- A stale `expected_version` at record time conflicts; the CLI returns
  0/4 for passed/failed and schema-valid responses.

## Honest limits

- Only workspace-bound (`--repository`) agent tasks verify; a task
  without a prepared worktree is `workspace_unsupported` — file-root
  tasks have no content-addressed baseline yet.
- Checks run under the declaring user's authority with a scrubbed
  environment but no OS sandbox or network fence; contract commands are
  trusted task inputs, not model output.
- One candidate is kept — a later `verify` replaces the record (the
  event stream preserves history). Baseline-vs-candidate classification
  (Q3) and the acceptance decision (`accept`, `export`) are still open;
  `acceptance_state` remains `unaccepted`.
- Checks are limited to argv programs resolvable in the minimal PATH;
  there is no evaluator identity beyond the exact command line.
