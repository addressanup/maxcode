# Diagnostic runtime Foundation slice

This is an implementation boundary and local review handoff, not a completed product release. The proposed product remains the [CLI coding harness](cli-coding-harness.md). This slice tests process ownership before adding coding agents, model adapters, or model switching.

The subsequent [Git workspace slice](git-workspaces.md) adds repository-backed preparation, inspection, and diffs; [owned process records](owned-processes.md) add per-child launch/exit evidence and cancellation during preparation. [Linux descendant scope](linux-descendant-scope.md) adds opt-in subreaper cleanup, and the [queue service](queue-service.md) adds automatic dispatch and run-capacity admission. The 62-test evidence below records the original diagnostic slice; later handoffs record expanded evidence.

## Implemented behavior

The `harness` entry point supports `run --fixture counter|terminal`, `input`, `tasks`, `status`, `attach`, `cancel`, `doctor`, `workspace inspect/cleanup`, `diff`, `service run/status/install/uninstall`, and `sandbox check`. Every subcommand has help and an example. Normal responses, including invalid requests, use the packaged [diagnostic CLI schema](../src/harness_runtime/diagnostic-cli.v1.schema.json). Help and version requests produce human-readable text. `service run` is long-lived and returns one JSON response when it stops or fails.

A diagnostic task has one run and one durable launch ID. New submissions also
have one canonical session with an immutable checkpoint for each task-control
event, through the [first F2 slice](artifacts/changes/diagnostic-session-checkpoints.md).
It is not a full D1 coding task: a repository workspace is optional, and there is
no agent, model or completion contract. The separate diagnostic v2 envelope
records model absence without fabricating configuration. This fixture-only
restriction is enforced by the command parser and configuration validator; the
CLI accepts no shell command, plugin, or model response.

The fixed counter emits `tick 0001` through the configured number of steps. Defaults are 10 steps, 100 milliseconds per step, and a 64 KiB output cap. Steps and interval each range from 1 to 1000; their product cannot exceed 60 seconds. The maximum output cap is 1 MiB. A run deadline allows five seconds beyond the configured counter duration before termination begins. These are diagnostic bounds, not CPU, memory, disk, or concurrency isolation.

The supervisor and counter use fresh process sessions, closed inherited descriptors, disconnected client input/output, and a minimal child environment. The counter's working directory is the private runtime directory or its prepared Git worktree. It runs a fixed script with Python isolated mode, reads no project instructions, and creates no descendants or files. Explicitly adopting a general command runner will require a new execution boundary; changing the counter to accept arbitrary commands would bypass the limits of this slice.

### Task-list pagination

`harness tasks --limit 100` returns `result.tasks`, `result.cursor`, and
`result.has_more`. Limits are 1–1,000. To continue, pass the returned cursor as
JSON: `harness tasks --limit 100 --cursor '{"stream":"task_list","task_id":"task-0123456789abcdef0123456789abcdef"}'`
(replace the example with the returned cursor). Cursors survive client exit and
database reopen; they belong to the database containing the referenced task.
Malformed cursors, other stream namespaces, and unknown task IDs return exit 2.

Pages descend by the immutable `(created_at, task_id)` pair. Equal timestamps
are ordered by task ID. Each page reads its boundary and up to one extra row in
one database transaction, so `has_more` describes that read. A nonempty page
returns its last task as the continuation boundary, including the final page.
An empty initial listing returns a null cursor; an exhausted continuation
preserves the supplied cursor and returns `has_more=false`.

This is a live listing, not a frozen multi-page snapshot. New submissions ahead
of the boundary do not shift subsequent pages or repeat earlier tasks. New
submissions behind the boundary (including after a wall-clock rollback) may
appear on later pages. Restart from the first page to refresh the newest tasks.
Task states are reconciled individually as before, so states within a response
need not reflect one instant. Listing never launches queued work.

The existing `TaskStore.list_tasks(limit)` API still returns a first-page list;
`list_tasks_page(limit, cursor)` adds continuation metadata. Historical CLI
responses containing only `tasks` remain accepted by the draft schema. New
responses add the two pagination fields together. No database-format change,
execution admission, background scheduling, or retention policy is introduced.

