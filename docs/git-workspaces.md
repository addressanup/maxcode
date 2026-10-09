# Git workspace Foundation slice

This slice adds retained Git worktrees to diagnostic tasks. It advances source separation and review; it does not introduce a coding agent, general command runner, verified candidate, or removal path. The [main specification](cli-coding-harness.md) remains the proposed release contract. The subsequent [owned process slice](owned-processes.md) adds durable child records and cancellation during preparation; the 82-test evidence below records this earlier workspace slice.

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

Ready worktrees are Git-locked and retained after success, failure, and cancellation. The owning task, output, and event history are also retained. No code path deletes a worktree or branch. The subsequent [cleanup preview](#read-only-cleanup-preview) reports removal scope and observed blockers. Guarded apply and the full AT-29 workspace lifecycle remain unimplemented.

The workspace slice introduced diagnostic runtime format 2 with a nullable workspace column. Process records followed in format 3; [Linux descendant scope](linux-descendant-scope.md) introduced format 4, and the [queue service](queue-service.md) uses format 5 with additive migrations from formats 1–4 inside `BEGIN IMMEDIATE`. These preserve task identity, mutation receipts, output, and canonical-session tables. A failed transaction rolls back. Old receipt bodies are returned unchanged, so the draft CLI schema permits historical snapshots without later properties. Unknown runtime versions fail without migration, and older runtime code rejects format 5.

Stop active supervisors before changing installed code. For a rollback to format-1 code, restore a consistent pre-upgrade SQLite backup, including all acknowledged data at that backup point; dropping the new column is not a supported rollback. The existing canonical database format remains 1. Backup tooling and general migration management remain future services.

## Read-only cleanup preview

```sh
harness workspace cleanup TASK_ID
```

The [F4 preview slice](artifacts/changes/workspace-cleanup-preview.md) opens an
existing current-format database with SQLite `mode=ro`. It does not create or
migrate state, reconcile owners, launch a fixture, acquire a run lock, change
capacity, or write events/receipts. SQLite can use its ordinary WAL/shared-memory
sidecars; read-only here means no logical state writes or workspace/reference
mutations. The command currently requires canonical database format 2 and
diagnostic runtime format 7. It does not implicitly upgrade older stores.

The JSON `result.cleanup` contains the recorded task snapshot, proposed
`removal_scope` (owned worktree, branch and linked Git registration), protected
source/database paths, Git observations, retention evidence and `blockers`.
An unprepared workspace has a null scope. Scope describes recorded targets;
identity blockers mean those targets have not been validated for removal.
All worktrees, references, output, task/session history and immutable database
blobs remain retained. `preview_only=true`, `apply_supported=false` and
`immutable_snapshot=false` are explicit. `doctor` reports
`workspace_cleanup_preview` separately from the still-false `workspace_cleanup`.

| Blocker code | Evidence requiring retention |
|---|---|
| `workspace_not_ready` | Requested, failed, interrupted or incomplete preparation. |
| `run_active` | Queued, starting, running or stopping run. No owner-liveness inference or reconciliation occurs. |
| `ownership_unconfirmed` | Interrupted run or a process record without confirmed exit/nonlaunch. Saved PIDs are never probed or signalled. |
| `scope_unconfirmed` | Legacy tracking or a Linux subreaper scope without recorded empty evidence. Direct-child evidence covers only its declared diagnostic scope. |
| `terminal_unconfirmed` | A terminal record that is not closed; EOF alone is not process-scope proof. |
| `inspection_incomplete` | Changed/missing source, worktree, parent, Git link/registration, common directory or branch identity; unsupported configuration or an incomplete bounded Git read. |
| `workspace_lock_changed` | The runtime's Git worktree lock is absent, replaced or has another reason. |
| `head_changed` | HEAD differs from the recorded base, even if status is clean. Committed task work stays protected pending a future candidate/export retention contract. |
| `worktree_changes` | Staged, unstaged, untracked **or ignored** content. Status is porcelain-v1, NUL-delimited base64. |
| `index_flags` | Assume-unchanged or skip-worktree entries can hide working-tree edits. |
| `workspace_referenced` | Another task uses the target as its source/workspace or shares its branch; another Git worktree overlaps the target or uses that branch; a Git symbolic reference depends on that branch. |
| `retention_unresolved` | Any imported standalone session exists in this database. Its opaque external references cannot yet be resolved, including historical references, so the preview conservatively blocks even a seemingly unrelated import. |
| `reference_scan_incomplete` | More than 1,000 other task workspace records or 1,000 standalone session records would need inspection, or a referenced path cannot be resolved. |
| `observations_changed` | Repeated Git, task or reference observations disagree. |

Diagnostic checkpoints and output bytes reside in the protected database, not
in the proposed worktree removal scope. This is evidence for the implemented
diagnostic storage model, not a general retained-output resolver. Imported
sessions and future filesystem-backed artifacts need that separate contract.

`plan_id` starts with `cleanup-preview-v1-` and hashes the versioned observation
report, including blockers. Identical evidence gives the same ID; changed
observations give another. It is an informational fingerprint, not a persisted
plan, authorization or an apply token. It does not hash all file contents:
editing an already untracked or ignored file can leave the same blocked report.
Two observation passes catch ordinary changes but do not form an atomic Git/
filesystem/SQLite snapshot, rule out changes between reads, or protect against
a hostile same-user process. Even an empty blocker list is not removal authority.

A completed preview exits 0, including blocked previews. Unknown tasks or invalid
arguments use 2; unsupported Git/no workspace/old formats use 8; state-access
failures use 1. Identity/inspection failures during a known workspace preview are
returned as blockers with their error detail. `--apply` is rejected as an invalid
argument before accessing state. Guarded apply is the next F4 slice and must
recheck current content/identity, retained references and ownership under its
effect protocol; these preview IDs are not promises of future apply compatibility.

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
