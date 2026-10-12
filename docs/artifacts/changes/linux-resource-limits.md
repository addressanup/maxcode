# F5 Linux memory and process limits

Tier 3, solo assurance, based on `7b2ec55a7fe28d7abbaa408b5a8d11971b99364f`.
On 11 October 2026 the user approved building Linux resource limits next. This
slice enforces two of the four
[mandatory resource controls](resource-admission-contract.md), `memory_bytes`
and `processes`, for the counter fixture on Linux. It keeps `cpu_time_ms` and
`disk_bytes` unavailable, and keeps every control unavailable on macOS, for the
terminal fixture and on hosts without a usable systemd user manager.

## Scope and acceptance

Acceptance:

- `run --require-limits '{"memory_bytes": N, "processes": M}'` for the counter
  fixture is admitted only when the user manager is reachable and its control
  group has the `memory` and `pids` controllers. Every other request is still
  rejected with exit 8 before any state is opened.
- Admitted limits are stored with the task, appear in its snapshot and are
  part of the idempotency fingerprint, so a retry can never return a receipt
  with different limits.
- The fixture starts only after the supervisor confirms that the kernel holds
  the requested values for its group. Otherwise the run fails with
  `resource_limit_unavailable` and the fixture never runs.
- A run that exceeds its memory limit fails with `memory_limit_exceeded`.
  A process limit refuses new processes and threads beyond the limit.
- The limits stay in force if the supervisor is lost, because the kernel
  enforces them. A supervisor lost before the fixture starts stops it from
  starting at all.
- Direct and queue-service dispatch, including systemd supervisor units, use
  the same mechanism.

Tests use fakes on every platform and real systemd scopes, opt-in, in the
systemd test containers. Run focused checks, both full diagnostic suites, the
systemd containers on both Ubuntu releases, lint, types, the demo and
packaging checks.

## Design

**Where limits apply.** The supervisor starts the fixture with
`systemd-run --user --scope`, which places it in a new control group (a
kernel-managed set of processes) under the user manager, named
`maxcode-<state hash>-<run_id>-<random>.scope`. The fixture and everything it
starts are in that group; the supervisor is not. `MemoryMax` sets the group's
`memory.max`, `MemorySwapMax=0` stops it from swapping instead, `TasksMax` sets
`pids.max`, and `OOMPolicy=stop` makes an out-of-memory kill end the whole
group.

**Verify before the fixture runs.** Inside the scope, a small shell gate waits
on a pipe from the supervisor and then replaces itself with the fixture
command, run with the existing minimal environment. The supervisor reads
`/proc/<pid>/cgroup` until the child is inside its scope, then checks the
group's `memory.max` (the request rounded down to whole memory pages, as the
kernel does), `memory.swap.max` (0, when the kernel accounts swap) and
`pids.max`. Only then does it write `go`. If the child has not joined its
scope within 10 seconds, or a value differs, the supervisor stops it. Any exit
before `go` is recorded as `resource_limit_unavailable`, never as a fixture
result. The gate uses only shell built-ins, so it starts no extra process that
a small process limit would refuse.

**Why this check matters.** In a test container where systemd started without
the controllers, systemd accepted `MemoryMax` and `TasksMax` but enforced
neither: a process limited to 30 MB allocated 300 MB. Accepting a setting is
not evidence that it is enforced.

**Outcomes.** After the fixture exits, the supervisor asks the manager for the
scope's result. An out-of-memory kill leaves the scope loaded and failed with
`Result=oom-kill`; the run fails with `memory_limit_exceeded` and the scope is
reset. A normal exit leaves no scope behind.

**Value mapping.** Memory requests are applied as given; the kernel rounds
down to whole pages. Process requests above the kernel's ceiling of 4,194,304
tasks are applied as that ceiling, which no run can exceed.

**Admission.** The CLI checks before opening state, and `TaskStore.submit`
checks before its transaction. Both read the user manager's control group from
`systemctl --user show -p ControlGroup` and require `memory` and `pids` in its
`cgroup.controllers`. That check can pass and still fail later, for example
after a manager restart, so the launch-time check remains the guarantee.

## Semantics declared to users

| Control | Status | Meaning |
|---|---|---|
| `memory_bytes` | Enforced on Linux | The scope's `memory.max`: anonymous memory, page cache and kernel memory used by the fixture tree. The kernel reclaims cache first and kills a process when usage cannot be reduced; usage can briefly exceed the limit. |
| `processes` | Enforced on Linux | The scope's `pids.max`, which counts threads as well as processes, so it is stricter than the request's name. |
| `cpu_time_ms` | Unavailable | The kernel offers only a CPU rate limit, not a total. A total needs a watcher; one inside the supervisor would stop enforcing when the supervisor is lost. A watcher that survives owner loss is the next slice. |
| `disk_bytes` | Enforced on Linux for workless runs | A size-capped tmpfs inside the command sandbox becomes the run's only writable filesystem; see the [disk-limit note](linux-disk-limit.md) for mechanism and limits. |