Pagination verification on 2026-10-08: the full suite passed 139 tests in the
non-root Linux test container; macOS passed 113 tests with 26 Linux-only skips.
All six pagination tests also passed on macOS Python 3.9. They cover 1,003 tasks,
timestamp ties, database reopen, concurrent arrival between pages, state changes,
clock rollback, invalid/foreign cursors, historical response compatibility, and
CLI listing without execution. Solo self-review covered cursor validation,
ordering, compatibility, and memory use. The directory remains outside Git;
these are local checks, with no PR or release qualification.

## Ownership and launch protocol

1. Submission commits the diagnostic task, run/launch/session identity, first task event, canonical checkpoint/blob and correspondence, and idempotency receipt in one SQLite transaction. Later control mutations update the same session's checkpoint history in their existing transactions.
2. The client asks a detached supervisor to start. A client crash between these steps leaves a durable queued task. `attach` or a repeated `run` submission can dispatch that same queued task.
3. A supervisor acquires the run's exclusive nonblocking `flock`. Duplicate supervisors exit if another owner holds it. Lock files are retained permanently; unlinking/replacing an active lock file is unsupported.
4. While holding the lock, the supervisor records `starting`, its generation token, and its PID before spawning the fixture. Only a queued record can be claimed. This commit is the launch admission point.
5. The supervisor records each child launch intent, starts the child, records its PID, and collects output. The subsequent process slice adds the per-child resource state machine described in its handoff. It retains the lock until it records a terminal outcome or exits.
6. Control calls reconcile active records with that lock. If it is free, the run becomes `interrupted`, even when the child could still exist. Stored PIDs are diagnostic evidence, never sufficient authority to signal or restart a process.

