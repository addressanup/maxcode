# Diagnostic cleanup integration qualification

Tier 3, solo assurance. Baseline `4c5c1b3fb600a36dc75d924e6c71a37edeffad1e`.
Verified qualification candidate `b8e698ac31f885bdf8584612677b9de11307f22d`.
All six product foundation steps remain complete. Qualify F4's existing
[preview](workspace-cleanup-preview.md) and [guarded apply](workspace-cleanup-apply.md)
across CLI, replay, queue, ownership and persistence boundaries. Preserve the
trusted diagnostic profile and repair only demonstrated defects in this scope.

Acceptance:

- Separate CLI clients can preview/apply/reconnect without losing the original
  task/run/session, source edits, checkpoints, blobs, typed output or receipts.
  Retrying original run/input requests after cleanup cannot recreate a workspace
  or repeat execution. Saved replay cursors cross cleanup events correctly.
- Cleanup of a completed task coexists with another live workspace and a
  restarted foreground dispatcher. Dirty work and retained task dependencies
  remain protected after their owning tasks finish. Both native direct-child
  profiles and Linux subreaper mode have actual execution evidence.
- Real cleanup-client death while its admitted Git child is held leaves durable
  uncertainty. Late source dependencies/imports stay blocked after lock release,
  the finite child can finish its one admitted effect, and retries never perform
  another effect. A lost success acknowledgment returns the original receipt.
- Workspace-owner loss retains uncertainty/capacity across service restart;
  cleanup cannot turn owner loss into permission to delete or rerun.
- A migrated legacy workspace can be explicitly bound and cleaned while old
  event/receipt bytes remain intact. Every new event retains exact canonical
  correspondence. Read-only preview still performs no migration or mutation.
- Focused tests, constrained installation/dependencies, lint, types, both full
  platform suites, persistence demo and documentation checks pass.

All deletion uses disposable test repositories. Test workers have finite gates
and retain live handles where they signal children; saved PIDs do not authorize
control. Runtime/schema/database versions, dependencies and capabilities stay
unchanged unless a concrete defect requires repair. This qualification covers
the diagnostic portion of AT-29 with relevant AT-02/03/04/09/10 boundaries;
general candidate/export retention and full release outcomes remain future work.

With test/documentation changes, rollback is a normal code revert. Any runtime
repair would retain format 8's stopped-runtime/matching-backup boundary. Database
rollback cannot undo a completed Git deletion. External writers must remain
quiescent; repeated checks do not provide filesystem isolation. No publication,
installed service, native Xcode or release qualification is part of this slice.

## Qualification matrix

The 11 new [integration cases](../../../tests/test_cleanup_integration.py) use
real disposable worktrees, CLI clients, supervisors, foreground services and
private SQLite state. The [cleanup worker](../../../tests/cleanup_integration_worker.py)
adds finite gates to the existing methods and observes their effects. Owner-loss
cases reuse the existing terminal integration worker's workspace-ready gate.
There is no new runtime entry point. All CLI responses validate against the
packaged schema; new history is checked against canonical snapshots and blobs.

| Boundary | Evidence checked |
|---|---|
| Counter CLI reconnect and original run retry | Saved control/output cursors cross exactly the two cleanup events. Output, original submission receipt, run/session/process identities, old checkpoints/blobs, staged/unstaged/untracked source files and source index survive. Original run and cleanup retries add no rows or recreate a workspace. |
| Terminal replay and input receipts | Forty-eight finite input lines plus quit produce more than 100 control events and 73,998 output bytes. A client reads the first page, cleanup removes the workspace, and new clients reconstruct the retained 70,000-byte prefix with the exact discarded range. Original input receipts replay without a new write; changed/new input is rejected after cleanup. |
| Mixed queue and dispatcher restart | A completed workspace is cleaned while a different terminal owns the single execution slot and a counter waits. A real dispatcher crash/restart preserves that owner and its edits. Cancellation admits the queued counter; its clean workspace can be removed while the edited terminal workspace remains blocked. Separate direct-child and Linux subreaper cases check the declared stop evidence. |
| Retained task dependency | A dependent task completes and its own worktree is cleaned. Its recorded source still protects the parent workspace after reopening the database. A blocked parent apply changes neither files nor SQL rows. |
| Lost success acknowledgment | The real CLI is killed after removal and success commit, before emitting a response. Retries return the exact receipt without touching recreated files or adding rows. The observer records exactly unlock, remove and branch deletion. |
| Admitted removal child outlives its client | The ordinary bounded runner launches a finite forwarding child, held before it runs the original Git command. Killing the CLI releases its database/run locks; a retry records unknown while late dependent sources and an opaque import remain blocked. Releasing the child performs the admitted unforced Git removal exactly once, leaving the branch retained and the receipt unknown. Unrelated queue work can finish; later retries preserve recreated files. This tests child survival and late completion, not faults inside Git's implementation. |
| Workspace owner loss | A real supervisor is held after workspace-ready commit but before terminal admission. A live-lock apply conflicts. After process death, preview does not reconcile or mutate state; status records interruption. A restarted service retains uncertain capacity, cannot replace the owner, and cleanup remains blocked. Native direct-child and Linux subreaper cases are separate. |
| Legacy upgrade and explicit binding | A pre-binding format-5 fixture rejects read-only cleanup without migration. Normal open upgrades to format 8; explicit session binding invalidates the old plan. Fresh cleanup preserves old event/receipt bytes and binds each new event to its checkpoint from the binding baseline. |
| Overlapping cleanup clients | The first CLI is held after its durable intent. The other workspace's old plan conflicts without admitting another intent or deleting files. After the first finishes, the second still requires a fresh plan. Both final histories and exact effect counts remain valid. |

