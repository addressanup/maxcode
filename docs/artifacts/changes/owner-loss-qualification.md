# Qualify diagnostic owner-loss behavior

Tier 3, solo assurance. Start at
`40c118606863958bbaa2483bb865f230eba66afb`, with all six foundation steps complete.
Finish F1 qualification for the implemented diagnostic resources: the fixed
counter, Git preparation commands, and adopted Linux descendants. Their declared
continuity is `retained_by_owner`; recovery after owner loss is `not_recoverable`.
Canonical operation/session linkage remains F2, and future PTYs and general
file/API resources keep their later implementation gates.

The existing suites cover retained handles, foreign/forked/expired leases,
transactional generation fences, cancellation, storage exceptions and selected
process crashes. The remaining qualification gap is a systematic process-crash
matrix around durable ownership/launch/exit/terminal writes. Add dedicated test
workers that exit without cleanup immediately before or after the selected
SQLite commit, and in the spawn-to-record window. Use real counter and Git
execution, isolated temporary repositories/databases, and actual Linux scopes.

Acceptance:

- Crashes before a claim commits leave one queued request and no child launch;
  retry can execute that original request once. A committed claim is never
  automatically replayed after owner loss.
- Admission, PID recording, fixture start, resource exit, workspace preparation
  and readiness, scope emptiness, interruption and final completion preserve
  exactly the committed side of each crash boundary. Process crashes exercise
  rollback and lost acknowledgment; they do not claim power-loss durability.
- Reconciliation preserves task/run/launch/resource identity, original receipts,
  confirmed resource exits and retained workspace effects. Repeated status,
  cancel, direct dispatch and service dispatch neither signal stored PIDs nor
  reconstruct handles or duplicate an uncertain operation.
- Interrupted runs retain capacity, even when all recorded resources exited or
  an empty scope was committed. Only committed confirmed terminal outcomes
  release it; prove another task's admission on both sides of that distinction.
- Real descendant tests cover loss before and after adoption persistence and
  retain unknown scope outcomes without PID-based recovery. Existing stale
  owner, cancellation, signal denial and storage-failure suites remain required.
- Run focused tests, the complete Linux/native macOS suites, package install,
  dependency checks, lint, types and the demo. Record the supported scope and
  actual environment; conclude F1 only if all declared obligations have evidence.

Risk/rollback: test workers must have finite children, crash only inside private
fixtures, and use captured subprocess handles for test-worker cleanup. Production
behavior, CLI, schema, database format and recovery policy stay unchanged unless
qualification reproduces a defect that requires an in-scope repair. Revert this
test/documentation commit for rollback; do not delete or release live runtime
resources. This is solo self-review, not independent audit or release approval.

## Declared recovery contract

| Diagnostic resource | Live ownership and identity | Owner loss / supported recovery |
|---|---|---|
| Fixed counter on Linux/macOS | Original run lease, task/run/resource identity and generation; retained `Popen`. | Unsettled record becomes `unknown`; no handle reconstruction, takeover or replay. |
| Supervisor-owned Git command on Linux/macOS | A distinct resource per command in the same claimed generation; retained `Popen`; bounded command/output contract. | Same nonrecoverable process contract; retain workspace intent/effects for inspection. A ready workspace remains ready; interrupted preparation is not retried. |
| Adopted descendant in opt-in Linux subreaper scope | Retained pidfd and verified child relationship, linked to the original root resource and run generation. | Unsettled recorded children and active/pending scope become `unknown`; unrecorded descendants cannot be inferred absent. No PID/pidfd reconstruction or scope reopening. |

All three declare `retained_by_owner` continuity and `not_recoverable` owner
loss. No recovery codec exists for these handles. The stable diagnostic
command-attempt identity is its resource ID within the task/run; canonical
operation/session linkage is the next F2 build. Run/service locks remain local
OS ownership evidence, never portable credentials or reconstructed locks.

Confirmed direct-child exits cover only that declared scope. Linux scope
emptiness additionally requires the kernel observation and settled resource
records. Neither direct-child evidence nor an empty resource list establishes
arbitrary-descendant cleanup on macOS. An interrupted reservation remains held
even if resources had already exited or Linux emptiness was committed before
the owner died. There is no automatic or manual force-release protocol in this
profile; any future recovery mechanism needs its own authority and evidence.

## Qualification matrix

`tests/owner_loss_worker.py` exits the actual supervisor process without cleanup
before or after the chosen SQLite `COMMIT`, or just after a retained `Popen`
returns and before its PID record. `tests/test_owner_loss.py` verifies the
durable side against independent state assertions, reopens the database,
reconciles repeatedly and checks event/output/identity preservation. It rejects
reconstructed brokers, repeats original submissions and cancellation receipts,
and exercises direct/service admission while capacity is uncertain. An
uncommitted claim can execute once; a committed completion permits a distinct
task. Tests use real fixed counters and Git commands in private repositories.