The lock protects cooperating runtime processes on a local filesystem. It does not isolate an untrusted same-user process. File locks are tied to open file descriptions, making descriptor closure part of the ownership boundary. [Linux `flock` documentation](https://man7.org/linux/man-pages/man2/flock.2.html). Python's `start_new_session` and `close_fds` establish the separate child lifetime used here. [Python subprocess documentation](https://docs.python.org/3.9/library/subprocess.html).

| Observed condition | Result |
|---|---|
| Queued, no child admitted | A subsequent explicit `run` retry or `attach` can dispatch the pending start. |
| Active record, owner lock held | Preserve the recorded run and process identity. A held lock is ownership evidence, not a responsiveness guarantee. |
| `starting` after owner loss, including a crash after spawn but before PID recording | Mark interrupted. Never automatically retry the launch. |
| `running` or `stopping` after owner loss | Mark interrupted. Do not assume the child stopped. |
| Child exits 0 under its live supervisor | Record `finished`; task becomes `needs_verification`, with unchecked verification and unaccepted acceptance. |
| Child exits unsuccessfully or launch definitively fails | Record failed with a stable reason. |
| Owner cannot confirm termination | Record interrupted with explicit uncertainty. |

There is no automatic supervisor restart, restart-on-boot installation, resume command, or recovery adoption from saved PIDs. The optional [foreground queue service](queue-service.md) dispatches pending starts while enforcing a durable concurrency limit; direct dispatch obeys the same admission check. Each run retains its own supervisor. A host shutdown stops execution. Updating/removing installed code, the state directory, or lock files while runtime processes are active is unsupported.

## Cancellation and uncertainty

Queued cancellation commits `cancelled` without starting a child. Once launch admission has committed, cancellation records `stopping`. The supervisor checks that state before spawn and throughout execution. Cancellation racing the OS spawn can still permit a short-lived child; recording the PID preserves `stopping` and the owner terminates that child. This is not a per-command approval implementation.

The owner sends SIGTERM to its owned child's process group, waits 0.5 seconds, then escalates to SIGKILL if needed. It waits up to two further seconds for confirmation. It signals only through the unreaped `Popen` child it created, never through a PID loaded from storage. Process groups are an OS signal target, not containment for arbitrary descendants. [Linux signal-target semantics](https://man7.org/linux/man-pages/man2/kill.2.html).

The supported fixtures have no descendants. Tests also substitute a TERM-resistant child to exercise escalation; that test path is not exposed by the CLI. The subsequent process slice adds a limited direct-child registry. Opt-in Linux mode now drains adopted descendants, including double forks, under the limits in its handoff. The diagnostic terminal uses that same scope evidence: terminal EOF and root exit do not prove descendant termination. Cgroups, recovery adoption, and the complete resource broker remain unimplemented. The full AT-10 guarantee is not claimed.

A normal supervisor shutdown stops its known child and records an interruption rather than inventing a user cancellation. On storage failure it attempts emergency child termination and then records interruption if storage permits. A SIGKILL or host failure can leave an uncertain child and unrecorded output. Reconciliation never claims that missing output was retained or that an uncertain external effect is safe to repeat. Hung supervisor detection and escalation from another authenticated owner remain open.

## Persistence and replay

Diagnostic tables share the same logical SQLite database, transactions, WAL, and
FULL synchronization setting as `SessionStore`. Database format 2 adds an explicit
session writer; runtime format 6 adds session identity and event/checkpoint
correspondence, format 7 adds nullable terminal/input state, and format 8 fences
durable workspace cleanup intent/outcomes. Their migrations preserve canonical
v1 rows and runtime formats 1–7 histories, including
counter snapshots that omit terminal state. Each format migration is its own transaction: a failed
runtime migration can leave the completed canonical-format upgrade in place.
Unknown formats are rejected. Format-1/2 runs retain legacy-untracked process
records; formats 1–3 migrate to untracked direct-child scope, while later scope
records are preserved. New queue configuration remains unlimited until explicitly
configured. Stop all runtime processes before upgrading; older binaries reject
the new formats. Code rollback requires a consistent pre-upgrade backup and the
matching code. Backup/restore tooling and general migrations remain unimplemented.

New snapshots expose `session={session_id,state_version}`; each task event carries
the matching reference in its payload. `SessionStore.get(session_id, version=...)`
reads that exact diagnostic v2 checkpoint, checking its blob integrity and task,
run, session, version and cursor identity. The checkpoint contains a typed
task-control cursor and event ID. Its `runtime_state_ref` resolves through
`SessionStore.get_artifact` to the diagnostic state observed at the event.
The public `SessionStore.create/commit` methods cannot write diagnostic sessions
or claim their task/run under a different session. They still support standalone
v1 fixtures. This is a trusted in-process boundary, not isolation from hostile
same-user database access.

Preexisting runs remain visibly unbound (`session=null` in current status)
through migration, queries and ordinary control operations. Their old receipts
and events are preserved byte-for-byte, so historical objects may omit the field.
The trusted runtime can explicitly call
`TaskStore.bind_session(task_id, expected_version=..., idempotency_key=...)` to
start canonical history. It atomically appends `task.session_bound`, advances the
task version once, and commits the fresh session, checkpoint/blob, correspondence
and receipt. The first canonical version is the new task version; earlier
versions return `NotFound`. Its separate session-store receipt sequence begins
at one. Subsequent task events use the same checkpoint path as new submissions.

An identical retry returns the original binding receipt, even after the run
advances. A different request under that key raises `IdempotencyConflict`;
a stale observed version, already-bound task or competing canonical task/run
raises `Conflict`. Binding preserves run/launch identity, owner/generation,
state/reason, workspace, output, process observations and capacity. It never
reconciles, launches or signals a process. Existing owner-loss uncertainty stays
uncertain. No historical checkpoint or recovered authority is invented. This
[legacy slice](artifacts/changes/legacy-session-binding.md) adds no CLI command,
automatic migration binding or database format. Sequential runs remain future work.

The read-only `TaskStore.session_projection(task_id, version=...)` API resolves
an exact canonical checkpoint into the packaged
[diagnostic execution projection](../src/harness_runtime/diagnostic-session-projection.v1.schema.json).
Omitting `version` selects the latest committed control checkpoint. This method
checks snapshot/blob integrity, task-event correspondence, resource ownership and
descendant relationships in one SQLite read transaction. Unbound legacy tasks
raise `Conflict`, missing tasks/versions raise `NotFound`, invalid version values
raise `InvalidSnapshot`, and broken evidence raises `IntegrityError`.

The projection now includes `process_tracking`; consumers of this unreleased
v1 contract need its matching draft schema. `legacy_untracked` preserves the
absence of a process inventory in runtime formats 1/2: its empty operation and
resource lists provide no termination proof. It requires the migrated untracked
direct-child scope and no recorded resources. A later claim of a queued legacy
task begins normal tracking; earlier checkpoints retain their original mode.

Each admitted root has a stable `operation:<root-resource-id>` identity and its
original owner/generation. Adopted children join that operation's resource list;
they are not new command invocations. Source pointers resolve into the exact
`runtime_state_ref` blob. Descriptors preserve all recorded process observations,
including PID, origin, timestamps, exit code and reason. Command arguments are
explicitly `digest_only`; their recorded hash cannot reconstruct argv/cwd.

| Recorded root observation | Projected operation / resource |
|---|---|
| Launch intent | `launching` / `unknown`; a committed intent does not prove spawn. |
| Running or stopping | Same operation state / `live` at that checkpoint. |
| Exit 0 with no stop/failure reason | `succeeded` / `closed`. |
| Exit after `cancellation_requested` | `cancelled` / `closed`. |
| Other exit or monitoring failure | `failed` / `closed`, preserving exit code and reason. |
| Launch did not start | `not_started` / `closed`. |
| Outcome unknown | `unknown` / `unknown`. |

Operation outcomes are explicitly scoped to the root process. Run status and
execution-scope evidence remain separate: a successful root can coexist with an
unknown descendant scope and retained capacity. `live` describes historical
evidence, not current ownership. Every resource declares `retained_by_owner`
continuity and `not_recoverable` owner loss. The method performs no reconciliation,
process inspection, signaling, capacity release or database writes. The
[projection slice](artifacts/changes/diagnostic-resource-projection.md) adds no
CLI command, stored format, recovery codec, model snapshot or dispatch authority.

`run`, `cancel`, `input` and the in-process `bind_session` keys are scoped to the trusted local runtime and bind the operation and complete request content. Repetition returns the original operation ID and receipt even after state advances. The CLI returns current state separately as `result.snapshot`. Changing a key's content produces exit 11 at the CLI boundary. Keys and task events are retained indefinitely in this slice.

Task-control cursors contain `stream=task_control`, `task_id`, and `sequence`. Events have stable IDs and consecutive per-task sequences starting at 1. Replay reads at most 100 events by default (API maximum 1000) and returns a continuation cursor and `has_more`. It rejects another task's cursor, another namespace, negative/noninteger positions, and positions ahead of history. Canonical session-store events (`stream=session_store`) remain a separate sequence space even when their numeric values happen to agree. Connecting actual LLM conversation records to task events is future work.

Counter output uses `stream=fixture_output`, task ID, and a byte `offset`. Replay returns up to 64 KiB of base64 bytes per page. The spool retains a prefix up to its cap and continues draining/discarding later bytes so overflow cannot block the child. The first overflow records `output.truncated`; responses retain a truncation flag and observed/retained byte counts. Counter offsets refer only to retained bytes. Observed bytes can increase without retained offsets advancing. Unread bytes lost with a supervisor crash are unknown and are not included in observed counts.

Terminal output uses `stream=terminal_output`, `task_id`, `terminal_id` and an
observed byte `offset`. It shares the bounded prefix spool and 64 KiB page limit.
After returning available retained bytes, replay explicitly reports any discarded
range as `gaps=[{start,end}]`, with an exclusive end, and advances the cursor past
it. New overflow produces another range on the next read. Another terminal's
cursor, a counter cursor or an offset ahead of observed output is rejected.
The default `attach` cursor selects the submitted fixture's output namespace.

`attach` returns one JSON response after the requested wait, with separate control and output pages. It does not stream interactive output. Continue from `result.replay.control.cursor` and `result.replay.output.cursor` using `--cursor` and `--output-cursor` with quoted JSON. `--wait-seconds 0` queries immediately; other waits are bounded to at most 120 seconds, with five seconds as the attach default. A wait timeout or client interrupt does not request cancellation.

State snapshots and replay pages are separate committed reads. They can observe successive versions during live execution. Clients should use each stream's returned cursor and fetch again; this is not an atomic combined snapshot/event barrier. Task event pruning, snapshot-required responses, output redaction, secret storage, and export remain future services. The fixed fixture receives no credentials, but raw arbitrary agent output must not be connected to this spool before those services exist.

## Diagnostic terminal input

`run --fixture terminal --lifetime-seconds 30` opts into a fixed native PTY helper.
Lifetime is 1–60 seconds, with the usual 64 KiB default output cap (maximum 1 MiB).
Counter-only step/interval flags do not configure this fixture. The supervisor
owns the master independently of clients and dispatch service; a fresh isolated
helper establishes its controlling/foreground terminal before `run.started`.
The terminal is 24x80, noncanonical and no-echo, with VINTR byte `03` enabled.
Runtime resize and automatic stdin forwarding are unavailable.

`doctor` reports native allocation capability and each launch confirms its own
readiness. Unavailable allocation rejects CLI submission with exit 8 before
opening runtime state. Setup failure, timeout, or child exit without readiness
cannot produce a successful terminal run.

Use `input TASK_ID --run-id RUN_ID --terminal-id TERMINAL_ID
--owner-generation GENERATION --data-base64 DATA --idempotency-key KEY` with
identities from a running snapshot. The exact canonical base64 decodes to
1–4096 bytes. Input always records `origin=user`; no model-input route exists.
Per terminal, admission is bounded to 64 requests and 64 KiB total, including
finished requests, with at most 16 requests and 32 KiB pending at once. A queued
request expires after five seconds if not dispatched. These bounds also limit
the input history retained in each canonical checkpoint.

The acknowledgment is an admission receipt, not confirmation that the child
consumed the bytes. The live owner commits `dispatching` before one nonblocking
write. Status and historical projections expose the resulting input records:

| Input state | Meaning |
|---|---|
| `queued` | Admitted, no write attempted. |
| `dispatching` | Write intent committed; no result committed yet. |
| `written` | The OS accepted every requested byte, not proof of application consumption. |
| `partial` | The OS accepted only `accepted_bytes`; the remaining suffix is not retried. |
| `rejected` | No bytes accepted; cancellation, expiry or backpressure may supply a reason. |
| `unknown` | The write outcome cannot be established. `accepted_bytes` is null. |

Identical retries preserve the original receipt even after cancellation or owner
loss. They never resend input. Cancellation and dispatch serialize in the same
write transaction: cancellation first rejects queued input; an already committed
dispatch may complete its one write. Owner loss rejects remaining queued input,
marks any dispatch without a result unknown, and retains uncertain run capacity.
Neither stored terminal IDs nor PIDs reconstruct a live handle.

The helper reports `terminal ready`, then newline-delimited input as hex;
`quit\n` exits zero. Explicit byte `03` invokes its execution interrupt handler
and exits 130. Client Ctrl-C ends only the bounded client wait. This diagnostic
fixture accepts no executable command and creates no descendants. Tests exercise
separate finite descendant helpers under Linux scope supervision. The
[implementation and verification handoff](artifacts/changes/durable-pty.md)
records the exact supported boundary.

## Mandatory resource requests

`run --require-limits JSON` declares mandatory limits for the requested run.
On Linux, the counter fixture can be limited by `memory_bytes`, `processes`
and `cpu_time_ms` when the systemd user manager is reachable and its control
group has the `memory` and `pids` controllers; `cpu_time_ms` also needs the
kernel's `cgroup.kill` file (Linux 5.14 or later). The same fixture can be
limited by `disk_bytes` where the command sandbox works: the request implies
`--sandbox`, and inside the sandbox the only writable filesystem is a tmpfs
size-capped to the request, bound at `/tmp` by a private-namespace gate. A
disk request cannot carry a workspace request, since workspace storage is not
yet under the bound. Every other request returns exit 8 with
`resource_limit_unavailable`: `disk_bytes` on macOS and on hosts without user
namespaces, any control for the terminal fixture, and any control on macOS or
on hosts without that manager. Rejection happens before opening state,
resolving an old receipt, creating a task, probing the PTY/process scope,
preparing Git or starting a supervisor, for `--enqueue` as well as immediate
dispatch.

```sh
harness run --fixture counter --idempotency-key limited-demo --require-limits '{"memory_bytes":268435456,"processes":8}'
```

On a supported Linux host this example runs the counter with a 256 MiB memory
limit and an 8-task limit; elsewhere it is rejected and starts no work. Add
`"cpu_time_ms": 2000` to stop the run after two seconds of CPU time. Every
supplied control is mandatory. There is no automatic retry with fewer controls.

| Key | Unit | Requested scope |
|---|---|---|
| `cpu_time_ms` | Milliseconds of cumulative CPU time | All run execution processes, including preparation and descendants, over the run lifetime; not wall time or CPU bandwidth. |
| `memory_bytes` | Bytes of resident memory | Aggregate across the run's execution processes, including descendants. |
| `disk_bytes` | Allocated bytes | Aggregate run-owned scratch and output storage: the size-capped tmpfs that is the run's only writable filesystem. The cap is RAM-backed, not a host-disk quota, and workspace storage is not yet covered, so disk requests refuse workspaces for now. Shared runtime history/storage is outside the scope and needs its own retention policy. |
| `processes` | Concurrent processes | All run execution processes, including descendants; not admitted-run slots. |

Values must be integers from 1 through 9,007,199,254,740,991. Unknown fields,
duplicate JSON keys, repeated `--require-limits` options, null, booleans,
nonintegral/nonfinite numbers and JSON longer than 4,096 characters return exit 2.
No zero, negative, null or special unlimited value is accepted. Errors identify
known controls without echoing request values or unknown names.

Omitting the flag or supplying `{}` requests no additional controls and preserves
existing submission fingerprints. A retry adding a mandatory control fails even
if its key identifies a previous successful unrestricted submission. It cannot
return that receipt as success. `TaskStore.submit(required_limits=...)` uses the
same check before a transaction, workspace normalization or receipt lookup;
constructing a writable store has already opened its database. API `None` means
the keyword was omitted; explicit JSON `null` is invalid.
Rejection creates no receipt and reserves no idempotency key. A caller that
deliberately removes the requirements makes an unrestricted submission.

Admitted limits are stored with the task (runtime format 10), shown as the
snapshot's `resource_limits` object and included in the idempotency
fingerprint, so a retry with different limits conflicts.

`run --sandbox` declares that the fixture process must execute inside the
host's OS sandbox. The capability is checked before durable state opens; when
no sandbox works the submission is refused with exit 8 and leaves no receipt
or task. An admitted request is stored with the task (runtime format 11),
shown as the snapshot's `sandbox` object (`required` plus the probed
`backend`) and included in the idempotency fingerprint, so a retry that drops
the requirement conflicts with the stored one. At launch the dedicated
supervisor wraps the fixture command in Seatbelt on macOS or bubblewrap on
Linux: the child may read the system, write only to the workspace (or, without
one, a private run folder used as its working directory) and per-user temp
areas, may not use the network, and cannot see maxcode's state, configuration
or credential paths. A wrapping failure stops the run with
`sandbox_unavailable` before the fixture starts; the run never silently
executes unfenced. On Linux the wrapper sits inside the `systemd-run` scope,
so a run can carry limits and the sandbox together. The terminal fixture keeps
its PTY inside the sandbox.

