# Read-only workspace cleanup preview

## Intent and boundary

F4 / AT-29 starts with `harness workspace cleanup TASK_ID`: inspect the owned
worktree/reference, show observed blockers, and retain everything. Baseline
`964bc086bc32ef85683b799d9c69663baac224df`. Verified implementation candidate
`4c77e478dc5691a86563a904d9af7197e5630461`; the following docs-only checkpoint records its identity.
Tier 2, solo assurance. The six
foundation criteria remain complete; this is one sequential repository-local
slice. No arbitrary execution, cleanup apply, reference deletion, retention
policy, or release boundary is introduced.

## Implemented contract

- Open existing current-format state read-only. Do not initialize/migrate a
  database, reconcile a lost owner, acquire execution authority, or write a
  task event/receipt. Reject `--apply` before opening state.
- Report the recorded task/run/version, removal scope, Git/filesystem
  observations, retained-reference evidence, and explicit blockers. Preserve
  the original checkout, all worktrees/branches, database records and blobs.
- Validate the recorded directory/registration, source/common identity, expected
  runtime-owned path/branch and Git lock. Include changed HEAD, staged/unstaged,
  untracked and ignored files, and index flags that can hide changes.
- Block active, interrupted, legacy/unconfirmed process scope and nonclosed
  terminals. Inspect records only; a saved PID is never control authority.
- Other task workspace/source references block overlapping removal. Imported
  standalone sessions have opaque references, so their presence blocks with
  unresolved retention rather than inventing reachability. Database-contained
  output/checkpoint blobs are outside the proposed removal scope. Reference
  scans are bounded and report incomplete evidence.
- A deterministic versioned plan ID fingerprints observed evidence. It is not
  persisted, immutable content capture, authorization, or an apply credential.
  Repeat observations detect ordinary races; they cannot lock out concurrent
  edits or establish an atomic filesystem/SQLite snapshot. A later apply must
  implement its own current-plan checks, ownership exclusion, retained-output
  checks and idempotent effect protocol.

The implementation is in
[`workspace_cleanup.py`](../../../src/harness_runtime/workspace_cleanup.py),
with an opt-in read-only connection path through the two stores and runtime.
Existing callers retain their writable/default behavior. The CLI/schema add the
preview result and its separate doctor capability. No database version,
dependency, execution profile or product deadline changes. The diagnostic
command is explicitly selected by the caller; it needs no background feature
flag. The [workspace guide](../../git-workspaces.md#read-only-cleanup-preview)
defines result fields, blocker codes, limits and exit behavior.

## Verification

[`test_workspace_cleanup.py`](../../../tests/test_workspace_cleanup.py) adds 24
cases using disposable repositories and databases, with one Linux-specific
subreaper case. They cover unchanged complete SQL contents and source/worktree
bytes, index/Git metadata, dirty and ignored work, hidden index flags, committed
task work, replaced paths/Git links/source identity/locks, symbolic branch refs,
other task/worktree dependencies and retained imported blobs. Process cases
cover a live owner, cancellation, lost ownership before the final run commit,
lost readiness after real worktree creation, failed preparation, closed/unknown
terminal state, and conservative legacy/unknown scope. Queue capacity remains
reserved after owner loss.

Read-only API tests reject writes and launch before effects, preserve old
database versions, and do not create missing state. CLI results pass the packaged
schema; unsupported apply is rejected before state access. Bounded/incomplete
reference scans, ordinary filesystem/reference races and symlink-resolution
failure remain blocked. The existing workspace CLI test now checks the new
blocked preview and preserved edit; its previous assertion expected cleanup to
be an unknown command (exit 2) and failed once when preview became available.
That expectation was updated to the implemented contract, then its focused
regression passed. No runtime deadline or preservation assertion was weakened.

Local verification on 9 October 2026 (UTC):

| Check | Result |
|---|---|
| Constrained installation and dependencies | Editable macOS installation and Linux wheel build/install pass; `pip check` passes on both. |
| Ruff and mypy | Pass on both profiles; mypy checks 22 source/demo modules. |
| Native macOS full suite | 345 total: 304 pass, 41 Linux-only skips, 161.748 seconds. Persistence demo passes. |
| Linux focused preview | All 24 tests pass in 13.765 seconds. |
| Linux full suite | All 345 tests pass in 204.721 seconds; persistence demo passes. |
| Image correspondence | All 59 source/test/schema/config files match the final Linux image byte-for-byte; installed package files also match the image source. |
| Documents and contracts | All 34 Markdown files, 315 local links/anchors and fences pass; all 73 numbered requirements and 29 release-test definitions are unchanged. `git diff --check` passes. |

Native profile: macOS 27.0.1 build 26A434, arm64, CPython 3.11.15, SQLite
3.53.1, system Git 2.54.0 (Apple Git-157). Linux profile: kernel
7.0.12-linuxkit/aarch64, Debian Bookworm/glibc 2.36, CPython 3.11.17, SQLite
3.40.1, Git 2.39.5, UID 10001. The container uses `--init` and private
container-local temporary state. Image `maxcode-cleanup-preview-tests:local`
has manifest-list digest
`sha256:cf3bda1a843c13627b610ac8b3a882fae8d0949fd7bc59c8a39e55a6818afa6b`,
built from the unchanged pinned [Dockerfile](../../../Dockerfile.tests).

Reproduction after the constrained install documented in the README:

```sh
.venv/bin/python -m unittest discover -s tests -p test_workspace_cleanup.py -q
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/python examples/session_store_demo.py
docker build -f Dockerfile.tests -t maxcode-cleanup-preview-tests:local .
docker run --rm --init maxcode-cleanup-preview-tests:local sh -c 'python -m pip check && python -m ruff check src tests examples && python -m mypy && python -m unittest discover -s tests -p test_workspace_cleanup.py -q && python -m unittest discover -s tests -q && python examples/session_store_demo.py'
```

## Solo self-review and limits

Self-review covered source preservation, the absence of destructive Git/SQL
operations, read-only initialization/migration rejection, ownership uncertainty,
retained references, schema compatibility, bounded reads and future apply risk.
It added symbolic Git reference checks and explicit symlink-loop handling before
the final full suites. Python's path resolver can raise `RuntimeError` for a
symlink loop; that now becomes incomplete inspection/reference evidence.

Every preview leaves all data retained, including previews with no blockers.
Fingerprinting records observations, not all file bytes or an atomic filesystem
snapshot. It conveys no authority, freshness guarantee or compatible future apply
credential. Imported external references remain unresolved and block globally
in that database. Direct-child stop evidence does not qualify arbitrary
descendants; Linux scope evidence is used only for the declared diagnostic
profile. Guarded apply still needs an effect protocol, current evidence and
idempotency. No release, hosted CI, native Xcode qualification or independent
review is claimed.

## Rollback

No database format or on-disk cleanup state changes. Revert this code/CLI/schema
slice to remove preview support; retained workspaces and existing history remain
compatible. No production deployment or user workspace cleanup is performed.
