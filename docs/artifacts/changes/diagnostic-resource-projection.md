# Project diagnostic operations and resources from canonical checkpoints

Tier 3, solo assurance, based on `087ed4bd7f3f5eb714e2b5d8f92586efb9f2bb32`.
All six product foundation criteria remain complete. This bounded F2 slice adds
a read-only, versioned execution projection for an exact diagnostic session
checkpoint. Task control remains the only writer. No schema/database migration,
live process action, new CLI command, model execution or legacy binding is added.

`TaskStore.session_projection(task_id, version=None)` reads the bound snapshot,
state blob and task-event correspondence in one SQLite read transaction. One
deterministic operation ID identifies each admitted root process. Adopted Linux
children belong to that operation; adoption never invents another dispatch.
The projection preserves original resource IDs, owner token/generation, process
observations and source-blob pointers. It records `digest_only` argument evidence:
the existing command hash cannot recover argv/cwd or authorize a replay.

Operation outcomes describe only the root process. Run status and declared
execution-scope evidence remain separate, including uncertainty after owner loss.
Resource `live` is a historical observation at the selected event, not a present
handle claim. Every projected resource declares retained-by-owner continuity and
nonrecoverability after owner loss. A launch intent is `launching`/`unknown`, never
proof of a dispatched or running process. Reads neither reconcile ownership nor
signal saved PIDs, release capacity, create receipts or write a second ledger.

Acceptance:

- Latest and historical reads preserve exact task/run/session/version/event
  correspondence and deterministic operation/resource identity across reopen.
- Each admitted counter/Git root has one operation; adopted children reference
  an existing root with the same original owner and generation. Duplicate IDs,
  cross-task/run/owner links, missing parents and malformed records fail closed.
- Success/failure, cancellation intent, failed launch and unknown effects retain
  their actual evidence. Root exit never proves whole-scope termination.
- Missing/corrupt blobs or event correspondence fail explicitly. Concurrent
  writes cannot mix versions. Reads leave database rows and uncertain capacity
  unchanged; legacy unbound tasks reject projection without manufacturing history.
- Existing process-crash and owner-loss matrices also verify projections of all
  committed checkpoints. Focused tests, full macOS/Linux suites, installation,
  dependency checks, lint, types and persistence demo pass with recorded evidence.

Rollback is a code rollback for this slice: no persisted format or bytes change.
The earlier format-2/6 upgrade still needs its pre-upgrade backup when reverting
past that boundary. Canonical v1 model/tool snapshots remain separate; full
argument/result capture, model activation and general resource codecs are not
implied by this diagnostic projection. Explicit legacy binding and remaining F2
qualification follow before F3.

## Implementation and self-review

The projection reads only the existing bound v2 checkpoint, its verified blob,
and matching task-event row. It also checks the current canonical writer/version
against the task binding. A concurrent cancellation test commits between the
task-header and snapshot reads: the reader retains its original coherent SQLite
view, and the next read sees the new version. No new persisted field, write path,
CLI behavior or process-control code is involved.

The packaged projection schema has its own identity and explicitly marks the
view as evidence-only. Derived operation IDs are namespaced by admitted root
resource ID, so repeated identical command hashes and reused observational PIDs
remain different operations. Source pointers plus canonical ownership fields
round-trip every existing durable process-record field. Graph checks reject
duplicate resources, foreign identities, changed owner generations, missing or
out-of-order roots, invented descendant commands and contradictory scope facts.
Errors do not quote rejected contents.

Eleven new test methods cover the API, root outcomes, cancellation intent,
descendant grouping, repeat command/PID identity, conservative capacity,
concurrent reads, legacy rejection, forged graphs, event corruption and writer/
blob integrity. Eighteen malformed source variants and nine malformed event
variants exercise failures beyond ordinary digest corruption. The existing
session-history assertion now verifies every projected checkpoint and lossless
process descriptors in the root owner-loss and SQL-crash matrices. Actual Linux
descendant exit and four pre/post-adoption crash variants check those same views.

Solo self-review examined query transaction boundaries, original-owner evidence,
operation-vs-scope outcome wording, schema packaging, data compatibility,
non-replayability and rollback. It added explicit rejection of contradictory
empty/pending/unsupported scope records and task/session version drift. The final
platform runs cover these checks. This is self-review, not an independent audit.

## Verification

9 October 2026. Final native macOS testing passes 219 tests with 32 Linux-only
skips (251 total, 53.755 seconds): macOS 27.0.1 arm64, Python 3.11.15,
SQLite 3.53.1, Git 2.54.0 (Apple Git-157). Constrained editable installation,
dependency checks, Ruff, mypy (18 source/demo modules), and persistence demo pass.
The final Linux full run passes all 251 tests with no skips in 122.314 seconds:
UID 10001, Linux 7.0.12 linuxkit aarch64, Python 3.11.17, SQLite 3.40.1,
Git 2.39.5, container-local storage. Constrained wheel installation, dependency
check, Ruff, mypy, packaged-schema loading and persistence demo pass. Both full
platform results cover the final source; later edits are documentation only.

The first Linux full run completed 251 tests in 279.660 seconds with one failure:
the existing workspace CLI test's five-second wait returned exit 10 while its
task was still queued (no supervisor claim or process dispatch was recorded).
All other tests passed. That isolated test passed in 0.857 seconds with the same
image, code and deadlines. This is consistent with transient startup latency;
the failed run does not prove its cause. No test wait, runtime deadline, owner
fence or capacity rule was relaxed. The full Linux rerun above used unchanged
code. The initial deadline miss remains a documented timing limitation, not a
claim of release-platform startup performance.

Local documentation links and diff whitespace pass. This completes the bounded
diagnostic projection slice. F2 remains partial: legacy binding and remaining
integration qualification follow. No hosted CI, independent review, native Xcode,
complete Foundation, release or deployment result is claimed.

```sh
PYTHONPATH=tests .venv/bin/python -m unittest test_session_projection test_task_sessions -q
.venv/bin/python -m pip install -c constraints.txt -e '.[dev]'
.venv/bin/python -m pip check
.venv/bin/python -m ruff check src tests examples
.venv/bin/python -m mypy
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/python examples/session_store_demo.py
docker build -f Dockerfile.tests -t maxcode-f2-projection-tests:local .
docker run --rm --init maxcode-f2-projection-tests:local
docker run --rm --init -e PYTHONPATH=tests maxcode-f2-projection-tests:local python -m unittest test_workspaces.WorkspaceTests.test_cli_repository_task_and_diff_contract -v
docker run --rm --init maxcode-f2-projection-tests:local python -m unittest discover -s tests -q
```