### Linux enforcement

The supervisor starts the fixture with `systemd-run --user --scope`, which puts
the fixture and everything it starts in a new control group with `MemoryMax`,
`MemorySwapMax=0` and `TasksMax`; the supervisor stays outside it. A shell gate
inside the scope waits until the supervisor has confirmed, from the kernel's
`memory.max`, `memory.swap.max` and `pids.max` files, that the requested values
are in force. If that check fails or the scope does not appear within 10
seconds, the fixture never runs and the run fails with
`resource_limit_unavailable`. An out-of-memory kill fails the run with
`memory_limit_exceeded`. A process limit refuses new processes and threads, so
it is stricter than its name. The kernel keeps enforcing both limits if the
supervisor is lost; a supervisor lost before the check finishes leaves the
fixture unstarted. Workspace preparation commands are not limited. See the
[change brief](artifacts/changes/linux-resource-limits.md).

A CPU budget adds a watcher: a small systemd user service per run that reads
the scope's total CPU time every 50 ms and, at the budget, kills every process
in the scope through `cgroup.kill`. The fixture starts only after the watcher
is ready. The live supervisor makes the same check as a backup, and systemd
restarts a crashed watcher, so the budget holds if the supervisor is lost. The
run then fails with `cpu_time_limit_exceeded`. Checks run every 50 ms, so a run
using N CPUs can pass its budget by about N × 50 ms before it is stopped. See
the [CPU limit brief](artifacts/changes/linux-cpu-limit.md).

