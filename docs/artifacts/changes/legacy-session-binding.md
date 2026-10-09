# Bind legacy diagnostic runs without rewriting history

Tier 3, solo assurance, based on `36ffad992bbb1118bfb8acb2faf608aecf3e1ab2`.
All six product foundation steps have current evidence. This bounded F2 slice
adds an explicit trusted `TaskStore.bind_session` operation for unbound legacy
tasks; opening, querying or migrating a database still leaves them unbound.

The caller supplies the observed task version and an idempotency key. In one
existing SQLite write transaction, check that version and the absence of a
binding, assign a fresh session, append `task.session_bound`, create its exact
checkpoint/blob and correspondence, and record the request receipt. The new
checkpoint uses the next task version; no checkpoint exists for earlier events.
Retried identical requests return the original receipt even after later changes.
A different request under the same key, stale version, existing binding, or
competing standalone task/run/session identity fails without partial writes.

Binding is a control-state operation, with no execution or model admission.
Preserve run/launch identity, state/reason, owner/generation, process observations,
scope uncertainty, retained output, workspace and queue capacity. Subsequent
owner-fenced transitions use the same checkpoint path as newly submitted runs.
Expose the original process-tracking mode in projections so an empty legacy
untracked inventory never implies that no processes existed or remain alive.
No CLI command, automatic binding, sequential runs or session takeover is added.

Acceptance and verification:

- Historical event/receipt bytes remain unchanged; missing historical canonical
  versions return not found. Store receipt cursors start at one independently
  of the task version/cursor at binding.
- Queued, active, terminal and interrupted legacy tasks preserve identity and
  evidence, including formats with no process tracking. Existing writer and
  owner/generation fences continue to hold after binding.
- Concurrent duplicate binds produce one session/receipt. Distinct binds,
  standalone imports and racing task transitions cannot split authority.
- Injected SQL failures and real process exits at binding writes and both
  sides of commit preserve only the committed side; retries converge once.
- Targeted tests, constrained install/dependency checks, lint/types, complete
  native macOS and Linux suites, and the persistence demo pass.

No database-format migration or live user database mutation is required. Existing
format-2/6 code can read the new checkpoints and continue already-bound sessions;
rolling code back removes the explicit binding API and the expanded projection
contract. Do not delete binding evidence or restore a backup over newer work to
undo an individual binding. Older database formats still require their existing
stopped-runtime and consistent-backup migration procedure. Qualification uses
private temporary databases and processes. The complete F2 integration gate,
native Xcode, hosted CI and release profiles remain separate work.

## Implementation and self-review

The binding mutation uses the existing `BEGIN IMMEDIATE` transaction and global
runtime request-key namespace. Its fingerprint includes task identity and the
observed version. Receipt lookup precedes current-state checks, so a lost response
can be retried after subsequent changes. Only the explicit binding event permits
an initial canonical checkpoint beyond version one. Initial creation still
rejects any competing task/run session; an existing session ID cannot be reused.
All later checkpoints retain the existing single-writer and owner fences.

Twelve new test methods cover all eight run states, runtime formats 1–5, the
baseline history gap and separate cursor namespaces, output/workspace/capacity
preservation, original receipt replay, conflicting/invalid requests, concurrent
duplicate and distinct bindings, cancellation races, standalone import collisions
and races, public writer isolation, nine SQL fault targets and eleven real
process-crash boundaries. A real counter binds while running and exits under its
original owner. Linux descendant-record tests preserve root membership and scope
uncertainty; they are ledger fixtures, while the existing Linux suite supplies
actual descendant-process coverage. Untracked projections reject invented scope
proof or resource inventory.

Solo self-review covered transaction atomicity, request/version ordering,
collision rollback, historical absence, resource evidence, execution/capacity
preservation, draft-schema compatibility, package inclusion and rollback. No
extra process work or historical scan is added to binding. The unreleased
projection v1 schema now requires `process_tracking`; consumers need the matching
schema revision. The canonical and runtime database formats remain 2/6.

A separate native compatibility probe loaded both store modules from baseline
commit `36ffad9` and used them to read and advance newly bound legacy format-1
and format-5 fixtures. Current code then verified the resulting event/checkpoint
links. This supports code rollback within format 2/6; the prior projector still
cannot project `legacy_untracked` checkpoints. It does not establish rollback
past the original format migration. This review is self-review, not an
independent audit.

## Verification

9 October 2026. The focused native session/projection/binding suite passes all
37 tests in 4.589 seconds. The complete native suite passes 231 tests with 32
Linux-only skips (263 total, 73.015 seconds). Environment: macOS 27.0.1 arm64,
Python 3.11.15, SQLite 3.53.1, Git 2.54.0 (Apple Git-157). Constrained editable
installation, `pip check`, Ruff, mypy (18 source/demo modules) and the persistence
demo pass. An initial new assertion used the wrong store-event field names;
it was corrected to the existing `type` and `payload.state_version` contract
before the successful focused and full runs.

The full Linux suite passes all 263 tests with no skips in 140.294 seconds.
Environment: UID 10001, Linux 7.0.12 linuxkit aarch64, Python 3.11.17,
SQLite 3.40.1, Git 2.39.5, container-local storage in the pinned test image.
Constrained wheel installation, dependency checks, Ruff, mypy and persistence
demo pass. Both full suites cover the final source and test changes; subsequent
edits are documentation only. Local document links/anchors, code fences and
diff whitespace pass. This completes the bounded explicit-binding slice;
F2 remains partial pending its remaining integration qualification.

```sh
PYTHONPATH=tests .venv/bin/python -m unittest test_legacy_sessions test_task_sessions test_session_projection -q
.venv/bin/python -m pip install -c constraints.txt -e '.[dev]'
.venv/bin/python -m pip check
.venv/bin/python -m ruff check src tests examples
.venv/bin/python -m mypy
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/python examples/session_store_demo.py
docker build -f Dockerfile.tests -t maxcode-legacy-sessions-tests:local .
docker run --rm --init maxcode-legacy-sessions-tests:local
```
