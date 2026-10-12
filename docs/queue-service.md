# Diagnostic queue service

## Change brief

Pending diagnostic tasks currently require a client to dispatch each one. This
Tier 2, solo-assurance change adds an opt-in foreground queue service and a
durable per-state-directory concurrency limit. It advances Foundation J1/J2
without introducing arbitrary commands or model execution.

Acceptance: one service owns dispatch per state directory; all supervisor
claims honor the same transactional capacity check; queued cancellation prevents
execution; service exit preserves independently owned runs; restart dispatches
only queued tasks; interrupted runs retain reservations; migration preserves
receipts and canonical sessions; CLI responses remain schema-valid. Tests must
cover real separate processes and Linux as well as storage and launch faults.

The service uses an OS lock, never a saved PID, to establish its ownership.
Diagnostic database format 5 adds queue configuration and an index; older
runtime binaries must reject it. Rollback requires matching code and a consistent
pre-upgrade database backup, with runtime processes stopped. No live user state
is migrated as part of development or testing.

## Interface and lifecycle

```sh
harness service run --max-active 2
harness run --fixture counter --enqueue --idempotency-key queued-example
harness service status
```

Run the service in one terminal and submit from another, using the same global
`--state-dir` when selecting a custom directory. The service processes all queued
diagnostic tasks, including submissions left pending after a client exit. Its
foreground process polls every 100 ms and holds one private `queue-service.lock`
file for its lifetime. Startup retries lock acquisition for up to 0.5 seconds
to accommodate brief status probes. A competing service returns exit 11 without
changing the current configuration. `service status` releases its lock probe
before reading the database; it reports an observation of lock ownership and
the current durable capacity counts, not an atomic combined snapshot. Lock
ownership is not a heartbeat or a guarantee of forward progress.

SIGINT/Ctrl-C or SIGTERM stops new dispatch and returns one JSON response with
exit 0. Supervisors already spawned remain independent and may claim/start after
the service stops. Active runs and their reservations survive service exit or
crash. Start the service again to dispatch remaining queued work. No service is
installed with launchd/systemd, no listener is opened, and no boot-time restart
is configured. This is a foreground scheduler with detached execution owners.

`--enqueue` suppresses dispatch by the submitting client. It is not a pause or a
guarantee that the task stays queued when a service is running. It changes no
submission identity: retrying the same key returns the original receipt; a
retry without `--enqueue`, or an explicit `attach`, may request dispatch.

## Native service preflight

`harness service preflight` observes the current user's native manager without
opening runtime state, acquiring runtime locks or registering jobs. It ignores
`--state-dir`, including missing, legacy or incompatible state. Exit 0 means a
report was produced, not that installation is supported. `doctor` includes the
same `service_preflight` field; its existing state-directory handling is unchanged.

The version-2 report separates `manager_reachable` and `probe_reason_code` from
`installation_supported`. Installation is supported when the manager answers
and, on macOS, the interpreter and package are outside the folders macOS
protects from background jobs (`reason_code=service_runtime_in_protected_folder`
otherwise); an unreachable manager reports `native_service_backend_unavailable`.
Logout survival remains unsupported, and resource limits are reported by the
doctor's `resource_limits` object. Version 1 reported installation as always
unsupported and also had `resource_limits_supported=false`. The probe
checks one fixed local manager command with a two-second timeout and discards
its output. Missing prerequisites and failed/timed-out queries never enable a
broader fallback. Linux requires the conventional private socket under
`/run/user/<uid>/systemd/private`; macOS queries `gui/<uid>`, not the system or
login-independent user domain. Root and mixed real/effective UIDs are rejected
as unsupported observations for this per-user profile.