`doctor` includes `resource_limits` with `schema_version=2`,
`profile=trusted_diagnostic` and four control entries. Each has `supported`, its
`unit` and `requested_scope`, a `reason_code` when unsupported, the `mechanism`
when supported and the `fixtures` it applies to. The response schema still
accepts the earlier version-1 report. The `resource_limits` capability boolean
stays false until all four controls, including `disk_bytes`, are enforced. Queue concurrency, output
retention and the finite fixture do not supply limits, and inherited host
restrictions are not adopted as runtime guarantees. The
[first F5 slice](artifacts/changes/resource-admission-contract.md) defined this
admission contract. Neither slice changes the trusted-user boundary or
qualifies an installed OS service.

`doctor` also includes `sandbox`, the report from running one trivial command
inside the host's OS sandbox: `backend` is `seatbelt` on macOS and
`bubblewrap` on Linux, `available` records whether the probe passed and
`reason_code` names the failure (`sandbox_platform_unsupported`,
`sandbox_tool_unavailable`, `sandbox_probe_failed`,
`user_namespaces_unavailable`). Sandboxing remains opt-in per run and only
covers the fixed fixture command, so the `security_isolation` capability stays
false until agent-directed execution is fenced and qualified.

`sandbox check` opens no state. It builds the user-approved policy over
temporary folders and runs fixed probes inside the sandbox: workspace and
private-temp writes succeed; writes elsewhere, `.git` rewrites, reads of the
hidden state/secret paths, a network connection and escapes by child
processes fail. It exits 0 when every boundary holds, 8 when no sandbox is
available and 1 when a boundary fails. The policy hides maxcode's state and
configuration directories and common secret locations; on macOS it also
permits writes to the per-user temporary folder and one SwiftPM diagnostics
folder, without which Xcode and Swift builds fail. The design and its probe
evidence are in [sandbox backends](artifacts/changes/sandbox-backends.md).

