# Git workspace Foundation slice

This slice adds retained Git worktrees to diagnostic tasks. It advances source separation and review. The later [guarded cleanup slice](#guarded-cleanup-apply) adds explicit removal for clean, stopped diagnostic workspaces; there is still no coding agent, general command runner or verified candidate. The [main specification](cli-coding-harness.md) remains the proposed release contract. The subsequent [owned process slice](owned-processes.md) adds durable child records and cancellation during preparation; the 82-test evidence below records this earlier workspace slice.

## Commands and behavior

`harness run --fixture counter --repository PATH --idempotency-key KEY` records a workspace request in the same transaction as task submission. `PATH` is a local working repository or a directory inside it. The default base is `HEAD` observed during preparation; `--base-revision` selects an explicit full commit ID. No clone, fetch, push, merge, commit, stash, or source reset is performed.

The supervisor holds the existing per-run ownership lock while preparing the workspace. A task-specific branch named `maxcode/<task-id>` and a worktree under `<state-dir>/workspaces/<workspace-id>` are created before the diagnostic counter starts. A separate index and working tree keep edits apart, while Git objects and repository configuration remain shared. Worktrees are not security isolation. [Git worktree semantics](https://git-scm.com/docs/git-worktree).

The source checkout's staged, unstaged, and untracked changes remain there. Preparation records its porcelain-v1, NUL-delimited dirty-state metadata as base64, plus the observed source HEAD and selected base commit. This metadata is not a backup of dirty contents or an atomic snapshot of concurrent source edits. Dirty files are not silently imported into the task. An explicit import workflow remains future work.

`harness workspace inspect TASK_ID` validates the recorded directory, linked-worktree registration, repository identity, and task branch, then returns current HEAD and Git status. A moved/replaced directory, changed Git link, or switched/detached branch blocks inspection. Device/inode identities use decimal strings so machine clients do not round them as floating-point numbers. These checks do not protect against a hostile same-user process racing filesystem changes.

`harness diff TASK_ID` returns a base64 Git binary patch for tracked changes relative to the starting commit. It includes the combined current tracked result, including committed task-branch changes and staged/unstaged edits. Untracked paths are reported separately as NUL-delimited bytes; their contents and ignored files are not included. External diff and text-conversion helpers are disabled. [Git diff options](https://git-scm.com/docs/git-diff).

Diff and status reads can observe changes at different moments. `immutable_snapshot=false` is explicit, and no verification or acceptance state changes. A reproducible candidate capture and independent checks remain later work.

## Durable intent and failure handling

Workspace records progress through `requested`, `preparing`, and `ready`. A failed operation records `failed`; an uncertain operation or owner loss during preparation records `interrupted`. Each update increments task state version and writes a task-control event in the same transaction.

The `preparing` record commits the selected commit, branch/path, repository identities, source status, and Git version before `git worktree add` runs. If this commit fails, Git is not invoked to create the worktree. UUID-based identities and the existing ownership lock prevent duplicate supervisors from creating duplicate workspaces for one request.

Git filesystem/reference changes cannot be atomic with SQLite. A crash after Git creates the worktree but before `ready` commits leaves a recorded uncertain intent. Reconciliation marks the run and workspace interrupted, retains any files and references, and blocks automatic replay. The current CLI does not adopt, repair, remove, or retry that workspace; its recorded plan is available through `status` for review.

A definite creation failure retains the failed record and any available plan. It does not delete a partially created directory or an existing colliding branch. A workspace failure prevents fixture launch. An identical submission key returns its original receipt even if the repository HEAD later moves; another repository or explicit base with that key conflicts. A new attempt needs a new task/key.

Queued cancellation creates no workspace. The owned process slice now checks cancellation before child admission and during active Git execution. It stops the active preparation child and prevents later commands and fixture dispatch. After confirmed termination, a run can be cancelled while an already-started workspace preparation remains interrupted with retained effects for inspection. A ready worktree is retained if cancellation wins before counter launch. Each Git command has a 30-second deadline and a combined stdout/stderr cap of 2 MiB, plus a bounded cleanup wait; there is no separate deadline for the entire multi-command preparation sequence. A failed limit check returns no partial diff. A killed Git command can leave uncertain filesystem/reference effects, which remain visible instead of triggering replay.

## Execution boundary and supported repositories

System Git 2.31+ is required and reported by `doctor`. The commands use an explicit minimal environment, ignore system/global Git configuration, prevent transport protocols and terminal credential prompts, disable hooks, fsmonitor, automatic maintenance, submodule recursion, and external attributes files. A fixed runtime identity labels any Git reference-log entry; no commit is created. Repository-local filter definitions, config includes (including conditional ones), worktree-specific config, explicit `core.worktree`, sparse checkout config, and promisor/partial-clone config are rejected. A selected tree containing submodule entries is rejected before creation. [Git configuration controls](https://git-scm.com/docs/git-config).

Checkout uses the selected commit's ordinary Git attributes, including built-in content conversions. External filter transformations such as Git LFS are not supported. A filter available only through ignored global config is not applied; materialized external-file content is not promised. Missing objects are not fetched. Bare/unborn repositories, unsupported versions, and unavailable dependencies fail explicitly.

Repository configuration and the host are trusted against concurrent malicious modification during these commands. The checks prevent declared hooks/helpers from being run in the tested configurations; they are not an OS sandbox or a complete hostile-repository security guarantee. File, disk, CPU, process, and network isolation for arbitrary agent execution still need the future execution service.

The fixed counter runs from the prepared worktree using Python isolated mode and the installed fixture script's absolute path. Repository files named `sitecustomize.py` or `harness_runtime` cannot replace that script through Python's current-directory/module search. The counter reads no project instructions and does not edit project files. Git preparation itself creates the worktree files and reference metadata.

## Retention and schema compatibility

Ready worktrees are Git-locked and retained after success, failure and cancellation. [Cleanup preview](#read-only-cleanup-preview) reports scope and blockers. [Guarded apply](#guarded-cleanup-apply) now permits explicit removal of a matching clean diagnostic workspace. Task/session history, output and immutable database blobs remain retained. General candidate/export retention and the full release AT-29 boundary remain future work.

The workspace slice introduced diagnostic runtime format 2 with a nullable workspace column. Process records followed in format 3; [Linux descendant scope](linux-descendant-scope.md) introduced format 4, and the [queue service](queue-service.md) uses format 5 with additive migrations from formats 1–4 inside `BEGIN IMMEDIATE`. These preserve task identity, mutation receipts, output, and canonical-session tables. A failed transaction rolls back. Old receipt bodies are returned unchanged, so the draft CLI schema permits historical snapshots without later properties. Unknown runtime versions fail without migration, and older runtime code rejects format 5.

Stop active supervisors before changing installed code. For a rollback to format-1 code, restore a consistent pre-upgrade SQLite backup, including all acknowledged data at that backup point; dropping the new column is not a supported rollback. The existing canonical database format remains 1. Backup tooling and general migration management remain future services.

## Read-only cleanup preview

```sh
harness workspace cleanup TASK_ID
```

Preview opens existing current-format state using SQLite `mode=ro`: canonical
format 2 / runtime format 8. It never creates/migrates state, reconciles owners,
acquires run locks, changes capacity, or writes events/receipts. SQLite may use
normal WAL/shared-memory sidecars. Read-only means no logical database or
workspace/reference mutations. Use an ordinary runtime command to upgrade older
stores before previewing; cleanup never implicitly upgrades them.

`result.cleanup` contains the task snapshot, proposed `removal_scope` (owned
worktree, branch and linked registration), protected source/database paths, Git
and physical content observations, retention evidence and `blockers`. Scope is
null for an unprepared workspace. Recorded paths are not removal authority when
identity checks fail. `preview_only=true`, `apply_supported=true` and
`immutable_snapshot=false` are explicit. `retained=true` means no cleanup has
been admitted; `false` records a completed removal; `null` means an in-progress
or unknown attempt may have removed some or all targets. These are historical
outcomes, not a guarantee about externally recreated paths. The preview itself
preserves everything still present.

| Blocker code | Evidence requiring retention |
|---|---|
| `workspace_not_ready` | Requested, failed, interrupted or incomplete preparation. |
| `run_active` | Queued, starting, running or stopping run. Preview performs no liveness inference or reconciliation. |
| `ownership_unconfirmed` | Interrupted run or a process without confirmed exit/nonlaunch. Saved PIDs are never probed or signalled. |
| `scope_unconfirmed` | Legacy tracking or Linux subreaper scope without recorded empty evidence. Direct-child evidence covers only the fixed diagnostic scope. |
| `terminal_unconfirmed` | Terminal not confirmed closed. EOF alone is not process-scope proof. |
| `inspection_incomplete` | Missing/changed source, worktree, parent, Git link/registration, common directory or branch; unsupported configuration or incomplete Git read. |
| `workspace_lock_changed` | Runtime worktree lock missing, replaced by a symlink, or carrying another reason. |
| `head_changed` | HEAD differs from the original base, including clean committed task work. |
| `worktree_changes` | Staged, unstaged, untracked or ignored content, including empty untracked directories. |
| `index_flags` | Assume-unchanged or skip-worktree entries can hide edits. |
| `private_git_state` | Unexpected worktree-private Git files/refs or reflog revisions other than the base. Only an empty private refs directory and base-valued `ORIG_HEAD` are accepted. |
| `content_unconfirmed` | Physical tree observation exceeded bounds, changed during a read, or found extended attributes, a hard-linked/special file or another filesystem device. |
| `workspace_referenced` | Another task uses the target as source/workspace or shares its branch; another Git worktree overlaps it or uses its branch; a symbolic Git reference depends on the branch. |
| `retention_unresolved` | Any imported standalone session exists. Opaque external/historical references have no resolver, so even an apparently unrelated import blocks. |
| `reference_scan_incomplete` | More than 1,000 other task workspace records or 1,000 standalone sessions, or an unresolvable referenced path. |
| `observations_changed` | Repeated Git, task, content or reference observations disagree. |
| `cleanup_recorded` | A previous attempt exists. Retry its original ID to read its outcome; no new attempt is admitted. |

Diagnostic output/checkpoint bytes reside in the protected database. This is
retention evidence for the implemented diagnostic storage model, not a general
filesystem-artifact resolver. Future candidates/exports need their own contract.

Version 2 IDs use `cleanup-v2-` plus a SHA-256 digest of the report. They bind
current task/reference/Git evidence and bounded physical worktree/private-Git
observations: file bytes, symlink targets, modes and identities, including file
modification/change times. Directory entry names are included; directory times
and access times are excluded. Private Git lock contents are bound separately.
Each physical tree scan is limited to 10,000 entries, 32 MiB per file, 128 MiB
total, 64 path components and a 30-second elapsed budget checked between entries
and read chunks. Blocking filesystem calls are not preempted by that timer.
It does not traverse symlinks. Extended attributes (including resource forks)
require retention, except `com.apple.provenance`, which the tested Mac host
automatically attaches to fresh entries; its value is included in the digest.
Native Mac attribute-name/value reads are capped at 64 KiB each. Exceeding a bound blocks
apply. Git commands retain their 30-second / 2 MiB output bounds.

Identical evidence yields the same ID. When scans complete, editing a dirty
file or restoring a clean file's original bytes changes the observed physical
revision. An incomplete scan blocks apply rather than claiming to bind unread
contents. The ID is not a
persisted plan, authentication credential or immutable filesystem snapshot.
The old `cleanup-preview-v1-` informational IDs are rejected by apply.

Preview exits 0 even with blockers; unknown task/invalid arguments use 2,
unsupported Git/no workspace/old formats use 8, and state-access failures use 1.
Known-workspace inspection errors appear as blockers with error detail.

## Guarded cleanup apply

```sh
harness workspace cleanup TASK_ID --apply PLAN_ID
```

Review a fresh preview, then explicitly supply its exact version 2 ID. The
[apply slice](artifacts/changes/workspace-cleanup-apply.md) supports only a
clean, ready workspace from a stopped fixed diagnostic run. `doctor` reports
`workspace_cleanup` and `workspace_cleanup_preview` when system Git is available.
This trusted local command relies on the owning OS user's explicit invocation;
it does not add the general approval/policy service.

Apply acquires the original run ownership lock, checks recorded process/scope
and terminal shutdown, and repeats the content, identity, revision and retention
checks. A live lock excludes cleanup even if the stored state says finished.
A changed plan or blocker prevents admission. No owner is reconciled or run
launched, and no saved PID authorizes process control.

A `workspace.cleanup_dispatching` event and canonical checkpoint commit one
stable operation ID before any Git mutation. A second `BEGIN IMMEDIATE`
transaction holds out all other database writers during the final recheck and
these effects:

1. Unlock the exact runtime-owned Git worktree lock.
2. Recheck the expected evidence change and remove the worktree using Git
   **without force**. This removes its linked registration too.
3. Recheck source/reference identity and branch use, then compare-and-delete
   only the owned branch at its recorded base revision using `update-ref` with
   `--no-deref`. Confirm path, registration and branch absence.
4. Commit `workspace.cleanup_removed` and its canonical checkpoint before
   acknowledging success.

Cleanup intent also reserves its worktree/registration paths durably. New task
submissions using those paths as their source are rejected, including after
completion or client death. Unrelated task sources remain admissible. New opaque
standalone-session imports are blocked while any cleanup is `dispatching` or
`unknown`; a completed cleanup permits later imports. These admission checks
share the write transaction with submission/import, protecting the interval
after a dead client releases its SQL lock while a Git child might still finish.
Existing idempotent receipts resolve before these checks. Path-overlap checks
normalize Unicode and case conservatively, including on case-sensitive
filesystems: Python path resolution alone does not remove native Mac case
aliases. This may retain two genuinely distinct case-sensitive paths. There is no reservation
release/path-reuse or unknown-effect recovery command. Another runtime database
cannot participate in this reservation contract.

The original task run state, process history, input receipts, output, historical
snapshots, blobs and submission receipts remain intact. The preparation state's
`ready` value remains historical; `snapshot.workspace.cleanup` records the
cleanup lifecycle. `workspace inspect`/`diff` refuse an admitted cleanup and
point to status instead of treating the old preparation as current readiness.

SQLite and Git cannot commit atomically. Failure, client death, timeout or lost
outcome commit after intent leaves `dispatching` or `unknown`. An evidence-only
retry with the original plan ID acquires the freed run lock and records unknown
ownership when necessary; it **never repeats Git effects**, even when no effect
actually happened. `result.cleanup_apply` contains the stable operation/plan ID,
state, timestamps, reason/message and protected/removal paths. Successful and
unknown receipts replay unchanged. A recreated path is untouched on retry.
Another plan ID conflicts. No recovery, relocking, recreation or force-retry
command is implemented. An unknown attempt can leave an unlocked worktree, a
retained branch without its worktree, or completely removed targets.

Apply exits 0 only for a recorded successful removal; unknown ownership/effects
use 7; stale/dirty/retained-reference/live-lock conflicts use 11; invalid or old
plan IDs use 2. Dependency/state failures retain the preview exit conventions.
If recording the outcome itself fails, the CLI may report storage failure (1);
retry the same ID to inspect the durable intent, not to repeat deletion.

WAL readers remain available during apply. Other writers can hit the existing
five-second SQLite busy timeout while bounded Git/content checks run; no wider
throughput guarantee is made. Runtime locks and SQL serialization do not block
external editors, Git commands or another runtime database. Keep those writers
quiescent throughout preview/apply. The checks detect ordinary observed changes;
they cannot exclude an external edit between the final check and deletion or a
hostile same-user race. No filesystem isolation or arbitrary-process cleanup is
claimed by this diagnostic slice.

Runtime format 8 is a semantic upgrade protecting cleanup records from older
code; canonical format stays 2. Existing rows/receipts/checkpoints are preserved.
Stop all runtime writers before replacing installed code; all writers to a
shared database must use the upgraded package, including the standalone import
API. Mixed installed versions are unsupported. A database backup cannot undo
Git deletion: rollback needs the matching code/database backup plus inspection
of filesystem effects. Never lower the format number to bypass the fence.

## Review and verification

The focused tests use temporary local Git repositories. They exercise dirty-source preservation (including index bytes), separate concurrent branches/worktrees, duplicate starts, explicit bases, original idempotency receipts, cancellation before and after preparation, durable-intent rollback, a real process crash after creation, hook/filter rejection, module shadowing, submodules, bounded Git output, observational diffs, path/branch substitution, CLI schema conformance, and format-1 migration.

Recorded on 2026-10-07:

| Environment | Result |
|---|---|
| macOS 27.0.1/arm64, Python 3.11.15, SQLite 3.53.1, Apple Git 2.50.1 | All 82 tests passed in 23.290 seconds. Installed `harness` repository submission, inspection, diff, and doctor smoke checks also passed. |
| Linux 7.0.12-linuxkit/aarch64, Debian Bookworm container, Python 3.11.17, SQLite 3.40.1, Git 2.39.5, UID 10001 | All 82 tests passed in 55.665 seconds from the installed package, with container-local storage and `--init`. Reproduce with [Dockerfile.tests](../Dockerfile.tests) and the commands in the [README](../README.md). |
| macOS default Python 3.9.6 | All 20 workspace tests passed in 18.527 seconds. This was a focused compatibility run, not the full 82-test suite. |
| Documentation and contracts | Local Markdown links, code fences, JSON examples, packaged JSON Schemas, and Python 3.9 syntax checked successfully. All 73 numbered requirements map to 29 release-test definitions; this is traceability, not release-test completion. |

The suite comprises 40 canonical-state tests, 22 diagnostic-runtime tests, and 20 workspace tests. Earlier Linux attempts hit short readiness or subprocess deadlines in existing tests. All 20 separately instrumented launches completed without reported errors; one took 29.4 seconds. Positive test readiness and subprocess-completion allowances now use 60 seconds. Product wait limits, Git deadlines, fixture limits, cancellation escalation, and assertions about state and effects are unchanged. The final full runs above passed; they establish no startup-latency target. Native Linux installation, host power loss, disk exhaustion, network filesystems, and arbitrary descendant cleanup remain unvalidated.

This change received solo self-review for source preservation, subprocess ownership, failure ordering, data compatibility, and boundary claims. Review inputs are [Git/workspace operations](../src/harness_runtime/git_workspace.py), [task store](../src/harness_runtime/store.py), [supervisor](../src/harness_runtime/supervisor.py), [CLI](../src/harness_runtime/cli.py), [protocol schema](../src/harness_runtime/diagnostic-cli.v1.schema.json), and [workspace tests](../tests/test_workspaces.py). The directory remains outside Git; no commit, PR, or independent audit is claimed.

Opt-in Linux descendant draining was added in a later slice. Remaining Foundation work includes safe workspace cleanup, PTYs, a live resource broker, service and queue/resource admission, and canonical agent-session integration. Model projection, switching, and distillation follow those prerequisites.

The subsequent [cleanup integration qualification](artifacts/changes/cleanup-integration-qualification.md)
completes F4 for the diagnostic preview/apply contract on 10 October 2026.
Eleven new cases cover CLI reconnect and receipt replay, paginated terminal
output across removal, mixed queue restart, retained dependencies, legacy
binding, overlapping cleanup requests and client/owner loss. A finite forwarding
child executes one admitted Git removal after client death while durable
reservations and an unknown receipt remain in force. The final Linux suite
passes all 383 tests; native Mac passes 339 with 44 Linux-only skips. The brief
records the initial Linux scope/owner-loss failures and unchanged successful
rechecks. Runtime, schemas and database formats 2/8 are unchanged. F5's platform,
installed-service and resource-admission decisions are next. General
candidate/export retention, external writer isolation and unknown-effect recovery
remain outside this diagnostic qualification; full release AT-29 remains open.
