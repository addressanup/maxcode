# Qualify diagnostic session integration

Tier 2, solo assurance, based on `15d2c07c62fb8dc2bc7e082ce6c8638148c32714`.
All six foundation steps remain complete. Close F2 for the declared diagnostic
scope: one run/session per diagnostic task, one runtime-controlled writer,
atomic event/checkpoint identity, evidence-only projections and explicit legacy
binding. This is verification work; elevate risk and repair any runtime defect
if qualification exposes one.

The component suites already cover submission/binding SQL faults and process
crashes, duplicate requests, canonical writer isolation, owner fencing,
projection integrity and legacy history preservation. Remaining integration
evidence must join those contracts to real CLI reconnect/replay, queue service
exit/restart, and Git/counter owner-loss boundaries after legacy binding.

Acceptance:

- Reconnecting clients preserve task/run/session and live owner identity. Task,
  store and output cursors remain distinct; pagination resolves exact canonical
  versions and output truncation is visible. Legacy submission receipts remain
  original while current status exposes the explicit binding.
- Service shutdown/crash and restart preserve the session of a live run and
  pending work. Cancellation releases capacity only through the existing
  terminal protocol; every subsequent control event has its exact checkpoint.
- New and legacy-bound runs retain one writer and original identities through
  counter/Git claim, admission, spawn/record, workspace, exit, scope and terminal
  crash windows. Only committed evidence survives; reconciliation retains
  uncertainty/capacity and never reconstructs a handle or replays unknown work.
- Canonical snapshots, session-store events/receipts and task-event links agree
  after reopen. Historical legacy events remain unbound; the canonical stream
  starts at the binding event, with its own sequence beginning at one.
- Focused tests, both full platform suites, constrained installation, dependency
  checks, lint/types, demo and self-review pass on the final candidate.

Use only isolated temporary databases, repositories and real test processes.
No production state, execution behavior, schema or migration change is planned.
Rollback is reverting qualification tests/docs; database compatibility remains
the existing format-2/6 contract. This closes only Foundation portions of
AT-02/03/23. Model request reconstruction, inference admission, sequential agent
runs, PTYs, native enforcement, complete Foundation and release qualification
retain their later gates. F3 requires its scheduled PTY/service decision before
implementation; this change does not select that design.

## Integration coverage and self-review

| F2 obligation | Evidence |
|---|---|
| One task/run/session and authoritative writer | [Task/session tests](../../../tests/test_task_sessions.py) cover concurrent submission/claim, standalone collisions, public writer rejection and owner/generation fences. The [shared assertion](../../../tests/session_assertions.py) now also checks the single runtime-owned header, every session-store event and request receipt, and one blob per checkpoint. |
| Reconnect with consistent typed history | [CLI runtime tests](../../../tests/test_runtime.py) start new and unbound legacy runs through separate CLI processes, bind the legacy run while its real counter is live, reconnect, cancel, replay paginated events/output and reject wrong cursor namespaces. Historical receipts remain original; current responses carry the same canonical session. |
| Output bounds and checkpoint timing | The CLI integration forces truncation, checks the exact 13 retained bytes, resumes at both cursors and checks a visible truncated stream with no duplicate bytes. Checkpoint output counts remain observations at control-event time. |
| Service continuity and queued identity | [Queue tests](../../../tests/test_queue.py) exercise graceful service exit and process death with one live-bound legacy run, one queued-bound legacy run and one new run. Reopened clients see the same owner/session; restart/cancel drains pending work once and preserves every checkpoint. |
| Claim, process, workspace and termination crash windows | [Owner-loss tests](../../../tests/test_owner_loss.py) run the complete real counter/Git commit matrix for new and legacy-bound sessions: 68 native direct-child cases, plus 76 Linux-scope cases on Linux. Original operation/resource/session identity survives; only committed evidence is retained. |
| Actual descendant adoption and uncertain owner loss | [Linux scope tests](../../../tests/test_linux_scope.py) and the new [legacy descendant cases](../../../tests/test_legacy_sessions.py) exercise eight real pre/post-adoption crash variants across fixture and Git roots. Reconciliation retains unknown scope/resource state, reserved capacity and the same session, with no recovered handle or automatic relaunch. |
| Atomic submission and explicit binding | [Task/session](../../../tests/test_task_sessions.py) and [legacy-session](../../../tests/test_legacy_sessions.py) fault suites cover SQL rollback, process death around commit, original receipt replay, import/binding races and immutable pre-binding history. Canonical versions before binding stay absent. |
| Projection fidelity and corruption rejection | [Projection tests](../../../tests/test_session_projection.py) validate original resource fields, operation identity, graph relationships, source references, historical reads and rejection of corrupt/mismatched evidence. The shared assertion applies those checks throughout the integration/crash matrices. |
| Installed CLI and repository workspace | The [workspace CLI test](../../../tests/test_workspaces.py) now verifies complete canonical history after real worktree creation, inspection and diff. The full suites retain source-checkout preservation, unsupported-repository rejection and Git cancellation coverage. |

Eight new test methods join these paths; existing tests and the common assertion
provide the remainder. No runtime source, dependency, schema, execution deadline,
database format or admission policy changes. The long-lived counters are fixed
diagnostic fixtures cancelled through normal control; crash workers operate only
inside disposable test state. Orphan test descendants use their existing finite
lifetime, and cleanup never signals a PID reconstructed from a database.

Solo self-review checked that legacy fixtures are constructed before launching
their supervisors, reused receipts retain their old bytes, cursor assertions do
not conflate task versions with store sequences, and history checks run after a
stable terminal/owner-loss boundary. Live identity checks exclude output counters
that legitimately advance independently. The native and Linux results must both
pass before recording completion. Both passed as recorded below. This is
self-review, not an independent audit.

## Verification

9 October 2026. The focused native run passes 31 tests with one Linux-only skip
(32 total, 19.507 seconds). The full native run passes 236 tests with 35 Linux-only
skips (271 total, 69.908 seconds): macOS 27.0.1 arm64, Python 3.11.15,
SQLite 3.53.1, Git 2.54.0 (Apple Git-157). Constrained editable installation,
dependency checks, Ruff, mypy (18 source/demo modules) and the persistence demo
pass.

The full Linux run passes all 271 tests with no skips in 154.431 seconds:
UID 10001, Linux 7.0.12 linuxkit aarch64, Python 3.11.17, SQLite 3.40.1,
Git 2.39.5. The pinned test image uses the constrained installed wheel and
container-local state. Dependency checks, Ruff, mypy and the persistence demo
pass. Both full suites cover the final test changes; subsequent edits are
documentation only. Runtime source remains unchanged. Local document links,
anchors, code fences and diff whitespace pass.

F2 is complete for the declared single-run diagnostic scope. This qualification
does not implement model request reconstruction or sequential agent runs, nor
complete the broader Foundation/release gate. F3's fixture PTY work follows its
scheduled platform/service decision.

```sh
.venv/bin/python -m pip install -c constraints.txt -e '.[dev]'
.venv/bin/python -m pip check
.venv/bin/python -m ruff check src tests examples
.venv/bin/python -m mypy
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/python examples/session_store_demo.py
docker build -f Dockerfile.tests -t maxcode-session-qualification-tests:local .
docker run --rm --init maxcode-session-qualification-tests:local
```
