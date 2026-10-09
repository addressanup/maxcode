# Fork-safe run and service lock ownership

Tier 3, solo assurance. Starting commit
`23837ba4369bb649c83d09014d061d9468c05a63` has a complete six-step foundation.
Continue F1 with the reproduced fork-inheritance failure in the shared OS-lock
lifecycle. A child unwinding its inherited lock context explicitly unlocks the
parent's shared lock, even though the parent's run lease still reports active.
Reconciliation can then falsely interrupt a live run; the service lock has the
same defect.

Bind explicit unlock to the process that acquired the lock. Forked copies close
their own descriptor without unlocking the parent's authority. Keep the existing
rule that inherited run leases cannot authorize broker control. This is a local
ownership correction, with no new recovery, takeover or execution capability.

Acceptance:

- Normal and exceptional child context exit leave the live parent's run and
  service locks exclusive. Reconciliation preserves the run, resource identity
  and reservation while its owner still holds the lock.
- The parent can release its own lock even while a forked copy remains alive.
  Failed acquisition and later acquisition do not alter the current owner's lock.
- After actual owner loss and release of inherited descriptors, reconciliation
  preserves unknown resource outcomes and capacity, emits one interruption,
  and never signals stored PIDs, takes over or automatically replays execution.
- Exercise real fork/exit behavior and retained broker handles. Run focused
  regression tests, then the complete native macOS and Linux suites, constrained
  installation, dependency checks, lint, types and the persistence demo.

Risks: forked descriptors share the kernel lock, so closing a copy and explicitly
unlocking it have different effects. A crash can leave an inherited descriptor
holding the lock until that copy closes or exits; do not invent dead-owner proof
from stored PIDs. Ordinary runtime child launches retain `close_fds=True`.
No whole-scope cleanup claim is added for macOS or direct-child execution.

Compatibility/rollback: keep the CLI, schemas, diagnostic format 5, receipts and
recorded identities. No migration or feature flag is appropriate for an ownership
invariant. Stop active runtime processes before replacing installed code or
reverting the implementation commit. Retain interrupted capacity and workspaces.
Complete F1 recovery qualification remains separate from this bounded repair.

## Implemented boundary

The shared lock context records the acquiring process after `flock` succeeds.
Only that process explicitly unlocks it. Both parent and forked copies still
close their own descriptors on normal or exceptional exit. Run-lease invalidation
before parent unlock, lock-file inode retention, and the existing nonblocking or
bounded-wait acquisition behavior remain unchanged.

The regression reproduced a live parent's active lease alongside a successful
competing lock acquisition. Reopening the runtime then incorrectly interrupted
both counter and Git broker runs. Four real-fork broker variants and two service
variants failed before the repair and pass afterward. The tests also exercise
parent release with an inherited descriptor still open, eventual reacquisition,
and genuine owner-process exit after durable admission for both command purposes.
Repeated reconciliation records one interruption and preserves receipts, resource
identity and uncertain capacity without launching a replacement.

These are trusted diagnostic process-lifetime tests. The Git broker regression
uses a deterministic Python command; the existing workspace suite supplies real
Git coverage. Linux descendant behavior is exercised by the existing complete
Linux suite. This change does not finish F1's broader recovery qualification or
the Foundation delivery gate.

## Verification and self-review

9 October 2026, final source and tests:

| Check | Result |
|---|---|
| Focused control-lock and broker suites | 49 tests passed on native macOS. The four new test methods cover ten fork, release and crash variants; six variants reproduced the defect before the fix. |
| Complete native macOS suite | 215 tests run: 185 passed, 30 Linux-only skips, 36.018 seconds; macOS 27.0.1 arm64, Python 3.11.15, SQLite 3.53.1, Git 2.54.0 (Apple Git-157). |
| Complete Linux suite | All 215 tests passed, no skips, 83.912 seconds; UID 10001, Linux 7.0.12 linuxkit aarch64, Python 3.11.17, SQLite 3.40.1, Git 2.39.5. |
| Constrained install and dependency check | Passed on both platforms: native editable install and Linux wheel in the pinned test image. |
| Ruff, mypy and persistence demo | Passed on both platforms; 17 source/demo modules type checked. |
| Local documentation links and diff whitespace | Passed. |

```sh
PYTHONPATH=tests .venv/bin/python -m unittest test_control_locks test_broker test_git_broker test_scope_broker -v
.venv/bin/python -m pip install -c constraints.txt -e '.[dev]'
.venv/bin/python -m pip check
.venv/bin/python -m ruff check src tests examples
.venv/bin/python -m mypy
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/python examples/session_store_demo.py
docker build -f Dockerfile.tests -t maxcode-fork-lock-tests:local .
docker run --rm --init maxcode-fork-lock-tests:local
```

Solo self-review checked acquisition and release order, parent/child authority,
exceptional exits, descriptor closure, inode preservation, genuine crash
reconciliation, idempotent receipts, queue capacity, unchanged data/API contracts
and rollback. The source repair is confined to explicit unlock in `control.py`;
existing broker lease and generation checks remain in force. No independent
review, hosted CI, native Xcode qualification, publication or release is claimed.
