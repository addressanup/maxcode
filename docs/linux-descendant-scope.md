# Linux descendant scope Foundation slice

This slice adds opt-in descendant cleanup to the trusted diagnostic runner. A root command can exit while a detached child still runs or holds an output pipe. The Linux supervisor now adopts and reaps such children and records separate evidence that the command's execution scope is empty. This advances T3/AT-10; it does not complete those release gates, provide an agent sandbox, or authorize workspace deletion.

The subsequent [queue service](queue-service.md) adds foreground scheduling and diagnostic runtime format 5. The format-4 and 133-test evidence here records the earlier descendant-scope slice.

The later [descendant lease-fencing change](artifacts/changes/descendant-lease-fencing.md)
binds this machinery to the supervisor's original run lease, generation and root
command. Normal discovery, pidfd control, reaping and scope confirmation reject
stale ownership. Emergency teardown still uses only live kernel child evidence
under the same unexpired lease; losing that lease prevents emergency control too.
Adoption, exit, setup-failure and empty-scope records compare the expected
generation transactionally. That change retains format 5 and this scope's
existing deadlines, adoption cap and kernel completeness check.

## Interface and support boundary

```sh
harness doctor
harness run --fixture counter --process-scope linux-subreaper --idempotency-key linux-example
```

The flag applies to both supervisor-owned Git preparation and the fixed counter. `direct-child` remains the default on Linux and macOS. No arbitrary-command input was added. Synthetic descendant programs are test fixtures only. Client-side Git diagnostics, inspection, and diff operations retain the default bounded runner without task-resource ownership.

Linux mode requires available `prctl` subreaper support, procfs child enumeration, Python pidfd/wait interfaces, and permitted pidfd signalling. `doctor` probes primitives without enabling subreaper mode or signalling another process. It validates the private state directory without opening or migrating the database. Its availability report is provisional: the worker performs setup before any command. An explicit unsupported CLI request returns exit 8 before opening the database or submitting a task. A queued task whose worker cannot establish the scope fails with `linux_scope_unavailable`, no child resources, and scope `unsupported`; a waited failed run returns exit 4.

Each run uses a dedicated supervisor with one OS thread, no existing children, default SIGCHLD handling, and no competing child reaper. The worker accepts inherited `SIG_IGN` and resets the disposition to `SIG_DFL` before starting, clearing automatic-reaping flags. A custom SIGCHLD handler is still refused. In-process `supervise()` callers cannot enable this mode without explicitly establishing the dedicated-worker contract. Owner methods and that argument are trusted internal interfaces, not authentication boundaries.

This scope controls the lifetime of supported command descendants while the supervisor lives. It does not restrict file access, network access, credentials, CPU, memory, process creation, or access by other same-user processes. Long-lived development servers and child ownership transfer are unsupported: remaining descendants are stopped at every command exit. Requests to unrelated host services are outside the process tree.

## Ownership and cleanup

