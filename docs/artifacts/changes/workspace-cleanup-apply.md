# Guarded diagnostic workspace cleanup apply

Tier 3, solo assurance. Baseline `c1edccae4d4b24b10871db354fbfe58dbd7e7182`.
Verified implementation candidate `eb5ffa2c344311da69e2d649d338eafb1d222390`.
One intent: explicitly apply a current clean cleanup plan to an owned, stopped
diagnostic workspace, preserving the source checkout and durable task/blob data.
Implementation and verification use disposable repositories only.

## Contract and effect protocol

- Preview remains read-only. Version 2 plans bind bounded physical content and
  Git evidence; older informational preview IDs cannot be applied.
- Apply acquires the original run lock, checks settled diagnostic process and
  terminal evidence, current source/worktree/branch identities, clean contents,
  and retained references. Interrupted or uncertain ownership blocks removal.
- Commit one durable cleanup intent and canonical task event before Git effects.
  Hold a SQLite write transaction during the final recheck and effect sequence
  so concurrent task/import writes cannot introduce an unseen retained reference.
  Durable reservations reject later task source dependencies on cleanup paths,
  even after a crash/completion; uncertain cleanup blocks new opaque imports.
  This closes the post-client-death window for an in-flight Git child.
  WAL reads remain available; other writers can hit the existing five-second
  busy timeout. Git commands retain their existing bounds.
- Unlock only the expected runtime lock, remove through Git without force,
  and compare-and-delete only the recorded branch at the expected base revision.
  Never reset, stash, recursively delete a path ourselves, or remove blobs.
- Persist a successful outcome before acknowledgment. A retry of the same plan
  returns recorded evidence. Any crash or failure after durable intent is
  conservatively unknown and never automatically repeats Git effects. There is
  no recovery/force-retry command in this slice.
- Preserve extended attributes/resource forks by refusing removal. Scan bytes,
  symlink targets and physical revisions with entry/byte/depth/time budgets;
  macOS uses native no-follow xattr queries, Linux the Python OS API. The
  Mac host's automatically attached `com.apple.provenance` is allowed and hashed;
  all other attributes block cleanup.
- The existing trusted diagnostic profile applies. External editors/Git writers
  do not obey runtime locks; repeated checks are not filesystem isolation or
  protection against hostile same-user mutation. No arbitrary execution claim.

## Verification plan

Real disposable worktrees on native macOS and Linux: clean deletion with dirty
source/history preservation; stale content/revision/path/ref/retention checks;
active, unknown and live-lock exclusion; concurrent requests; interrupted Git
effects, intent/outcome commit failures and lost acknowledgment; repeated apply
without repeated effects; additive runtime format migration and canonical event
correspondence. Run focused checks before full suites, lint/types and demo.

## Rollback and limits

Runtime format 8 prevents older code from ignoring cleanup intent. The semantic
migration preserves existing workspace JSON, events and receipts. Code rollback
requires a consistent pre-upgrade database backup and reconciliation with actual
filesystem effects; restoring a database cannot undo deletion. Clean base files
remain in Git objects, but recreation/recovery is not implemented. Never lower
the format number to bypass compatibility checks. Stop supervisors before code
replacement. No release, deployment or user-workspace deletion is authorized.

## Verification

[`test_workspace_apply.py`](../../../tests/test_workspace_apply.py) adds 27
cases, including a Linux subreaper case. They use real disposable worktrees,
Git subprocesses, SQLite state and CLI schema validation. Coverage includes:

- Successful removal with staged/unstaged/untracked source data, its index,
  another workspace, previous checkpoints/blobs and original receipts preserved.
- Dirty/ignored/empty/hidden work, restored content, changed commits/reflogs,
  source/path/link/lock substitution, symbolic refs, other worktrees, opaque
  imports, special files, extended attributes and bounded/deep scans.
- Queued/live/interrupted owners, a held run lock, closed PTYs, confirmed Linux
  scope, and unknown scope. Forked/stale leases cannot authorize effects.
  Case-aliased source references and reservations block deletion on native Mac
  and conservatively on case-sensitive filesystems.
- Intent, outcome and unknown-record transaction failures; five simulated crash
  boundaries; real process exit before unlock, after each effect and after
  durable success but before acknowledgment. Retries never invoke Git effects,
  including when a user recreates the old path.
- Concurrent callers, SQL write exclusion, path-resolution/content/branch races,
  persistent source reservations and uncertain-import exclusion after client
  death. Unrelated task sources remain admissible.