## CLI outcomes and limits

| Exit | Implemented meaning |
|---|---|
| 0 | Durable submission/input admission, query, cleanup preview (including blockers), confirmed cleanup apply, or non-waiting cancellation request succeeded. Inspect the returned state. |
| 1 | Storage/OS/dispatch failure. A dispatch failure can include the already durable submission and pending task. |
| 2 | Invalid arguments/configuration/cursor or unknown diagnostic task. |
| 3 | A waited fixture finished; task still needs verification. |
| 4 | A waited run failed. |
| 5 | A waited run is cancelled. |
| 7 | A waited run is interrupted, a bounded Git operation has an unconfirmed outcome, or cleanup ownership/effects remain unknown. |
| 8 | Platform, stored version, Git dependency, requested workspace/terminal capability, process mode, or mandatory resource limit is unsupported. |
| 10 | A finite client wait expired or was interrupted; execution was not cancelled. |
| 11 | Request-content, cursor-position, or workspace inspection/diff state/identity conflict. Stale/dirty/retained-reference/live-lock cleanup apply also conflicts. Cleanup previews report observed blockers with exit 0. |

The other product exit codes and commands are reserved for later implementation. `doctor` reports actual capabilities, interpreter/SQLite versions, private directory checks, and the declared absence of model/credential/isolation services. It performs no network or inference probe. It is not yet the complete B2 release diagnostic.

