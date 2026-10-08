# Owned process records and preparation cancellation

This handoff records the original direct-child slice. The subsequent [Linux descendant scope](linux-descendant-scope.md) adds opt-in adoption/draining and diagnostic runtime format 4. The default mode and historical 98-test evidence below retain their direct-child scope.

This Foundation slice records the direct children launched by a diagnostic supervisor and adds cancellation during Git workspace preparation. It extends the [diagnostic runtime](diagnostic-runtime.md) and [Git workspace slice](git-workspaces.md). The coding-agent lifecycle and complete resource broker remain future work.

## Ownership and records

The supervisor retains its existing exclusive per-run lock, owner token, and PID. Its numeric owner generation is 1 for this single-attempt diagnostic run. No owner takeover, PID adoption, or run restart is implemented. A supervisor is recorded as the owner; it does not claim to observe its own process exit.

Every counter or Git preparation child receives a stable resource ID. Before `Popen`, the store commits a `launching` record and a task-control event in one transaction. The record binds task/run identity, owner token/generation, purpose, and a digest of the command arguments and working directory. It records child PID only after spawn succeeds. Raw command arguments, environment values, credentials, and live handles are not serialized into this record. The digest is diagnostic identity, not authorization or a reproducible environment claim.

`harness status TASK_ID` and other current snapshots now include `owner_generation`, `process_tracking`, and `process_resources`. Each process resource explicitly declares `scope=direct_child`. The top-level `process_pid` still refers only to the counter; Git PIDs appear in their own resource records. `doctor` reports `owned_process_records` and dependency-aware `workspace_preparation_cancellation` capabilities.

| Resource state | Evidence and permitted continuation |
|---|---|
| `launching` | Intent is durable. Spawn may not yet have happened; after owner loss its outcome is unknown. |
| `running` | The live supervisor created a child and saved its PID. |
| `stopping` | A stop reason is recorded; the owner is attempting termination. |
| `exited` | The owning runner observed/reaped the direct child and stored its exit code. |
| `not_started` | The live runner confirmed cancellation before spawn or a definite `Popen` launch failure. |
| `unknown` | Ownership or termination evidence is missing. Automatic replay and further dispatch are blocked. |

Terminal resource records cannot be rewritten or restarted. An active resource cannot change PID, task/run, or owner generation. Only one unsettled child is admitted per diagnostic run. New admission and cancellation serialize through the same store transaction; a cancellation immediately after admission can still prevent spawn. If it races the OS spawn, the live owner records and stops the resulting child.

An exception after spawn retains the actual `Popen` object for emergency cleanup even if PID persistence fails. If the supervisor crashes instead, reconciliation converts unresolved records to `unknown`. Stored PIDs never authorize a signal or relaunch. Successful process exit and successful task acceptance remain separate; fixtures still finish as unverified and unaccepted.

## Cancellation and effect uncertainty

