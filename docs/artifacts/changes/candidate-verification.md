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
- Baseline attribution (Q3): when any check does not pass on the
  candidate, every declared check reruns in order on a second
  disposable copy materialized from the recorded base revision —
  earlier checks may create inputs later ones need, so a per-check
  clean copy would misattribute. Each check records its baseline
  outcome and a `classification`: `introduced` (base passed,
  candidate failed), `pre_existing` (failed on both — still blocks
  completion), or `unknown` (baseline materialization failed, the
  baseline check errored, or the candidate check itself errored).
  An all-passed run skips the baseline pass (`not_run`).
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
- `harness accept TASK_ID --candidate CANDIDATE_ID` records the user
  decision atomically: the task must be finished, the named candidate
  must be current with `passed` evidence, and a fresh capture of the
  live worktree must hash to the same tree — a workspace that moved
  during review conflicts instead of binding newer content. The record
  (`decision-*`) embeds candidate id, tree and check count, commits
  under the same version compare-and-set, and emits
  `acceptance.decided`. A repeat accept of the same candidate returns
  the recorded decision without a duplicate event.
- Invalidation is durable, not a projection trick (runtime format 13):
  the task's `acceptance` column holds the latest decision; when new
  evidence replaces the candidate or a new run attempt is queued, the
  same transaction flips `accepted` → `invalidated` with a reason and
  emits `acceptance.invalidated`. `unaccepted` still means no decision
  was ever recorded; a lapsed one stays visible until a new acceptance
  succeeds. `completed` projects only when the current candidate holds
  passing evidence and an accepted decision.
- A resumed run clears the candidate column in the same commit that
  requeues the task: stale evidence can never project as current.
- `harness export TASK_ID --to DIR` writes a local bundle for the
  accepted candidate only: `result.json` is the O1 record (task/run
  identity, execution status, candidate revision, check evidence,
  unresolved issues, changed files, the acceptance record, and the
  patch marked `proposed` — exports never apply changes);
  `candidate.patch` is `git diff --binary --full-index` of base→tree;
  `manifest.json` writes last and lists each file's digest, the
  session's artifact references, and the redaction summary, so a
  partial export is visibly incomplete. Export refuses a non-empty
  destination, re-verifies the worktree still hashes to the accepted
  tree (drift conflicts), and records `export.written` under the
  version fence.
- Redaction (L2): every configured secret value — all string fields of
  each stored credential profile plus provider API keys in the
  environment — is filtered from every exported file, literal and
  base64 forms, minimum 8 bytes (shorter values are documented out of
  the contract rather than corrupting content). A configured
  credential that cannot be read refuses the export: unfiltered output
  is worse than no export. Whole-file matching covers secrets that
  were split across streaming output chunks.
- The same filter applies to `harness attach` display: the rendered
  replay decodes its output page, filters, and re-encodes; each
  control event filters its serialized JSON form (literal, JSON-escaped
  and base64 encodings). Filtered objects report a hit count under
  `redacted_secrets`; the store keeps raw bytes — display is a
  filtered view, never a rewrite. A credential store that cannot
  enumerate its values fails the attach closed rather than showing
  unfiltered content.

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
- `accept` after a passing verify projects `accepted`/`completed` and
  emits exactly one `acceptance.decided`; a repeat returns the same
  record. Accepting a failed candidate, a wrong id, or a worktree that
  drifted since capture each conflicts without writing.
- A second `verify` on an accepted task replaces the candidate and
  flips the decision to `invalidated` (`acceptance.invalidated`,
  `candidate_replaced`) in one commit; a new accept on the new
  candidate restores `accepted` with a fresh decision id.
- Export after accept writes all three files, records the
  `export.written` event, and lists session artifact references in the
  manifest; a configured secret placed in the workspace by the agent
  is filtered from the patch and the result, literal and base64.
- Export refusals: unaccepted tasks, drifted worktrees, unreadable
  configured credentials, and non-empty destinations all conflict or
  refuse before a byte is written; an existing destination file
  survives untouched.
- Q3: a check failing on the candidate but passing on the base tree
  classifies `introduced`; failing on both is `pre_existing` and still
  blocks completion; an erroring check or unrunnable baseline records
  `unknown`.
- `attach` on a run whose retained output contains a configured secret
  displays `[redacted-secret]` and reports `redacted_secrets: 1` on the
  output object while the store keeps the raw bytes; a secret embedded
  in a control-event payload filters the same way under the control
  object's count.

## Honest limits

- Only workspace-bound (`--repository`) agent tasks verify; a task
  without a prepared worktree is `workspace_unsupported` — file-root
  tasks have no content-addressed baseline yet.
- Checks run under the declaring user's authority with a scrubbed
  environment but no OS sandbox or network fence; contract commands are
  trusted task inputs, not model output.
- One candidate is kept — a later `verify` replaces the record (the
  event stream preserves history) and invalidates any acceptance, even
  when the tree is unchanged, because the bound evidence set moved.
- Export is a file bundle, not a stream: the whole patch and record
  pass through memory before redaction, bounded by the 2 MB Git output
  cap (a larger candidate fails honestly instead of leaking
  unfiltered). Session artifact bytes are referenced by digest in the
  manifest, not copied — raw artifact export is a separate decision.
- Checks are limited to argv programs resolvable in the minimal PATH;
  there is no evaluator identity beyond the exact command line.
- Retention ends only through `harness purge` (see
  `task-retention-purge.md`): a settled task's content — including
  candidate and acceptance records — deletes under foreign-key order
  while the tombstone and idempotency keys stay. Purged tasks refuse
  verify/accept/export before any content access.
- The `accept` decision carries no actor identity beyond "the CLI
  caller" — a multi-user authority model is out of scope for the local
  first release.
- `resume` invalidates acceptance and clears the candidate, but a
  finished `accepted` task is not resumable today (`RESUMABLE_REASONS`
  covers only approval/limit/auth stops), so that guard is exercised
  through `candidate_replaced` rather than a live resume race.
