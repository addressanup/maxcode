# F3 diagnostic PTY platform and service contract

Tier 2, solo assurance, based on
`f279e67094c29df2f144451abe811af6cf962d00`. All six foundation steps remain
complete. This bounded change resolves the next diagnostic platform/mechanism
decision and supplies repeatable native OS probes. Runtime PTY admission,
persistence and client input are the next Tier 3 build; F3 is not complete.

## Decision and scope

Retain the selected shared Python/SQLite core, native Mac execution, independent
run supervisors and opt-in foreground dispatcher. For F3 development, pin the
existing evidence profiles below. These are diagnostic test targets, not new
first-release support ranges. F5 still selects and qualifies installed service
managers, logout/login behavior, execution identity, enforcement and release
OS/CPU ranges. F3 requires no service installation or broader execution access.

| Diagnostic profile | Selected environment |
|---|---|
| Native Mac | macOS 27.0.1, build 26A434, Darwin 27.0.0, arm64; CPython 3.11.15. No guest or container supplies Mac evidence. |
| Linux | Debian 12 userspace in the existing digest-pinned [test image](../../../Dockerfile.tests), Linux 7.0.12 linuxkit aarch64 host kernel; CPython 3.11.17; UID 10001. The container does not pin the host kernel. |

A different OS/interpreter/CPU combination needs its own results before a claim
about that profile. Moving CI runners remain additional development coverage.
The package's existing Python syntax floor does not prove PTY compatibility on
every interpreter. No dependencies, package floor or database formats change.

Use `os.openpty()` in the supervisor, then `subprocess.Popen` with the slave as
stdin/stdout/stderr, `start_new_session=True` and `close_fds=True`. Launch a
fresh isolated Python helper which acquires the controlling terminal with
`TIOCSCTTY`, verifies its foreground group and then enters the fixed fixture.
The supervisor closes its slave copy immediately and alone retains the master
and live child handle. A helper setup failure is a failed attempt, not authority
to retry an uncertain fixture effect. Production admission must commit intent
before launch and distinguish helper readiness from an accepted operation.

| Mechanism considered | Decision |
|---|---|
| `pty.spawn` in the attaching client | Does not fit supervisor-owned lifetime or the bounded JSON client contract. |
| `pty.fork`, or Python `preexec_fn` for terminal setup | Avoid a Python child callback between fork and exec in the long-lived owner. |
| `openpty` plus a fresh `Popen` helper | Selected for diagnostic feasibility: retains the existing live `Popen` ownership shape and isolates controlling-terminal setup. |