- Atomic format-7 upgrade, rejected read-only upgrade, unchanged old rows and
  receipts, and canonical correspondence for every admitted cleanup event.

The earlier 24 preview tests remain, including complete SQL and source/worktree
preservation checks. Their supported-apply assertions and four historical
migration assertions now reflect runtime format 8. No deadline, shutdown proof,
retention assertion or product acceptance criterion was weakened.

Measured locally on 10 October 2026:

| Check | Result |
|---|---|
| Constrained install / dependencies | Native editable and Linux wheel installations pass; dependency checks pass. |
| Ruff / mypy | Pass on both profiles; 24 source/demo modules checked. |
| Native macOS full suite | 372 total: 330 pass, 42 Linux-only skips; 294.013 seconds. Persistence demo passes. |
| Linux focused apply suite | All 27 tests pass in 41.155 seconds. |
| Linux full suite | All 372 tests pass in 253.750 seconds. Persistence demo passes. |
| Correspondence | All 62 source/test/schema/config files match the Linux image; all 27 installed package Python/schema files match its source. |
| Contracts / documentation | Schema definitions validate; Python 3.9 syntax, local Markdown links/fences and whitespace checks pass. All 73 numbered requirements and 29 release-test definitions remain unchanged. |

Native profile: macOS 27.0.1 build 26A434, arm64, CPython 3.11.15, SQLite
3.53.1 and system Git 2.54.0 (Apple Git-157). Linux: kernel
7.0.12-linuxkit/aarch64, Debian Bookworm/glibc 2.36, CPython 3.11.17, SQLite
3.40.1, Git 2.39.5 and UID 10001. Containers use `--init` and container-local
state, with no host database mount. Final image
`maxcode-cleanup-apply-tests:local` has manifest-list digest
`sha256:8a25bb059f3f4273fa09350af9404d18fa47f20ecaa5cd76a32625c9494af7dc`;
the constrained wheel SHA-256 is
`298ed6f8c3bf92ade78303154cd50784a77208eb7f98d53d2348829313078ee6`.
The [Dockerfile](../../../Dockerfile.tests) and dependency pins are unchanged.

Reproduce after the README's constrained installation:

```sh
.venv/bin/python -m ruff check src tests examples
.venv/bin/python -m mypy
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/python examples/session_store_demo.py
docker build -f Dockerfile.tests -t maxcode-cleanup-apply-tests:local .
docker run --rm --init maxcode-cleanup-apply-tests:local sh -c 'python -m pip check && python -m ruff check src tests examples && python -m mypy && python -m unittest discover -s tests -p test_workspace_apply.py -q && python -m unittest discover -s tests -q && python examples/session_store_demo.py'
```

The first Linux full run completed 371 tests in 356.539 seconds with one existing
cancellation case failing: it slept 100 ms after observing `running`, then cancelled before
the first byte arrived and asserted nonempty output. Running proves admission,
not output readiness. The test now waits within its existing 60-second positive
readiness allowance for observed output before cancelling, keeps every shutdown
assertion and additionally checks that the observed byte prefix survives. No
product code or deadline changed for this repair. Its focused check passes on
native Mac (0.234 seconds) and Linux (0.275 seconds). The subsequent case-alias
retention guard adds one regression. Both final full suites above include that
change and the readiness repair; byte correspondence confirms the same source
and tests in the final Linux image.

## Solo self-review

Self-review covered destructive scope, source/retention protection, current-plan
and run-lock checks, effect ordering, uncertainty/idempotency, concurrent
admission, historical compatibility, platform differences and rollback.
Development checks exposed Git's normal base-valued `ORIG_HEAD`/empty refs
directory and the expected unlocked inventory change; the comparison now permits
only those specific observations. They also caught the doctor schema's missing
format-8 value and macOS's absence of Python `os` xattr APIs. Native signatures
were checked against the installed SDK; tests exercise the native binding and
user-attribute preservation. The host's automatically attached provenance value
is hashed instead of rejecting every fresh checkout. Self-review also added the
durable admission reservations and nullable retention evidence for unknown
outcomes. A final native probe confirmed that two case variants can resolve to
different strings while naming the same directory; Unicode/case-conservative
overlap checks and a regression close that retention gap before final
verification.

No external writer exclusion, general retained-output resolver, unknown-effect
recovery, host power-loss guarantee, arbitrary-process cleanup, hosted CI,
native Xcode qualification or release claim is made. Repeated physical checks
and unforced Git removal do not make external edits atomic. All shared-database
writers must use the upgraded package. The full F4 integration qualification is
the next bounded slice.
