# Diagnostic PTY integration qualification

Tier 3, solo assurance, based on `161549cfe13eb76d5fb19abaed8145ef3ecc00cf`.
All six foundation steps remain complete. Qualify the existing fixed diagnostic
terminal across the integration boundaries left by the
[durable PTY slice](durable-pty.md), repairing concrete failures in this scope.
The [platform contract](pty-platform-contract.md) remains unchanged.

Acceptance:

- Concurrent repository-backed terminals preserve distinct task/run/session,
  terminal, process and workspace identities through dispatcher restart. Mixed
  counter work obeys the same capacity limit; source edits remain untouched.
  Cross-terminal input/cursors cannot target another terminal. Both native
  direct-child profiles and Linux subreaper mode have actual execution evidence.
- A CLI process dying before or after input admission commit leaves either no
  admission or exactly one original receipt. A new CLI retry delivers one effect
  and never replays a committed write, including after the run closes.
- Real terminal output spanning several replay pages reconstructs the retained
  prefix exactly and identifies every discarded byte range. Control replay over
  100 events has continuous IDs/versions and matching canonical checkpoints.
- Preparation failure, cancellation after workspace readiness, and owner death
  around its commit do not admit a terminal afterward. Workspace effects and
  uncertain capacity remain truthful. Input before terminal readiness is rejected.
- Controlled cancellation on either side of the input dispatch decision has one
  durable ordering: queued input is rejected, or the one admitted write completes.
  Output persistence failure stops the retained child without inventing completion.
- Focused tests, constrained install, lint, types, both full platform suites,
  persistence demo and documentation checks pass after repairs and self-review.

Use disposable local repositories, private databases and fixed finite helpers.
No stored PID authorizes signaling. Preserve runtime format 7, canonical format 2,
existing schemas, dependencies and capability boundaries unless a demonstrated
defect requires a scoped repair. No release, service installation or publication
is part of this local qualification. With test/docs-only changes, rollback is a
normal code revert; any runtime repair retains the stopped-runtime/matching-backup
boundary documented for format 7. Broader Foundation and release tests stay open.

## Qualification matrix

The new [integration tests](../../../tests/test_terminal_integration.py) combine
real Git worktrees, CLI processes, PTY helpers, supervisors, dispatch service and
private SQLite state. The [test worker](../../../tests/terminal_integration_worker.py)
adds finite gates around the existing methods; it has no runtime entry point.
Workspace commit crashes reuse the existing
[PTY crash worker](../../../tests/terminal_crash_worker.py). Product runtime,
schemas, database versions, dependencies and capabilities are unchanged.

| Integration boundary | Evidence checked |
|---|---|
| Two active repository terminals plus a queued counter | Distinct owner/process/run/session/terminal/workspace identities; capacity two; one worktree edit appears only in its diff; source staged/unstaged/untracked bytes survive. A real dispatcher crash/restart preserves both owners. Cancel/quit frees capacity for the counter. Native direct-child and Linux subreaper runs are separate cases. |
| Input client death before/after admission commit | Real CLI dispatch stops without emitting its response. Before commit, retry creates one admission; after commit, retry returns exactly the recorded receipt. Repeated and post-completion retries produce only one child echo. Changed content conflicts. |
| Native large input | An observer wraps the real OS write without replacing it. The recorded accepted count and written/partial outcome must match that single call. Retries, cancellation and another retry cause no second write. |
| Longer control/output replay | Forty-eight finite input lines plus quit produce 73,998 bytes. Separate CLI calls reconstruct the first 70,000 bytes exactly across output pages and report the single gap `[70000,73998)`. More than 100 control events replay in order with unique IDs; every event matches its canonical checkpoint and historical projection after reopen. |
| Workspace failure / readiness cancellation | Invalid repository preparation closes the pending terminal without execution. A live owner paused after workspace readiness rejects input; cancellation preserves the ready worktree, admits no PTY and releases capacity. |
| Owner death around workspace-ready commit | Actual process death before/after commit retains the exact corresponding snapshot and created worktree. Reconciliation preserves session identity, marks terminal uncertainty, retains capacity and cannot relaunch. |
| Cancellation around input dispatch | Before dispatch, both pending requests become rejected. After intent commits, only that admitted request writes; the second request is rejected. The real child is stopped and terminal state closes. |
| Output persistence failure | Injected storage failure crosses the live child's cleanup path. The run/terminal remain interrupted/unknown, no unrecorded bytes are claimed, and a new supervisor cannot claim a queued counter while uncertain capacity is occupied. |

Each terminal scenario uses the shared full-history assertion: task events,
runtime/session correspondence, canonical snapshots, artifacts, receipts, resource
observations and terminal/input descriptors agree. All CLI responses are validated
against the packaged schema. Gates have a 30-second watchdog; helpers are finite,
cleanup uses durable cancellation or retained test-process handles, and Linux runs
use `--init` with container-local storage as UID 10001.