Python documents the native PTY pair and a macOS caveat for `pty.fork`;
`pty.spawn` forwards the caller's standard streams. This comparison is our
inference about their fit, not a platform guarantee.
[Python PTY documentation](https://docs.python.org/3.11/library/pty.html).
`start_new_session` performs `setsid`, and `close_fds` limits inherited
descriptors; Python warns that `preexec_fn` can deadlock with threads.
[Python subprocess documentation](https://docs.python.org/3.11/library/subprocess.html#subprocess.Popen).
The helper uses existing POSIX interfaces rather than requiring `os.login_tty`,
which Python added in 3.11.
[Python OS documentation](https://docs.python.org/3.11/library/os.html#os.login_tty).
Actual controlling-terminal, byte, signal and EOF behavior must pass our probes
on each selected native profile.

## Runtime integration contract

- A terminal gets its own durable resource ID bound to task/run/session and
  the original owner generation. It is separate from canonical `session_id`.
  Only the owner with the live run lease and retained handles may use it.
  A stored PID, device name or master descriptor number cannot recover it.
- Client exit, finite attach timeout, client-only Ctrl-C and dispatcher
  shutdown/restart do not close the master's owner or cancel the run. Bounded
  JSON attach/input is the first client surface. It does not relay the caller's
  stdin automatically. Native daemon installation and logout survival remain F5.
- Start a fixed deterministic fixture, never a caller-supplied command. Its
  diagnostic terminal profile is 24 rows by 80 columns, noncanonical, no echo,
  no newline conversion, with explicit VINTR/SIGINT behavior. A requested
  interrupt byte is execution input with provenance, distinct from detaching.
  Probing resize does not add a resize API or an interactive terminal UI.
- Admit explicit user input through a durable, idempotent request bound to the
  expected run, terminal and owner generation. Record origin and exact bytes;
  the client cannot choose an agent identity. Keep request and queued-byte
  limits, a finite dispatch deadline and a separate observed write outcome.
  A successful PTY write means bytes accepted by the kernel, not consumption
  or completion by the fixture. A partial/unknown write must not replay a prefix
  or automatically resend the request after owner loss. Cancellation that wins
  admission first prevents that input dispatch.
- The owner drains merged PTY output even with no client. Use a separately
  typed terminal-output cursor bound to terminal ID and byte offset, bounded
  retained bytes, and explicit missing ranges on overflow. Never substitute a
  session-store or task-event sequence for terminal bytes. JSON transport keeps
  arbitrary bytes encoded; a client does not render terminal control bytes as
  trusted text automatically.
- Preserve existing `direct_child` and opt-in `linux_subreaper` scope semantics.
  Root exit, terminal EOF and descendant completion are separate observations.
  The selected Linux profile reports `EIO` at master EOF. The selected Mac
  profile can return EOF and revoke terminal I/O when the session leader exits,
  even while a descendant ignores hangup and retains its slave descriptors.
  Do not convert other I/O failures to success. EOF and root exit together
  still cannot establish whole-scope termination.
  Owner loss retains uncertainty/capacity; there is no PTY recovery or replay.

The existing dispatcher/owner separation remains authoritative. Wrapping it in
an installed native service is a separate design: Apple's launchd guidance
requires managed jobs not to daemonize. This probe does not qualify the current
detached supervisor as a launchd job.
[Apple launchd guidance](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html).

## Acceptance and verification plan

The [test-only probe](../../../tests/test_pty_platform.py) exercises actual native terminal setup, all three
standard streams, `/dev/tty`, session/foreground identity, exact binary input,
VINTR, window changes, nonblocking input backpressure, EOF, master-close hangup,
and a real descendant retaining the slave after root exit. An inheritable
parent descriptor must not reach the fixture. The
[fresh helper](../../../tests/pty_platform_worker.py) and its synthetic descendant
have finite watchdogs and use disposable state. Cleanup signals only a retained
root handle; the descendant exits through its test release marker or watchdog.
No saved PID is a signal target.

Run focused probes first, then lint/types and both full platform suites. Keep
the production `doctor` PTY capability false. These probes establish mechanism
feasibility only: canonical identity, durable input receipts, dispatch/crash
races, actual CLI detach/reconnect and queue restart with PTYs need integration
tests in the next build. Rollback removes only these tests and documentation;
there is no data migration or live-runtime change.

## Probe findings and self-review

Nine probe tests exercise the selected launch mechanism on each profile. The
initial native descendant test incorrectly assumed that holding a slave kept
master reads open after session-leader exit. It failed with an immediate zero
read on macOS; the same initial probe passed on Linux. A second observation
attempt used `fstat` on the revoked Mac tty, which itself failed. The final
probe uses `F_GETFD` and a separate test-state observation written by the live
descendant after its parent exits, then waits for its explicit release. It
checks that Mac master EOF precedes descendant completion and a subsequent
slave write fails with `EIO`; Linux retains readable terminal I/O until the
descendant releases its slave and exits. These are observed profile behaviors,
not an assumption about every Unix terminal implementation.

This finding strengthens the integration contract: terminal EOF never replaces
the existing declared-scope stop evidence. The production pipe runner cannot
simply be reused unchanged: PTY EOF handling, independent resource state and
input outcomes require a dedicated integration. The probes do not claim those
runtime paths exist.

Solo self-review checks the real controlling/foreground identities, separate
owner/session groups, exact byte assertions, explicit interrupt delivery,
finite memory/time bounds and descriptor isolation. The fresh helper contains
only fixed test modes and is not imported by application code. Its one fork is
an intentional finite descendant fixture after fresh exec, not the selected
owner's launch mechanism. Runtime source, CLI capabilities, dependencies and
database formats remain unchanged. This is self-review, not an independent
audit.

## Verification

9 October 2026. The full native suite passes 245 tests with 35 Linux-only skips
(280 total, 71.519 seconds): macOS 27.0.1 build 26A434, Darwin 27.0.0 arm64,
Python 3.11.15, SQLite 3.53.1, Git 2.54.0 (Apple Git-157). Dependency checking,
Ruff, mypy (18 source/demo modules) and the persistence demo pass.

The full Linux suite passes all 280 tests with no skips in 156.742 seconds:
Debian 12 userspace, Linux 7.0.12-linuxkit aarch64, Python 3.11.17,
SQLite 3.40.1, Git 2.39.5, UID 10001. The pinned image retains the previously
verified constrained wheel installation; its test layer contains the final new
probes. Dependency checking, Ruff, mypy and the demo pass. Databases and probe
state are container-local. All nine native probes pass in both full suites.

Both suites cover the final test source; subsequent changes are documentation
only. Production source, schemas, packaging and CI have no diff. A separate
temporary-state `doctor` check confirms `pty=false` and runtime format 6.
Local documentation links, anchors, code fences and diff whitespace pass.
No hosted CI, release qualification or runtime PTY integration is claimed.

```sh
PYTHONPATH=tests .venv/bin/python -m unittest test_pty_platform -v
.venv/bin/python -m pip check
.venv/bin/python -m ruff check src tests examples
.venv/bin/python -m mypy
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/python examples/session_store_demo.py
docker build -f Dockerfile.tests -t maxcode-pty-platform-tests:local .
docker run --rm --init maxcode-pty-platform-tests:local
```

F3's diagnostic platform/service decision is resolved within the selected
architecture. Next is a Tier 3 implementation of durable terminal ownership
and bounded input/replay, followed by the actual detach, restart, cancellation
and crash matrix. F3 and the complete Foundation gate remain incomplete.
