# Fixed-counter live-resource broker

Tier 3, solo assurance. Foundation commit
`4ee0d3f4388bcb8005279a3cfaabda547a2bbdd6` completes the six-step product planning
and harness gate. This implements F1's first resource, not all broker/recovery
work or the product's Foundation delivery milestone.

The current runner retains a `Popen` only inside its monitoring function and
relies on callers to keep the run lock. Add a supervisor-local counter broker
that binds the real handle to task/run/resource identity, owner generation and
a live lock lease. The fixed counter remains the only broker entry point. Its
descriptor explicitly distinguishes retained-by-owner continuity from inability
to reconstruct control after owner loss. There is no takeover, PID adoption,
arbitrary-command interface, model admission or data-format change.

Acceptance:

- A broker requires the matching active run lease in its creating process and
  current recorded owner/generation. Lease exit invalidates retained authority.
- Fixed-counter admission, start/output writes and completion check the expected
  owner generation transactionally;
  at most one attempt is admitted per broker. Retain the real process before
  recording launch success so persistence failure still permits owned cleanup.
- Normal inspect/signal/record operations reject stale, closed or foreign
  bindings. Failure cleanup uses only the original live handle while its lease
  remains held; it cannot manufacture successful recovery or durable completion.
- Reconnect preserves stable resource identity. Cancellation keeps current
  TERM/KILL/output and declared-scope behavior; interruption retains uncertain
  records and queue capacity, and never reconstructs a handle from a saved PID.
- Focused tests cover live identity, expired/foreign/forked leases, stale
  generation races during admission/start/output/completion, duplicate use,
  spawn/record failures and owner loss.
  Run Linux's complete suite and native Mac counter/process/runtime/queue tests.

Risks: authority checks must not prevent best-effort cleanup after storage
failure; OS lock lifetime must outlast broker cleanup; no dead child may
authorize a reused-PID/group signal. Existing Linux scope evidence remains
separate from direct-child Mac evidence. Native Git workspace tests remain
blocked by the host Xcode license prerequisite; do not conceal that gap.

Compatibility/rollback: preserve diagnostic database format 5, JSON schema,
receipts and CLI. Existing process/Git tracking remains intact. Stop active
supervisors before changing installed runtime code. Revert this code commit
after stopping them; no data migration is needed. Do not release interrupted
reservations as a rollback side effect. Review is self-review.

## Implemented boundary

`CounterBroker` is a trusted in-process component in the detached supervisor,
not an IPC service or security boundary against arbitrary Python/SQLite access.
It constructs the fixed counter command from the stored fixture configuration.
The runner delegates admission, spawn, normal signals and resource recording;
the broker retains the real `Popen` before any success write. Its descriptor
binds the existing diagnostic resource identity and declares `retained_by_owner`
continuity with `not_recoverable` owner loss. The descriptor is internal; CLI
resource records, typed replay, database format 5 and JSON schema are unchanged.
Canonical operation/session linkage remains F2 work.

`owner_lock` now yields a truth-testable `RunLease` while held and `None` on
contention. Lease exit revokes it before unlocking; an inherited copy in a fork
is inactive in that child. The broker captures the original owner token and
generation. Start/output/final writes compare that generation in their store
transaction. Self-review found and closed the check-then-write race before the
final verification pass.

Normal control requires the live lease and matching current owner/resource.
After a recording or owner-state failure, best-effort teardown can signal only
the original retained child while the original lease remains live. That cleanup
does not establish durable termination when writes fail, recover a lost owner,
or release an interrupted reservation. Saved PIDs never reconstruct handles.
The existing Linux scope retains its separate pidfd/drain proof; native Mac
direct-child exit still makes no arbitrary-descendant claim.

Remaining F1 work includes additional broker resource classes, explicit supported
recovery mechanisms and qualification. No model switch, PTY recovery or general
agent execution is demonstrated by this counter slice.

## Verification and self-review

9 October 2026, final runtime source:

| Check | Result |
|---|---|
| Constrained wheel install and `pip check` in the test image | Pass. |
| Ruff and mypy | Pass; all 17 source/demo modules checked by mypy. |
| Linux full suite | 175 tests passed, no skips, 78.383 seconds; Linux 7.0.12 linuxkit aarch64, Python 3.11.17, SQLite 3.40.1. |
| Native Mac broker/process/runtime/queue/state/scope suites | 151 tests run: 124 passed, 27 Linux-only skips, 20.116 seconds; macOS 27.0.1 arm64, Python 3.11.15, SQLite 3.53.1. |
| Focused counter broker suite | All 14 tests pass, including an actual fork and injected generation races. |
| Persistence demo | Pass; restored bytes and mutation/event behavior verified. |
| Documentation links and diff whitespace | Pass. |

Native commands:

```sh
.venv/bin/python -m ruff check src tests examples
.venv/bin/python -m mypy
PYTHONPATH=tests .venv/bin/python -m unittest test_broker test_processes test_runtime test_queue test_state test_linux_scope -v
```

Linux commands:

```sh
docker build -f Dockerfile.tests -t maxcode-broker-tests:local .
docker run --rm maxcode-broker-tests:local
```

The 24 native Git workspace tests cannot run successfully until the owner
resolves the host's Xcode license prerequisite. The earlier full native baseline
recorded all 24 errors as Git exit 69; they were excluded from this targeted Mac
command, not marked passing. All 24 pass in Linux. There is no hosted CI or
release-platform qualification claim.

Solo self-review checked lock/broker lifetime, immutable owner binding,
transactional generation checks, launch/record fault cleanup, cancellation,
retained uncertainty/capacity, output limits, Linux scope compatibility,
unchanged CLI/schema/receipts, installation and rollback. The remaining Mac Git
environment gap and broader F1 recovery work are explicit. No independent review
or published PR is claimed.