The supervisor sets itself as a Linux child subreaper before any root command. Orphaned descendants reparent to the nearest living subreaper; starting a new process session does not remove ancestry. [Linux subreaper semantics](https://man7.org/linux/man-pages/man2/PR_SET_CHILD_SUBREAPER.2const.html).

1. Kernel evidence establishes an initially empty scope. The store commits that observation.
2. Root launch admission atomically changes the scope to `active` and creates a `launching` process resource. Existing admission/cancellation ordering still applies.
3. The runner retains its actual `Popen` root and continues draining output. After reaping that root, it discovers adopted children through its own procfs child list.
4. Before opening a pidfd, a non-reaping `waitid(P_PID, …, WNOWAIT)` confirms the child relationship. Zombie retention, a single thread, and no competing reaper prevent PID reuse between this check and handle acquisition. The pidfd is retained before recording the child, so a storage failure does not discard cleanup authority. [Linux pidfd acquisition](https://man7.org/linux/man-pages/man2/pidfd_open.2.html).
5. Each adopted child receives TERM, then KILL at least 0.5 seconds after its own TERM attempt. The normal drain has one 2.5-second deadline starting after root reap for all generations, including children adopted after an intermediate parent dies. At most 128 descendants are adopted per root command. New generations do not reset the scope deadline or adoption cap.
6. The runner reaps each adopted child, records its observed exit, and closes its pidfd. Output collection and cancellation polling continue between drain steps.
7. Scope completion requires an empty retained-handle set, an empty procfs observation, and `ECHILD` from a non-reaping kernel wait over all children. Only then, after all resource exits commit, can the store record scope `empty` and confirm run termination.

Procfs enumeration can omit children during concurrent exits. It is a discovery aid and cannot establish completeness. The separate kernel wait includes Linux `__WALL` for clone children as well as ordinary children. A missing inventory entry therefore delays cleanup or produces uncertainty instead of falsely confirming an empty scope. [Procfs caveat](https://man7.org/linux/man-pages/man5/proc_tid_children.5.html), [wait semantics and flags](https://man7.org/linux/man-pages/man2/waitpid.2.html).

Root group signals still require the original unreaped `Popen` object. Adopted children receive signals only through retained pidfds. No PID from SQLite is used to acquire a handle, send a signal, or reconstruct ownership. The resource list records roots and children actually adopted by the supervisor; it is not a trace of every fork or of children reaped by their own parents.

The root's command deadline and KILL confirmation grace apply only while it is unreaped. Signal grace starts after each signal attempt, so time spent persisting the stop request cannot consume the root's TERM grace. After reap, the scope deadline governs descendant cleanup; a timely root exit does not become a command timeout during drain. Cancellation and shutdown are still observed during drain. Output pipes have a separate bounded closure wait once the root has exited and scope cleanup has completed.

The deadline and adoption cap bound normal cleanup attempts and bookkeeping. They are not host resource limits or hard latency guarantees when OS calls or storage stall. Failed signal delivery, inaccessible inventory, exhausted limits, and unconfirmed exit prevent normal completion. The runner then makes a separate KILL-only emergency pass, bounded to another 2.5 seconds, through retained pidfds and newly adopted children within the same adoption cap. This pass attempts adoption and exit records even after an earlier storage fault, but failed writes cannot block signalling. It never promotes the scope to `empty`. Deep chains can exceed the normal deadline even when this pass reaps every descendant: the result remains `descendant_cleanup_unconfirmed` and scope `unknown`.

## Records and recovery

Snapshots include `execution_scope` with mode, state, and optional reason code:

| State | Meaning |
|---|---|
| `untracked` | Default direct-child mode provides no descendant-scope evidence. |
| `pending` | Linux mode was selected but has not been established, including cancellation before launch. |
| `empty` | The live owner observed an empty scope and committed all known resource exits. |
| `active` | A root launch has been admitted; cleanup has not been confirmed. |
| `unknown` | Failure or owner loss prevents confirmation; automatic adoption and replay are blocked. |
| `unsupported` | The worker could not establish the requested mode before execution. |

An initial `pending → empty` observation precedes execution. Each command uses `empty → active → empty`. Interrupted `pending` or `active` scope becomes `unknown`. An already committed empty observation survives later owner loss; an uncertain scope cannot be reopened or reclassified as empty by reconciliation. Root exit and even an all-exited resource list are insufficient without the scope observation.

Linux snapshots use `process_tracking=linux_subreaper`. Adopted resources have `scope=adopted_child`, `purpose=descendant`, and `origin_resource_id` naming the root command resource. That reference identifies command ancestry, not the immediate biological parent. Their command digest is null because no exact argv was captured. Owner token and generation fences apply to these records. No live pidfd is serialized.

Scope changes and child adoption/exit records produce ordered task-control events. The relevant record and its event commit atomically. A failed event write rolls back its state change.

Cancellation after root exit still wins before task termination commits. Supervisor shutdown drains owned execution and records an interrupted run. Owned Git commands preserve unconfirmed process/scope failures for the supervisor's interruption path; pending cancellation cannot convert them into confirmed workspace cancellation. A SIGKILL or host failure can leave descendants alive; a new runtime records `unknown` and does not replay commands or infer cleanup from saved PIDs. Lost output and storage writes remain lost/uncertain. Successful best-effort cleanup after a recording fault does not manufacture durable confirmation.

## Compatibility and rollback

Diagnostic runtime format **4** adds the execution-scope column transactionally. Formats 1 and 2 also receive the earlier workspace/process migrations; format 3 retains its process records. Migrated scopes are `direct_child/untracked`. Existing mutation receipts remain unchanged, and the default request fingerprint is preserved. Selecting a different scope with the same idempotency key conflicts.

The unreleased draft CLI schema accepts historical receipts without scope fields. New snapshots and doctor reports describe format 4. Canonical session storage remains format 1; there is no agent run-session binding yet. Older runtime binaries reject format 4. Stop runtime processes before changing installed code. Rollback requires a consistent pre-upgrade database backup and matching code; dropping columns is unsupported. This slice adds no backup or workspace deletion tool.

## Verification and review handoff

Focused tests cover detached sessions, double forks, multiple adopted generations, TERM-resistant children, retained output pipes, cancellation before and after root exit, supervisor shutdown/crash, persistence and inventory faults, signal denial, the adoption cap, an incomplete procfs list, two simultaneous run scopes, sequential Git preparation, CLI output, and format-1/2/3 migration. Review regressions add delayed graceful root exits under cancellation/shutdown, 30-generation chains, per-child TERM timing and a graceful later generation, fixture/Git deadlines crossed during drain, Linux Git cancellation, inherited SIGCHLD ignore, emergency adoption records, scope-empty/finish COMMIT failures, and non-migrating doctor/rejected requests. Separate worker processes report child inventory, a kernel no-children check, and independent descendant liveness from fixture PID/start-time identities before test-only cleanup. Failure tests retain explicit unknown outcomes. Test-only descendants have finite lifetimes.

Recorded on 2026-10-08 after the final implementation change:

| Environment or check | Result |
|---|---|
| Linux 7.0.12-linuxkit/aarch64, Debian Bookworm container, Python 3.11.17, SQLite 3.40.1, Git 2.39.5, UID 10001 | All **133 tests passed** in 67.650 seconds from the installed package after self-review repairs. |
| macOS 27.0.1/arm64, Python 3.11.15, SQLite 3.53.1 | **107 tests passed**, with 26 Linux-only tests skipped; 133 discovered in 20.068 seconds after self-review repairs. |
| Installed CLI | Linux integration validates CLI execution with repeated Git preparation and an empty final scope. Both suites verify doctor/rejected-mode requests leave a format-3 database unchanged and do not create an absent database. |
| Supplied review reproductions | Original 30-generation chain driver, with `ROOT_TERM_DELAY=0.45`: cancellation, supervisor TERM, and natural-exit control each reported **0 live descendants**, 30 adopted/exited records, and emergency cleanup invoked. Total post-reap cleanup was 3.33–3.35 seconds, including the emergency pass. All retained the conservative `descendant_cleanup_unconfirmed` outcome. |

The suite contains 40 canonical-state, 22 runtime, 24 workspace, 13 direct-process, and 34 scope tests. Reproduce with `.venv/bin/python -m unittest discover -s tests -v`, or the [README Docker commands](../README.md). The Dockerfile remains pinned to the earlier base image; test runs used container-local temporary storage and no elevated container privileges.

Solo self-review identified and closed a completeness gap in procfs enumeration: the implementation now requires the kernel no-children check, and a deliberately empty inventory cannot make a live scope pass. Review also checked acquisition before persistence, root/adopted-child signal authority, cancellation after root exit, conservative fault outcomes, scope/admission transactions, default-mode compatibility, and rollback limits.

The follow-up self-review reproduced two remaining failures before repairing them. Git wrapped an owned descendant-cleanup failure as `GitInterrupted`, obscuring its reason and causing a pending cancellation to attempt confirmed termination and raise `state_conflict`. Git now passes unconfirmed owned-process failures to the supervisor unchanged; Linux tests cover natural exit, cancellation, and shutdown with an independently observed live signal-denied descendant. Separately, a 0.4-second stop-record delay consumed most of the root's 0.5-second TERM grace and killed a root needing 0.3 seconds to exit cleanly. The signal clocks now start after their attempts; the regression requires root exit code 0. Python 3.9 syntax checks pass for all eight reviewed source/test files. No schema or database-format change was needed for these repairs.

The directory is not a Git repository. The supplied independent review prompted these fixes; this follow-up was self-reviewed. No publication, native Linux distribution qualification, or Foundation completion is claimed. The supported Linux tests use `--init`; they do not establish behavior under power loss, disk exhaustion, hostile same-user code, or arbitrary agent workloads.

Review inputs: [Linux scope](../src/harness_runtime/linux_scope.py), [process runner](../src/harness_runtime/processes.py), [supervisor](../src/harness_runtime/supervisor.py), [task store](../src/harness_runtime/store.py), [CLI](../src/harness_runtime/cli.py), [response schema](../src/harness_runtime/diagnostic-cli.v1.schema.json), and [scope tests](../tests/test_linux_scope.py).

Next Foundation work remains PTYs, a live resource broker and recovery protocols, service and queue/resource admission, safe workspace cleanup, and canonical run-session integration. Model projection, switching, and distillation follow those prerequisites.