The initial native run exposed two incorrect test assumptions. A 1,024-byte write
accepted 1,022 bytes on this Mac; the runtime correctly recorded `partial` and
did not repeat the suffix. The replay fixture now uses 768-byte requests, and the
large-input case explicitly compares against the real syscall count. A separate
assertion expected capacity to prevent supervisor creation; capacity is enforced
at its transactional claim. That test now retains and waits for the short-lived
supervisor and checks that the counter has no admitted process. Neither finding
required a runtime change. The first failed assertion emitted a subprocess
resource warning; the corrected test retains that handle for cleanup.

The first Linux focused run exposed a race in the test worker's pre-dispatch
gate: input could arrive between its queue read and the real dispatch transaction.
The worker now skips that empty poll and gates the next one with observed input.
It cannot bypass the gate via a second transaction. Timeouts and runtime code are
unchanged; focused and full checks are rerun after this test repair.

The first final Linux full suite passed the new integration cases but failed the
existing 30-generation cleanup stress case under cancellation: 17 fixture
descendants were still live when the worker recorded its proof. The unchanged
case then passed all three modes in isolation (12.059 seconds). Neither runtime
code nor that test was changed; the complete Linux rerun passes all 321 tests
(193.606 seconds). The earlier full run took 213.082 seconds and failed one case.
This deadline-sensitive result is retained as a qualification limitation, not
hidden by the retry. Emergency cleanup has a separate 2.5-second best-effort budget and cannot
establish a stronger termination guarantee than its recorded scope evidence.

## Verification

Qualification candidate: `466d9e15ad7736864284811a725e2efd8ceaab27`.
The subsequent foundation assessment changes only documentation.

Recorded 9 October 2026 on the existing diagnostic profiles: macOS 27.0.1
(26A434), Darwin 27.0.0 arm64, Python 3.11.15, SQLite 3.53.1, Apple Git 2.54.0;
Linux 7.0.12-linuxkit/aarch64 in the pinned Debian Bookworm test image, Python
3.11.17, SQLite 3.40.1, Git 2.39.5, UID 10001, container-local storage and `--init`.

The final verification runs the [standard harness commands](../../foundation/harness.md)
and these focused checks before each full suite:

```sh
.venv/bin/python -m unittest discover -s tests -p test_terminal_integration.py -q
docker build -f Dockerfile.tests -t maxcode-pty-qualification-tests:local .
docker run --rm --init maxcode-pty-qualification-tests:local python -m unittest discover -s tests -p test_terminal_integration.py -q
docker run --rm --init maxcode-pty-qualification-tests:local
```

| Check | Final observed result |
|---|---|
| Constrained installation / dependency checks | Mac editable install and Linux installed wheel pass; `pip check` passes on both. The final Linux build reuses the verified wheel because runtime source is unchanged. |
| Ruff and mypy | Pass on both; mypy checks 21 modules. |
| Focused native integration suite | 13 total: 12 passed, one Linux-specific skip; 19.899 seconds. |
| Focused Linux integration suite | All 13 passed; 68.527 seconds. |
| Full native macOS suite | 321 total: 281 passed, 40 Linux-specific skips; 112.998 seconds. |
| Full Linux suite | All 321 passed; 193.606 seconds on the unchanged rerun described above. |
| Persistence demo | Passes on both, including verified retained artifact bytes. |
| Tested image / current checkout | All 57 source/test/schema/config files match byte-for-byte. |
| Documentation / patch | Local Markdown links/anchors, code fences and `git diff --check` pass. |

The final test helper repair preceded both final full suites. No subsequent
runtime or test change is part of the documentation/commit checkpoint.

## Self-review and qualification boundary

Solo self-review covered the test gates, actual versus injected effects, native
partial writes, immutable input receipts, cancellation ordering, independent
workspace/owner identities, replay pagination and gaps, canonical history, and
failure cleanup. No runtime defect or unresolved blocker was found in this
bounded qualification. All three test defects described above are corrected
without changing product contracts or extending timeouts. This is self-review;
no independent reviewer or hosted CI result is claimed.

Combined with the [native platform probes](pty-platform-contract.md) and
[durable PTY verification](durable-pty.md), the matrix completes F3 for the fixed
diagnostic fixture: client and dispatcher loss preserve live terminal ownership;
input provenance/outcomes and discarded output are explicit; cancellation uses
the declared process scope or retains uncertainty. It covers those Foundation
portions of AT-01/02/10/19 and the relevant AT-03/04/09/21 failure interactions,
not all of those release tests. General commands, model-origin instructions,
pause, runtime resize, automatic stdin forwarding, native Xcode, enforcement and
installed services remain outside this evidence. F4 starts next with read-only
workspace cleanup preview; guarded deletion is a later bounded change.

Rollback of this test/documentation-only change is a normal code revert. It
introduces no migration and requires no live-state changes. The existing format-7
rollback rule still applies when reverting across the earlier runtime version.
Local commits are the handoff boundary; publication, release and deployment are
not claimed.