State directories must be owned by the current OS user with mode 0700, and database/lock files use mode 0600. Local control trusts that OS user. There is no remote listener, separate authenticated IPC service, hostile-agent isolation, or authorization policy enforcement. The general product cannot admit untrusted agents under this control model.

## Verification and next work

The suite covers real process exit and reconnect, stable ownership, concurrent duplicate starts, original receipts after progress, queued/starting/active cancellation, lost submission acknowledgment, the spawn-to-PID-record crash window, owner-loss reconciliation, cursor validation, output overflow, and transactional event failure. The canonical store's existing integrity, authority, and recovery tests run alongside these tests. CLI responses are checked against the packaged JSON Schema.

Linux reproduction uses [Dockerfile.tests](../Dockerfile.tests), a pinned Python image, container-local temporary databases, and UID 10001. Run with `--init` so the test container reaps orphaned fixtures. This validates process-crash behavior in that container, not power-loss durability, native Linux installation, every filesystem, or the entire release test set.

Recorded on 2026-10-07:

| Environment | Result |
|---|---|
| macOS, Python 3.11.15, SQLite 3.53.1, fresh editable install | All 62 tests passed; installed `harness` submission, attach, output, duplicate receipt, conflict, and status smoke passed. |
| Linux 7.0.12-linuxkit/aarch64, Debian Bookworm container, Python 3.11.17, SQLite 3.40.1, UID 10001 | All 62 tests passed from the installed package. Base image digest is pinned in the Dockerfile. |
| macOS default Python 3.9.6 | The final 22 runtime tests passed; the combined 60-test suite passed before the last two runtime cases were added. |
| Specification integrity | All 73 numbered requirements still map to the 29 release-test definitions; local Markdown links and code fences check successfully. These definitions are not 29 executed release tests. |