| Crash boundary | Required observed result |
|---|---|
| Run claim, before/after commit | Before: queued, no child or reservation, safe original-request retry. After: interrupted after lock reconciliation, retained reservation, no replay. |
| Root admission, before/after commit | Zero or one durable root intent respectively; no child was spawned at either boundary. A committed run claim still retains uncertainty. |
| OS spawn before PID recording | One actual launch, `launching` record with no PID; reconciliation records unknown outcome without another attempt. |
| Root PID and fixture-start commits | Keep only committed PID/start fields and events; never derive missing run fields from resource PIDs. |
| Root exit, before/after commit | Before: the uncommitted exit is lost and outcome remains unknown. After: preserve the recorded exit; run interruption still retains capacity. |
| Workspace intent/readiness, before/after commit | Preserve the committed intent/state, source and worktree effects; never replay preparation. A committed ready workspace survives run interruption. |
| Linux scope-empty commit | Before: active scope becomes unknown. After: retain committed emptiness; an unfinished run still retains its reservation. |
| Interruption, before/after commit | Rollback or preserve the complete transaction; later reconciliation yields one interruption without duplicate effects. |
| Run completion, before/after commit | Before: interrupted and capacity retained despite child exit. After: preserve completion and release capacity for a distinct task. |
| Linux adoption, before/after persistence | A real retained pidfd can be lost before or after its descendant record; either case leaves the scope unknown and prevents recovery/replay. |

The root matrix has 34 cases on each platform's direct-child profile, plus 38
Linux subreaper cases: 72 on Linux and 34 on native macOS. The existing real
descendant crash test now covers four counter/Git and pre/post-adoption variants.
Finite fixtures avoid depending on stored PIDs for cleanup.

Existing evidence completes the other F1 obligations:

| Obligation | Test evidence |
|---|---|
| Stable retained handles, original lease/generation, reopened-store continuity; foreign, expired, forked and stale rejection | `test_broker`, `test_git_broker`, `test_scope_broker` |
| Transactional fences for admission, output, exit, workspace state, scope and supervisor failure writes | Broker/scope suites and `test_supervisor_ownership` |
| Fork-safe run/service lock release and genuine owner loss | `test_control_locks` |
| Cancellation, TERM/KILL, signal denial, launch/write failures and no false scope confirmation | `test_processes`, `test_runtime`, `test_linux_scope`, `test_workspaces` |
| Duplicate starts, dispatch restart, retained interrupted reservations and confirmed-terminal admission | `test_runtime`, `test_queue`, and the new crash matrix |

These establish the diagnostic portions of AT-03/09/10/26 only. Full release
outcomes still require canonical sessions, PTYs, native service/enforcement
profiles, model/resource continuity and the remaining Foundation/agent stages.

## Verification and self-review

9 October 2026:

| Check | Result |
|---|---|
| Native crash matrix | All 34 direct-child cases pass; the two Linux-only matrix methods skip. |
| Linux crash/adoption matrix | All 72 root-process cases and four descendant-adoption variants pass. |
| Complete native macOS suite | 226 tests run: 194 passed, 32 Linux-only skips, 42.744 seconds; macOS 27.0.1 arm64, Python 3.11.15, SQLite 3.53.1, Git 2.54.0 (Apple Git-157). |
| Complete Linux suite | All 226 tests pass, no skips, 103.587 seconds; UID 10001, Linux 7.0.12 linuxkit aarch64, Python 3.11.17, SQLite 3.40.1, Git 2.39.5. |
| Package/dependencies | Constrained native editable installation and dependency check pass; the pinned Linux image reuses the unchanged constrained wheel installation and passes its dependency check. |
| Static checks/demo | Ruff, mypy (17 source/demo modules) and persistence demo pass on both platforms. |
| Documentation | Local links and diff whitespace pass. |

After the full suites, self-review strengthened workspace-state assertions in
the new matrix: reconciliation must preserve ready/requested metadata exactly
and retain preparation identity/plan while marking it interrupted. The complete
affected matrix passed again on both platforms (6.582 seconds native, 12.514
seconds Linux including descendant crash variants). Runtime source was unchanged
throughout; this change adds tests and qualification documentation.

```sh
PYTHONPATH=tests .venv/bin/python -m unittest test_owner_loss -q
.venv/bin/python -m pip install -c constraints.txt -e '.[dev]'
.venv/bin/python -m pip check
.venv/bin/python -m ruff check src tests examples
.venv/bin/python -m mypy
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/python examples/session_store_demo.py
docker build -f Dockerfile.tests -t maxcode-owner-loss-tests:local .
docker run --rm --init maxcode-owner-loss-tests:local
docker run --rm --init -e PYTHONPATH=tests maxcode-owner-loss-tests:local python -m unittest test_owner_loss test_linux_scope.LinuxScopeTests.test_supervisor_crash_does_not_reconstruct_pidfd_ownership -q
```

Solo self-review checked that crash hooks reach real write transactions and OS
spawns, that pre/post-commit assertions do not rely on a status call hiding an
incorrect write, and that a missing checkpoint fails the test. It checked event
and output preservation, original receipts, workspace metadata/effects,
nonrecoverable handles, queue admission, finite fixtures, temporary storage,
native-platform scope and compatibility. No independent review or hosted CI is
claimed.

F1 is complete for the declared diagnostic ownership/recovery contract above.
The next bounded build is F2 canonical task/run/session integration. This result
does not add a recovery codec, release interrupted capacity, qualify arbitrary
agents/native Xcode, or finish F3–F6 and the product's Foundation delivery gate.
