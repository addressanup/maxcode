# Bind new diagnostic runs to canonical session checkpoints

Tier 3, solo assurance, based on `7ca7230cc080283869a0c07746c68844a95851cf`.
All six foundation criteria remain complete. This is the first bounded F2
slice: one canonical session per newly submitted diagnostic run, with an
immutable checkpoint linked to every task-control event in the same transaction.

The v1 model snapshot requires instructions and a configured model. Keep it
unchanged. Add an explicitly diagnostic v2 envelope with empty instructions and
conversation, epoch zero, a null model profile, a typed task-control reference,
and an integrity-checked blob of the diagnostic state observed at that event.
It is not dispatch-ready model state. Canonical operation/resource projection,
conversation production, legacy-run binding and sequential runs remain later F2
slices. Output bytes retain their existing independent replay stream.

Use the existing SQLite transaction boundary. Database format 2 records the
session's writer; public checkpoint import/commit cannot mutate runtime-owned
sessions or create another session for their task/run. Runtime format 6 adds a
nullable session identity and foreign-key-backed event/checkpoint correspondence.
New submissions bind atomically; preexisting runs remain explicitly unbound and
keep their original receipts and events. No historical authority is invented.
Supervisor owner/generation checks and live broker leases continue to fence all
existing execution writes. Cancellation and owner-loss reconciliation continue
through the same task-control boundary. No new execution capability is admitted.

Acceptance:

- Submission, event, canonical revision/blob, correspondence and request receipt
  commit together. Concurrent duplicate submissions produce one identity.
- Each linked event resolves the same task/run/session and exact version after
  reopen. Store-event sequences remain separate from typed task-control cursors.
- Direct standalone writes cannot replace the managed session, including through
  a different session ID or an internal receipt key. Stale owner/generation writes
  leave both task and canonical history unchanged.
- Storage faults and real process exits before/after submission and transition
  commits preserve only the committed side, without orphan or split identities.
- Format-1 canonical data and runtime formats 1–5 retain their historical bytes;
  each failed format migration rolls back. The canonical and runtime upgrades
  are separate transactions, so a runtime failure can retain a completed
  canonical upgrade. Unknown formats and invalid diagnostic envelopes
  fail closed. Old binaries reject the new database format.
- Focused tests, full native macOS/Linux suites, constrained installation,
  dependency checks, lint, types and persistence demo pass; record actual results.

Rollback requires stopping runtime processes and restoring a consistent
pre-migration database backup with the matching code. Reverting code alone must
reject format 2/6, not reinterpret it. Do not downgrade a live database, discard
retained diagnostic evidence, signal saved PIDs, or release uncertain capacity.
Verification uses only private temporary databases/processes. Self-review is
solo; no independent audit, publication or release qualification is claimed.

## Implementation and self-review

`TaskStore._event` creates the checkpoint within each existing control transaction;
no nested connection or post-commit mirror is used. Deferred session foreign keys
permit the initial task/event/header write order without an orphaned committed
reference. The correspondence table references both the task event and exact
canonical revision. A task-identity index keeps collision checks indexed. The
public session writer rejects diagnostic envelopes and competing identities before
receipt lookup; knowing an internal receipt key grants no additional authority.

The 14 integration tests cover real counter completion, duplicate submission and
claim races, standalone/runtime collisions, original owner/generation rejection,
seven storage fault locations, multi-event interruption rollback, 11 submission
process-crash boundaries, both sides of claim commit, legacy compatibility,
failed canonical migration, invalid envelopes, and blob corruption/identity.
The existing F1 owner-loss matrix now also verifies every event/checkpoint link
before and after reconciliation on both supported execution profiles. Migration
fixtures remove current session evidence before constructing older runtime
formats; they do not pass by retaining new columns under an old version marker.

Solo self-review covered transaction boundaries, original receipts, identity
collision races, snapshot/blob integrity, namespace separation, absence of model
configuration, migration rollback, package schema inclusion and continued owner
fencing. Existing live-lease, fork, broker, interruption, descendant and queue
tests remain required. Output advances independently, and its historical counts
are explicitly limited to each checkpoint's event instant. No resource handle
reconstruction, capacity release or execution expansion was added.

## Verification

9 October 2026. The final native macOS suite passes 208 tests with 32 Linux-only
skips (240 total, 48.081 seconds). Environment: macOS 27.0.1 arm64, Python 3.11.15,
SQLite 3.53.1, Git 2.54.0 (Apple Git-157). Constrained editable installation,
`pip check`, Ruff, mypy (17 source/demo modules), persistence demo, local document
links and diff whitespace pass.

The initial complete Linux run found two deadline misses in the deep-chain
emergency-cleanup test (cancel/shutdown modes; 240 tests in 264.398 seconds).
It retained explicit scope uncertainty; it did not publish false cleanup.
An isolated rerun passed all three modes in 12.192 seconds with unchanged code
and deadlines. A diagnostic ledger profile measured 90 adoption/state writes in
0.505 seconds, including profiler overhead. Review removed a duplicate read/hash
of each new state blob while retaining the same integrity/identity checks, and
strengthened the migration-fault test to compare the complete database dump.
No cleanup deadline, test obligation, or ownership fence was relaxed. Both full
platform suites were then repeated on the revised source.

The final Linux run passes all 240 tests, with no skips, in 112.603 seconds.
Its preceding focused run passes all 15 integration/deep-chain tests in 13.703
seconds. Environment: UID 10001, Linux 7.0.12 linuxkit aarch64, Python 3.11.17,
SQLite 3.40.1, Git 2.39.5, container-local storage in the pinned test image.
Constrained wheel installation, dependency check, Ruff, mypy and persistence demo
pass. Native and Linux full suites cover the final source and strengthened
migration assertions; subsequent edits are documentation only. The initial
deadline misses remain a timing limitation under variable host load, not a claim
of unbounded cleanup or proof of release-platform performance.

```sh
PYTHONPATH=tests .venv/bin/python -m unittest test_task_sessions test_owner_loss -q
.venv/bin/python -m pip install -c constraints.txt -e '.[dev]'
.venv/bin/python -m pip check
.venv/bin/python -m ruff check src tests examples
.venv/bin/python -m mypy
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/python examples/session_store_demo.py
docker build -f Dockerfile.tests -t maxcode-f2-sessions-tests:local .
docker run --rm --init -e PYTHONPATH=tests maxcode-f2-sessions-tests:local sh -c 'python -m pip check && python -m ruff check src tests examples && python -m mypy && python -m unittest test_task_sessions test_linux_scope.LinuxScopeTests.test_deep_chain_has_full_drain_then_recorded_emergency_cleanup -q && python -m unittest discover -s tests -v && python examples/session_store_demo.py'
```

This completes the bounded new-run binding slice. F2 remains partial;
canonical operation/resource projection and
legacy binding follow. Native Xcode, complete Foundation, inference, hosted CI,
release and deployment remain outside this result.