The 62-test suite comprises 40 canonical-state tests and 22 diagnostic-runtime tests. The source and documentation received solo self-review, including launch/cancel ordering, PID ownership, data compatibility, cursor scope, package installation, and limits of the execution profile. No independent reviewer, Git commit, PR, or publication is claimed. Review inputs are [control](../src/harness_runtime/control.py), [supervisor](../src/harness_runtime/supervisor.py), [task store](../src/harness_runtime/store.py), [CLI](../src/harness_runtime/cli.py), [runtime tests](../tests/test_runtime.py), and the existing session store/schema/tests.

Retained Git workspace provisioning, process tracking, opt-in Linux descendant draining, and foreground queue scheduling with run admission are implemented in subsequent slices. The [F2 integration qualification](artifacts/changes/session-integration-qualification.md) completes the single-run diagnostic session boundary, including reconnect/replay, service restart and new/legacy owner-loss cases. F3's [platform contract](artifacts/changes/pty-platform-contract.md) and [durable PTY/input slice](artifacts/changes/durable-pty.md) now provide the fixed terminal lifecycle, explicit input and typed replay on both diagnostic profiles. Their [integration qualification](artifacts/changes/pty-integration-qualification.md) completes F3 for the fixed diagnostic fixture, including concurrent workspaces, mixed queues, lost input acknowledgment and longer replay. F4's [read-only cleanup preview and guarded apply](git-workspaces.md#guarded-cleanup-apply) are [integration-qualified for diagnostic workspaces](artifacts/changes/cleanup-integration-qualification.md). F5 now has [mandatory resource-request rejection](artifacts/changes/resource-admission-contract.md) before task creation or dispatch. Native enforcing backends, platform choices and installed-service behavior remain next. General candidate/export retention, additional broker resource classes, OS service installation and broader resource limits remain Foundation work. Model request reconstruction, sequential agent runs, switching and context distillation remain unimplemented first-release work. The complete Foundation and release acceptance gates remain incomplete.
