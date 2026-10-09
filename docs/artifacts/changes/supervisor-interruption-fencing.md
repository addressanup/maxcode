# Fence supervisor interruption by the original claim

Tier 3, solo assurance. Starting commit
`b1cbb17be63b986fbc61d077bf96713faef278be` has a complete six-step foundation.
Continue F1 with a reproduced failure-path gap: after the owner generation
changes, the old supervisor's exception handler can still interrupt the newer
record through the unfenced reconciliation API. Normal broker operations reject
the stale claim, but this fallback rewrites run, resource and workspace state.

Add an owner-bound interruption operation that checks the original token and
generation in the same transaction as all interruption records and events.
Use it for post-claim supervisor shutdown, unconfirmed termination and unexpected
failure. Retain lock-based reconciliation for an observer that acquires the run
lock after its owner exits. No takeover, process recovery or replay is added.

Acceptance:

- A stale token or generation cannot change the run, process resources,
  execution scope, workspace, event stream or queue reservation through any
  supervisor interruption path. A race immediately before the write is rejected
  transactionally; the current claim is never refreshed from storage.
- A current supervisor still records its failure or unconfirmed shutdown
  atomically and conservatively. Settled resources remain settled; uncertain
  roots/descendants and in-progress workspace effects remain retained.
- Once the actual run lock is released, repeated reconciliation emits one
  interruption, preserves identities/receipts/capacity, and never reconstructs
  control from saved PIDs or restarts the task.
- Cover both counter and Git preparation failures, Linux scope records, terminal
  and already interrupted records, event-storage rollback, and the existing real
  descendant/crash tests. Run focused checks, then the complete native macOS and
  Linux suites, constrained installs, lint, types and persistence demo.

Risks: exception handling must not bypass the original claim or mask an original
unexpected error when recording also fails. Reconciliation and an active
supervisor have different authority; an old supervisor cannot fall back to the
observer operation. No user-facing feature flag is appropriate for this invariant.

Compatibility/rollback: retain the CLI, schemas, receipts and database format 5.
There is no migration or new execution capability. Stop active runtime processes
before replacing installed code or reverting the implementation commit; preserve
interrupted reservations and retained workspaces. This bounded repair does not
complete all F1 recovery qualification or authorize F2, arbitrary agents, hosted
publication or release.

## Implemented boundary

`TaskStore.interrupt_owned` requires an explicit valid generation and checks it
with the original owner token and active state inside the write transaction.
Shutdown, unconfirmed termination and unexpected supervisor failures use this
operation. A failed attempt to record an unexpected error preserves the original
exception and cannot fall back to unfenced reconciliation. Shared interruption
logic preserves the existing atomic resource/scope/workspace/events transition.

`TaskStore.interrupt` retains its observer role for `Runtime.status` and the
supervisor's pre-claim reconciliation, both after acquiring the run lock. A
stale supervisor leaves the changed claim untouched until that lock is released;
an observer can then report genuine owner loss once. Neither path releases an
interrupted reservation, recreates a handle from a PID, or launches replacement
work. Existing confirmed resource exits remain intact.

Seven new test methods cover twelve stale failure variants, six matching-owner
variants, token/generation races at transaction entry, invalid/missing
generations, terminal/unclaimed records, four interruption-event rollback
points, and original-error preservation when reporting fails. The twelve stale
variants failed before the repair and pass afterward. Portable record tests use
synthetic PIDs solely as stored data. Real Linux descendant tests now also record
the state immediately after the supervisor returns, before observer
reconciliation can hide an unauthorized failure write. Existing real Git,
counter, service and crash tests remain part of full verification.

## Verification and self-review

9 October 2026, final runtime source and tests:

| Check | Result |
|---|---|
| Focused portable ownership/broker suites | 52 tests passed on native macOS, including all seven new test methods. |
| Focused Linux ownership/descendant regressions | Nine test methods passed, including real counter/Git descendant cleanup and scope-confirmation races. |
| Complete native macOS suite | 222 tests run: 192 passed, 30 Linux-only skips, 35.698 seconds; macOS 27.0.1 arm64, Python 3.11.15, SQLite 3.53.1, Git 2.54.0 (Apple Git-157). |
| Complete Linux suite | All 222 tests passed, no skips, 86.814 seconds; UID 10001, Linux 7.0.12 linuxkit aarch64, Python 3.11.17, SQLite 3.40.1, Git 2.39.5. |
| Constrained install and dependency check | Passed on both platforms: native editable install and Linux wheel in the pinned test image. |
| Ruff, mypy and persistence demo | Passed on both platforms; 17 source/demo modules checked. |
| Local documentation links and diff whitespace | Passed. |

```sh
PYTHONPATH=tests .venv/bin/python -m unittest test_supervisor_ownership test_git_broker test_broker test_scope_broker -q
.venv/bin/python -m pip install -c constraints.txt -e '.[dev]'
.venv/bin/python -m pip check
.venv/bin/python -m ruff check src tests examples
.venv/bin/python -m mypy
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/python examples/session_store_demo.py
docker build -f Dockerfile.tests -t maxcode-supervisor-fencing-tests:local .
docker run --rm --init maxcode-supervisor-fencing-tests:local
```

Solo self-review checked every post-claim supervisor outcome write, mandatory
original-generation checks, transaction-entry races, atomic rollback, terminal
records, original-error propagation, observer reconciliation after unlock,
retained capacity/identities/receipts, live descendant cleanup, native Mac
compatibility and rollback. The implementation changes only the store's
interruption boundary and the three supervisor failure/shutdown call sites.
No independent review, hosted CI, native Xcode qualification, publication,
complete F1 recovery qualification or release is claimed.