The user selected terminal/client closure while logged in as the first installed
service's scope on 10 October 2026. Active owners must also survive dispatcher
restart; OS logout survival is outside that scope. The
[service contract](artifacts/changes/native-service-preflight.md) describes
separate dispatcher/run jobs and the remaining integration/qualification work.
On Linux, the queue service can now start supervisors as
[systemd user units](#linux-supervisor-units), and on macOS as
[launchd jobs](#macos-supervisor-jobs), and the dispatcher itself can be
[installed](#installed-service).

### Installed service

```sh
harness service install --max-active 2
harness service uninstall
```

`install` registers this state directory's dispatcher as a per-user service
that starts now and at each login: `maxcode-<state hash>-dispatcher.service`
in the systemd user manager's unit directory (normally
`~/.config/systemd/user`), or `org.maxcode.<state hash>.dispatcher.plist` in
`~/Library/LaunchAgents`. The service runs the interpreter that installed it,
always with the platform's supervisor units or jobs, and is restarted only
after an unsuccessful exit. Install refuses with exit 11 while a foreground
`service run` holds the state directory, leaves an identical active service as
it is, restarts the dispatcher when `--max-active` or the definition changes,
and removes what it added if the dispatcher does not hold the service lock
within 15 seconds (`service_installation_failed`). `uninstall` stops, disables
and deletes the definition; supervisors and queued work stay as they are.
Finished runs' units or jobs then wait for the next dispatcher start to be
removed. `service status` reports the `installation`. See the
[change brief](artifacts/changes/service-install.md).

### Opt-in native lifecycle probes

The test-only [launchd probes](artifacts/changes/native-launchd-probes.md) now
qualify one F5 mechanism on the recorded Mac profile: separate finite dispatcher
and owner fixtures, owner continuity across dispatcher replacement, duplicate
registration, and a bounded observation after owner failure. Ordinary test
discovery skips the three native
cases. Explicitly running them registers temporary jobs in the current user's
GUI domain; the linked brief gives the exact command and cleanup boundary.
The three native cases pass on that profile; separate local worker and
mocked-manager tests cover the probe helper's failure paths.

### Linux supervisor units

```sh
harness service run --max-active 2 --supervisor-units systemd
```

On Linux, this starts each run's supervisor as a transient systemd user unit
named `maxcode-<state hash>-<run_id>.service`. Stopping the dispatcher, even
when systemd runs it, leaves those units and their runs alive. A restarted
dispatcher watches existing units, never starts a second supervisor for a run
that has a unit, and removes a unit only after its supervisor exits and no
process remains in it. A pre-claim supervisor failure stops dispatch and keeps
its failed unit until the next dispatcher start. The option needs a reachable
user manager and fails with exit 8 before opening state otherwise; an
unanswered manager query stops dispatch with exit 7. The default, `direct`,
keeps detached child supervisors, which systemd stops together with a
dispatcher unit. See the [change brief](artifacts/changes/systemd-supervisor-units.md).

### macOS supervisor jobs

```sh
harness service run --max-active 2 --supervisor-units launchd
```

On macOS, this starts each run's supervisor as a launchd job labelled
`org.maxcode.<state hash>.<run_id>` in the user's `gui/<uid>` domain, from a
private plist in the state directory's `launchd/` folder. Jobs use
`ProcessType=Interactive`, because launchd otherwise throttles them. It follows the Linux
rules: stopping the dispatcher leaves jobs running, a restarted dispatcher
watches loaded jobs and never starts a second supervisor for a run, and only
exited jobs are removed. macOS keeps background jobs out of `~/Desktop`,
`~/Documents`, `~/Downloads`, iCloud Drive and `/Volumes` without a privacy
grant, so the option is refused with exit 8 when the interpreter, the installed
package or the state directory is in one of them. Repositories there cannot be
prepared by a launchd supervisor either. In direct mode on macOS, supervisors
start in a new session and outlive a dispatcher job, but no launchd job tracks
them. See the [change brief](artifacts/changes/launchd-supervisor-jobs.md).

## Admission, cancellation, and uncertainty

`--max-active` accepts 1–32 and persists per state directory. Repeating the same
setting is idempotent; changes increment `config_version`. A directory without a
configured limit retains the earlier unlimited direct-dispatch behavior. After
configuration, the limit remains active when the service exits. There is no
command to remove the limit in this slice; another service invocation can set a
different supported value. Lowering the limit below existing reservations blocks
new admission without terminating existing owners.

Each supervisor checks capacity and changes `queued → starting` in the same
`BEGIN IMMEDIATE` transaction as its `run.starting` event. This also covers
supervisors requested by direct `run`/`attach` clients and duplicate service
dispatches. Each run still needs its exclusive per-run OS lock. Capacity denial
leaves the task queued with `execution_capacity_wait`; repeated denials do not
append duplicate wait events. Failed admission persistence starts no fixture or
workspace preparation.

`starting`, `running`, and `stopping` reserve one slot each. Every `interrupted`
run conservatively retains a slot, including an interruption after best-effort
cleanup. `finished`, `failed`, and `cancelled` release their reservation in their
terminal state transaction. A queued cancellation reserves nothing and prevents
claim. Cancellation of active work keeps its slot until the owner confirms the
terminal transition. Cancelling an interrupted record does not establish that
its execution stopped and does not release its reservation.

The service reconciles active records using per-run locks, never stored PIDs. It
dispatches queued records only and never relaunches an interrupted run. An
uncertain run can therefore exhaust capacity indefinitely. A future explicit
recovery protocol is needed to resolve such reservations; this slice provides
no force-release action. Increasing the configured limit allows additional work
but does not resolve or relabel existing uncertainty.

The service selects pending work by `(created_at, task_id)` ascending. This is
oldest-record preference, not strict fairness: direct client dispatch can select
a particular task, and clock changes affect timestamp ordering. Pending
supervisor startups count against the service's own dispatch allowance until
they claim or exit. A spawn failure or a nonzero worker exit before claim stops
the service with exit 1; the queued record remains for explicit retry after
repair. State-store errors also stop dispatch. No automatic crash retry loop is
introduced.

This limit counts admitted runs and conservative reservations. It does not cap
CPU, memory, disk, arbitrary descendants, or pre-admission supervisor processes
requested by competing clients. Process cleanup retains the selected
`direct-child` or `linux-subreaper` scope. It is not a sandbox or a complete
resource broker, and no coding agent is executed.

The subsequent [F5 resource request contract](diagnostic-runtime.md#mandatory-resource-requests)
lets submissions explicitly require CPU, memory, disk or process limits. Those
requests fail before queue insertion, including with `--enqueue`, because the
diagnostic profile has no enforcing backend. The existing concurrency setting
and reservations retain their behavior.

## Compatibility and rollback

Format 5 adds `runtime_queue` with one configuration row and an index for state
and queue ordering. Migration from formats 1–4 is transactional; default queue
configuration is unlimited, existing active/interrupted records contribute to
capacity when a limit is configured, and receipts, task IDs, output, scope
records, and canonical session artifacts remain unchanged. A migration failure
rolls back the new objects and version update together. `doctor` and invalid
service-limit requests do not open or migrate the database.

Older runtime binaries reject format 5. Stop both service and supervisor
processes before installing different code. A code rollback needs a consistent
pre-upgrade SQLite backup; manual table removal is unsupported. Development tests
use temporary state directories and container-local databases.

## Verification and self-review

Recorded on 2026-10-08 after the final code change:

| Check | Result |
|---|---|
| Full Linux suite, installed package in the non-root Docker test image with `--init` | 161 passed in 78.741 seconds |
| Full macOS suite, Python 3.11 | 134 passed, 27 Linux-only skips in 29.397 seconds |
| Queue suite on macOS Python 3.9 | 21 passed, 1 Linux-only skip in 15.728 seconds |
| Repeated service crash/restart regression | 10 consecutive passes |
| Python 3.9 syntax, JSON Schemas, local Markdown links and fences | Passed |

The 22 queue tests cover transactional concurrent claims, release after confirmed
exit, conservative interruption reservations, changing limits, queued and active
cancellation, retained supervisors across service exit/crash, duplicate services,
client dispatch under the same limit, slow supervisor startup, spawn/config/event
faults, migration rollback, original receipts and canonical artifact bytes,
schema-valid CLI output, and Linux scope completion. Format-1/2/3 migration
regressions remain in the existing suites.

Solo self-review covered admission/stop ordering, ownership, configuration and
schema compatibility, bounded dispatch, error handling, and rollback. Full-suite
testing exposed a lock-probe race during service restart; status now releases
its probe before database reads and startup uses bounded acquisition. No
independent audit, Git commit, publication, or completed Foundation gate is
claimed. The workspace remains outside Git.