## Verification

Measured on 10 October 2026:

| Check | Result |
|---|---|
| Constrained installation / dependencies | Native editable reinstall and dependency check pass. Linux reuses the unchanged constrained runtime wheel layer; dependency check passes. |
| Ruff / mypy | Pass on both profiles; 24 source/demo modules checked. |
| Native focused integration | 11 total: nine pass, two Linux-only skips; 56.326 seconds. |
| Linux focused integration | All 11 tests pass in 31.911 seconds. |
| Linux isolated recheck | All five previously failing test methods, including their subcases, pass unchanged in 38.321 seconds. |
| Native full suite / demo | 383 total: 339 pass, 44 Linux-only skips; 474.448 seconds. Persistence demo passes. |
| Linux full suite / demo | All 383 tests pass in 366.730 seconds. Persistence demo passes. |
| Source correspondence | All 64 source/test/schema/config files match the Linux image; all 27 installed package Python/schema files match its source. |
| Contracts / documentation | All 56 Python files pass the 3.9 syntax check; schemas, 36 Markdown files, 345 local links/fences and whitespace checks pass. The 73 numbered requirements and 29 release-test definitions remain unchanged. |

Native profile: macOS 27.0.1 build 26A434, arm64, Python 3.11.15, SQLite 3.53.1,
system Git 2.54.0 (Apple Git-157). Linux: kernel 7.0.12-linuxkit/aarch64,
Debian Bookworm/glibc 2.36, Python 3.11.17, SQLite 3.40.1, Git 2.39.5 and UID
10001. Linux tests use `--init` and container-local storage without host database
mounts. Image `maxcode-cleanup-integration-tests:local` has manifest-list digest
`sha256:9b627cb8ca941dbefc89729684665370b3e0c4149f4e0c24ba592645ab75f1a2`.
The unchanged runtime wheel layer comes from the guarded-apply build; its wheel
SHA-256 is `298ed6f8c3bf92ade78303154cd50784a77208eb7f98d53d2348829313078ee6`.
Runtime, schemas, formats 2/8, dependencies, Dockerfile and CI are unchanged.

Reproduce after the README's constrained installation:

```sh
.venv/bin/python -m ruff check src tests examples
.venv/bin/python -m mypy
.venv/bin/python -m unittest discover -s tests -p test_cleanup_integration.py -v
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/python examples/session_store_demo.py
docker build -f Dockerfile.tests -t maxcode-cleanup-integration-tests:local .
docker run --rm --init maxcode-cleanup-integration-tests:local sh -c 'python -m pip check && python -m ruff check src tests examples && python -m mypy && python -m unittest discover -s tests -p test_cleanup_integration.py -q && python -m unittest discover -s tests -q && python examples/session_store_demo.py'
```

## Solo self-review

Review covered destructive scope, source/history retention, identity, typed
replay, effect/commit ordering, late completion, idempotency, live authority,
capacity, legacy compatibility, finite test cleanup and the qualification limits.
The first native run exposed one incorrect test expectation: a held run lock
returns conflict (11) before the ownership/terminal blockers can yield unknown
(7). The test now checks that ordering, then the genuine post-death uncertainty.
No runtime behavior, product deadline or preservation assertion changed.
Test teardown releases gates, stops retained service handles, cancels remaining
tasks, waits for owners' lock release and observes any admitted forwarding child
finish before deleting its disposable directory. No stored PID is used to signal.

The first Linux full run overlapped the native full suite and completed 383 tests
in 747.988 seconds with four failures and two errors, all in existing
scope/owner-loss cases. Two workers exceeded
their 60-second completion allowance (pipe-holder drain and a Git owner-loss
crash boundary). The deep-chain shutdown case retained 25 live descendants;
both denied-signal cases observed zero live descendants where their finite
fixture expected one; the installed CLI preparation case returned wait timeout
instead of completion within ten seconds. The new cleanup cases passed.
These observations do not establish a cause. All five affected test methods pass
unchanged in isolation (38.321 seconds). Rechecks ran after native verification
finished. The complete rerun passes all 383 tests in 366.730 seconds with every
existing assertion and deadline intact. The passing rerun does not establish
reliable timing under every load; the existing drain budgets and conservative
unknown outcomes remain part of the supported boundary.

External writer exclusion, unknown-effect recovery, general candidate/export
retention, host power-loss durability, arbitrary execution, native Xcode, hosted
CI and full release AT-29 remain unqualified. F4 completion is limited to these
diagnostic workspaces and the existing preview/apply contract. F5's platform,
installed-service and resource-admission decisions are the next bounded work.