The common process loop checks durable cancellation and supervisor shutdown while reading output. It requests SIGTERM, escalates to SIGKILL after 0.5 seconds, and allows two more seconds for confirmation. It polls/reaps before sending a signal and never signals through a completed child handle. Python exposes direct-child completion through `Popen`; a process group is a signal target, not a complete descendant-ownership mechanism. [Python subprocess documentation](https://docs.python.org/3.9/library/subprocess.html), [Linux signal semantics](https://man7.org/linux/man-pages/man2/kill.2.html).

The loop drains output during ordinary termination. Counter output continues through the existing capped spool. Git collection remains capped at 2 MiB combined stdout/stderr, and each Git command has a 30-second deadline. Limit failures return no partial Git result. There is no whole-preparation deadline or hard wall-clock guarantee when the OS or storage is stalled. Emergency cleanup after storage or output-consumer failure may lose additional unread output.

Cancellation before workspace creation admits no mutating Git child. Cancellation during creation or subsequent validation stops the active child and prevents later preparation commands and fixture dispatch. If child termination is confirmed, the run becomes `cancelled`; a workspace already in `preparing` becomes `interrupted` and retains its files, references, and plan for inspection. These states deliberately report different facts: execution stopped, while filesystem effects remain unresolved. A ready workspace stays ready and retained if cancellation wins before fixture launch.

Supervisor shutdown produces an interrupted run even when its direct child was stopped. A failed termination produces an interrupted run and an unknown live-resource outcome. If the direct child exited but another process still holds an output pipe, the resource can show that exit while the run remains interrupted because execution cleanup was not confirmed. Existing exited records survive reconciliation; owner loss does not fabricate new exit evidence.

## Scope and compatibility

This is a trusted local registry and runner for the fixed counter and supported Git preparation commands. It is not a standalone authenticated broker. The store's owner methods remain trusted internal APIs; lock ownership is held by the supervisor, not proven by possession of an owner token alone. General file handles, PTYs, API sessions, escaped descendants, cgroups, process adoption, and canonical agent-session linkage are not implemented. Parent exit cannot authorize workspace deletion. Safe cleanup and the full AT-10/AT-26/AT-29 guarantees remain outstanding.

Client-side `doctor`, workspace inspection, and diff commands use the same bounded runner without persistent task-resource records. Those observational operations do not acquire execution ownership or make task progress. Only supervisor-owned preparation and counter execution belong to this slice's durable registry.

Diagnostic runtime format 3 adds owner-generation, tracking-mode, and process-record columns transactionally. Format 1 migrates through the workspace-column addition; format 2 migrates directly. Canonical session format remains 1. Original mutation receipts remain byte-for-byte unchanged, and the draft response schema accepts historical snapshots without the new properties. New snapshots expose them.

Migrated tasks carry `process_tracking=legacy_untracked`; an empty resource list for an old run does not prove that no processes remain. A previously queued task can start under the new tracked runner. An old active run cannot be adopted or newly confirmed finished from empty records. Stop all supervisors before updating installed code, preserve a consistent pre-upgrade database backup for rollback, and do not downgrade by dropping columns. Older runtime binaries reject format 3.

## Verification and review handoff

Tests exercise durable admission before spawn, transactional admission failure, cancellation on either side of spawn, PID-record storage failure, a real spawn-to-resource-record crash, owner/generation fences, immutable terminal records, failed signal delivery, no signalling after observed exit, format-1/2 migration, and retained original receipts. Separate-process workspace tests cover cancellation during Git preflight and after Git creation, plus supervisor shutdown while Git is active. Existing source-preservation, replay, cancellation, and canonical-store tests remain in the suite.

Recorded on 2026-10-08:

| Environment or check | Evidence |
|---|---|
| macOS/arm64, Python 3.11.15, SQLite 3.53.1, Apple Git 2.50.1 | All 98 tests passed in 19.583 seconds after the final implementation change. |
| Linux 7.0.12-linuxkit/aarch64, Debian Bookworm container, Python 3.11.17, SQLite 3.40.1, Git 2.39.5, UID 10001 | All 98 tests passed in 13.471 seconds using the installed package, `--init`, and container-local temporary storage. |
| macOS default Python 3.9.6 | The 36 focused process/workspace tests passed. After self-review added a legacy-admission guard, its migration regression passed again on this interpreter. The full 98-test suite was not run under 3.9. |
| Installed `harness` CLI | Doctor, submission, direct-child exit record, status, and event replay passed against the packaged JSON Schema in a temporary state directory. |
| Static and documentation checks | Python 3.9 syntax, JSON Schemas, JSON examples, local links, and Markdown fences passed. All 73 numbered requirements still map to 29 release-test definitions. |

The suite contains 40 canonical-state, 22 diagnostic-runtime, 24 workspace, and 12 process tests. Reproduce the full suite with `.venv/bin/python -m unittest discover -s tests -v`, or the [Docker commands](../README.md) using [Dockerfile.tests](../Dockerfile.tests). The final test image had local manifest-list digest `sha256:5f627c49d3f6ea40036b7a2d449f4d2b045a313a98ec8f40560639d7e1aa0ab3`; it was not published. Container evidence does not qualify native Linux installation, host power loss, disk exhaustion, arbitrary descendants, or network filesystems.

This slice received solo self-review for cancellation and launch ordering, signal authority, resource transition fences, legacy migration, bounded output, source preservation, and truthful cleanup scope. Review inputs are [process runner](../src/harness_runtime/processes.py), [task store](../src/harness_runtime/store.py), [supervisor](../src/harness_runtime/supervisor.py), [Git integration](../src/harness_runtime/git_workspace.py), [CLI schema](../src/harness_runtime/diagnostic-cli.v1.schema.json), [process tests](../tests/test_processes.py), and [workspace tests](../tests/test_workspaces.py). The directory remains outside Git. No independent audit, release qualification, or Foundation completion is claimed.

Next work remains descendant ownership and PTYs, a live resource broker with explicit recovery protocols, service and queue/resource admission, safe workspace cleanup, and canonical run-session integration. Model projection and switching follow those prerequisites.