Workspace preparation commands are trusted runtime commands with their own
deadlines and output caps; the limits cover the fixture's process tree only.

## Compatibility, risks and rollback

The runtime format becomes 9: tasks gain a `resource_limits` column. Opening a
format-8 database migrates it; older binaries then refuse it, which keeps them
from starting a limited run without its limits. Requests without limits keep
their historical fingerprints and snapshot bytes. The doctor report moves to
schema version 2 with per-control `supported`, `reason_code` and `mechanism`;
the response schema still accepts version 1 reports. Snapshots of limited runs
gain a `resource_limits` object.

Risks: the evidence comes from privileged containers on Docker Desktop's Linux
kernel, not Ubuntu hosts. A failed scope can be left behind if its supervisor
is lost after an out-of-memory kill. The scope runs under the user manager, so
logging out ends it, as the selected service scope allows.

Rollback restores the previous code and schemas. Databases already migrated to
format 9 need the format-9 code or a restore from backup.

## Verification and self-review

Verified source candidate: `cf4d5a94af488ec08b463d505147f3575842c6fa`. Its
`src/`, `tests/` and packaging files are identical to the code commit
`bcd14a1ba11bac80e6396d662c26cbfd7a15f1c4`; the later commit changes only the
systemd test image's readiness signal.

11 October 2026. The native Mac is macOS 27.0.1 on arm64 with CPython 3.11.15.
The Debian image is the existing digest-pinned Bookworm base with CPython
3.11.17 and no systemd. The systemd images run systemd as their first process
in a privileged container with a private cgroup namespace on Docker Desktop's
Linux 7.0.12 kernel: Ubuntu 24.04 with systemd 255 and CPython 3.12.3, and
Ubuntu 26.04 with systemd 259 and CPython 3.14.4. In both, the user manager had
the `cpu`, `memory` and `pids` controllers.

| Check | Result |
|---|---|
| Systemd containers | Each release passes 88 tests in about 30 seconds: the systemd unit, limit and resource-contract tests with fakes, the native unit and limit tests, and the queue tests, with 1 skip that applies only without a manager. The native limit and unit tests also passed four more times on 24.04 and three more times on 26.04. |
| Full native Mac suite | 524 total: 464 pass and 60 expected skips in 301.584 seconds. |
| Full Debian suite | 508 pass and 16 skip (524 total) in 257.564 seconds; Ruff, mypy and the demo pass in the image. |
| Static checks | Ruff and mypy (33 source/demo modules) pass. All 82 Python files parse as Python 3.9. |
| Packaging | The wheel contains `linux_limits.py`; it installs on the Mac's CPython 3.9.6 under the constraints, `pip check` passes, and the limit and admission tests pass against the installed package. |
| Image correspondence | All 214 source, test, schema, configuration and task files match in the Debian, Ubuntu 24.04 and Ubuntu 26.04 images; all 36 installed package files match source. Debian image ID `sha256:b8fa764eb5090d70263eb9762b942c3925c9691cb4bfa0cee77ba5d500d460fd`. |
| Documentation | All Markdown links and anchors, code fences and diff whitespace pass; the 73 numbered requirements and 29 release-test rows are unchanged. |

What the native tests show: the counter finishes inside memory-only,
process-only and combined limits, including a 1-task limit; a 4 MiB memory
limit fails the run with `memory_limit_exceeded` and leaves no scope; a 3-task
limit refuses the third fork with `EAGAIN`; a deliberately wrong expected value
and a closed gate never start the command; and the CLI and the systemd-unit
queue service apply limits end to end.

Found during development:

- A container where systemd started without the controllers accepted
  `MemoryMax` and `TasksMax` but enforced neither, which is why the gate checks
  the kernel files.
- A `docker exec` during boot blocks the controllers. This corrected a wrong
  finding in the [supervisor units brief](systemd-supervisor-units.md), and the
  test image now signals readiness through `docker top`.
- Ubuntu 26.04's `sleep` refuses to run under another name, so the readiness
  marker became a shell argument.
- Test fixtures that build older formats now drop the new column, as they
  already did for the terminal column. Three test mistakes were fixed before
  the evidence runs: a gate test closed its own reader, a queue test stopped
  the dispatcher before it removed its unit, and cleanup needed to wait for the
  manager to unload an emptied scope.

Solo self-review checked the gate's ordering (scope, verification, release),
the refusal paths, that the fixture's environment is reset after the gate, the
terminal broker's refusal of limits, migration and fingerprint compatibility,
and the documentation. This is self-review, not an independent audit, and the
container evidence does not qualify Ubuntu hosts.
