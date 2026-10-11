# F5 Linux CPU-time limit

Tier 3, solo assurance, based on `942e68e3fedde2a923a9872ea45a2fe6c4722dec`.
On 11 October 2026 the user approved the CPU-time limit as the next F5 slice.
It enforces `cpu_time_ms`, the cumulative CPU time of the fixture's process
tree, for the counter fixture on Linux. Enforcement continues if the run's
supervisor is lost. `disk_bytes`, the terminal fixture and macOS stay
unavailable.

## Why it needs a watcher

The kernel offers a CPU rate limit (`cpu.max`) but no limit on total CPU time.
It does report the running total for a control group in `cpu.stat`
(`usage_usec`, user plus system time), and since Linux 5.14 a write to
`cgroup.kill` kills every process in a group at once. A total therefore needs a
process that reads the counter and kills the group at the budget. If that
process were the supervisor, enforcement would stop when the supervisor is
lost, which the [limits slice](linux-resource-limits.md) ruled out.

## Design

**Watcher.** Each CPU-limited fixture gets a watcher, started as its own
transient systemd user service named after the fixture's scope with a `-cpu`
suffix. It runs `python -m harness_runtime.cpu_watch` with the scope's control
group, the budget in microseconds and two private file paths. Every 50
milliseconds it reads `usage_usec`. At the budget it first creates the verdict
file, then writes `1` to the group's `cgroup.kill`. It exits once the group is
gone. `Restart=on-failure` restarts it after a crash; it keeps no state, so a
restart is safe. The unit is collected when it ends.

**Order of start.** The gate from the limits slice gains two conditions. After
the supervisor confirms the scope's limit files, it also requires `cpu.stat`
and `cgroup.kill` in the scope, starts the watcher, and waits for the watcher's
ready file, written after its first successful read. Only then does it release
the fixture. A watcher that cannot start or does not become ready within the
10-second launch window leaves the fixture unstarted, and the run fails with
`resource_limit_unavailable`.

**Backup.** While the supervisor lives, it makes the same check on every poll
and kills the group the same way. Either process can create the verdict file
first. Enforcement stops only if the supervisor is lost and the watcher has
also stopped for good, for example after systemd's restart limit.

**Outcome.** When the fixture exits, a verdict file means the run fails with
`cpu_time_limit_exceeded`; this takes precedence over an out-of-memory result.
The supervisor then removes both files. If the run ends uncertain, the files
stay as evidence.

**Files.** The ready and verdict files live in a private `limits/` directory
(mode 0700) inside the state directory, named after the scope. Only maxcode's
own processes for that user write them.

## Semantics declared to users

| Control | Meaning |
|---|---|
| `cpu_time_ms` | The scope's `usage_usec`: user and system CPU time of the fixture and everything it starts, from scope creation. The run is stopped within one 50 ms check of reaching the budget, so on a host with N busy CPUs it can exceed the budget by about N × 50 ms plus the time to kill. Work done before the scope existed, by `systemd-run` itself, is not counted. |

Admission adds `cpu_time_ms` when the backend checks of the limits slice pass
and the user manager's control group has a `cgroup.kill` file.

## Acceptance

- A CPU budget the fixture exceeds fails the run with `cpu_time_limit_exceeded`
  and leaves no scope, watcher unit or limit file behind.
- A sufficient budget lets the run finish, and the watcher exits.
- With the supervisor killed after release, the watcher still kills a busy
  process at its budget.
- The fixture never starts without a ready watcher.
- Admission accepts `cpu_time_ms` only where it is enforced; `disk_bytes`
  remains unavailable everywhere.
- Older code refuses a database this version has opened.

## Compatibility, risks and rollback

The runtime format becomes 10, with no table change. Format-9 code would accept
a stored `cpu_time_ms` request and run the fixture with only its memory and
process limits, so the version bump makes that code refuse the database. The
launch path also refuses any stored control it does not enforce. The doctor
report's `cpu_time_ms` entry can now be supported; its schema entry follows the
other enforced controls. Each CPU-limited run adds one small watcher process.

Risks: the evidence comes from privileged containers on Docker Desktop's Linux
kernel. The polling interval bounds overshoot only approximately, because
scheduling delays can stretch it. Leftover files from an uncertain run are not
yet cleaned automatically.

Rollback restores the previous code and schema. Databases already at format 10
need the format-10 code or a restore from backup.

## Verification and self-review

Verified source candidate: `eb3f0c0377d06a7c54669efd2d0ea279b9807534`.

11 October 2026, on the same hosts as the
[limits slice](linux-resource-limits.md#verification-and-self-review): the
native Mac (macOS 27.0.1, CPython 3.11.15), the Debian image (CPython 3.11.17,
no systemd), and the systemd images for Ubuntu 24.04 (systemd 255, CPython
3.12.3) and 26.04 (systemd 259, CPython 3.14.4) on Docker Desktop's Linux
7.0.12 kernel, each with the `cpu`, `memory` and `pids` controllers.

| Check | Result |
|---|---|
| Systemd containers | Each release passes 104 tests in about 32 seconds: the systemd unit, limit, watcher and resource-contract tests with fakes, the native unit and limit tests, and the queue tests, with 1 skip that applies only without a manager. The 10 native limit tests passed five more times on 24.04 during development and three more times on 26.04 after the final run. |
| Full native Mac suite | 540 total: 476 pass and 64 expected skips in 298.745 seconds. |
| Full Debian suite | 520 pass and 20 skip (540 total) in 254.010 seconds; Ruff, mypy and the demo pass in the image. |
| Static checks | Ruff and mypy (34 source/demo modules) pass. All 84 Python files parse as Python 3.9. |
| Packaging | The wheel contains `cpu_watch.py`; it installs on the Mac's CPython 3.9.6 under the constraints, `pip check` passes, and the watcher, limit and admission tests pass against the installed package. |
| Image correspondence | All 216 source, test, schema, configuration and task files match in the Debian, Ubuntu 24.04 and Ubuntu 26.04 images; all 37 installed package files match source. Debian image ID `sha256:168697108c8101d51863c73757693343bd1adf2b025bf20a9865b96da25a935a`. |
| Documentation | All Markdown links and anchors, code fences and diff whitespace pass; the 73 numbered requirements and 29 release-test rows are unchanged. |

What the native tests show: a 1 ms budget fails a counter run with
`cpu_time_limit_exceeded` and leaves no scope, watcher unit or limit file; a
20-second budget lets the run finish and the watcher exit; with a stand-in
supervisor killed right after release, the watcher kills a busy loop with an
800 ms budget more than 0.5 seconds after release and leaves its verdict; and
with the watcher's process also killed, systemd restarts it and the restarted
watcher enforces the budget.

Found during development: a test helper reading `/proc/<pid>/status` saw
`ESRCH` when the process exited mid-read, and a watcher PID of 0 would have
made the test signal its own process group; both were fixed before the
evidence runs. 16 tests were added.

Solo self-review checked the release order (scope, limit files, watcher,
ready file), the verdict-before-kill order in both enforcers, that a failed or
unready watcher never releases the fixture, the format fence, the refusal of
unknown stored controls, and the documentation. This is self-review, not an
independent audit, and the container evidence does not qualify Ubuntu hosts.
