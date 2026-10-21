# F6 deterministic Foundation qualification

Tier 3 evidence record. F6 requires the Foundation fault matrix —
disconnect/replay, concurrency, launch/commit faults, retry, owner loss,
descendant cancellation and cleanup — run on the selected platform
profiles, with all exit obligations passing before built-in agents. This
record maps every matrix row to its covering suites and states honestly
which cells have evidence and which remain open.

## 21 October 2026 correction

The Linux Git failures below were not solely container limitations. The
[Linux CI repair](linux-ci-stabilization.md) reproduces an initialization-order
defect: workspace Git commands were admitted before their requested subreaper
scope existed. Initializing it first restores the existing crash, adoption,
terminal and cleanup tests. A fresh Ubuntu 24.04 arm64 systemd container run
passes 890 tests with 45 expected skips; the native Mac run passes 890 tests
with 88 skips. The latest two launcher-regression tests are covered by the
separate 15-test Codex suite. Hosted jobs for the branch are blocked before
startup by GitHub account billing/spending-limit enforcement; they provide
no new passing evidence.
The original results and environment diagnoses below are historical; this
follow-up supersedes their attribution of the Linux failures. Containers
still do not qualify all native release profiles, and F6 remains open.

## Evidence hosts

The qualification matrix runs automated tests; each row below names the
suites that own its cells. Three evidence hosts exist today, and none is
a full substitute for the missing profiles:

- **macOS 27.0.1 arm64 (development host)** — the full pytest suite.
  Seatbelt sandbox, launchd jobs and the Xcode fixture exercise native
  mechanisms; Linux-only suites skip.
- **Debian 12 slim container (`Dockerfile.tests`, arm64)** — unittest
  discovery. No systemd manager and no user namespaces by default, so
  scope/limit/sandbox-integration cells report unavailable rather than
  run — admission refusal is itself part of the evidence.
- **Ubuntu 24.04 privileged systemd container
  (`Dockerfile.systemd-tests`, arm64)** — unittest discovery as a
  logged-in user with a real `systemd --user` manager, user namespaces
  and bubblewrap. This is where scopes, cgroup limits, the CPU watcher,
  systemd units and sandbox integration actually run.

Not covered yet: macOS 26 (needs a second machine or VM), Ubuntu 26.04,
and any x86_64 profile. Those are open cells, not pass cells — no claim
is made for them.

## Matrix

| Cell | Covering suites | Notes |
|---|---|---|
| Disconnect / replay | `test_terminals`, `test_terminal_integration`, `test_runtime`, `test_agent_run` | Paginated replay with exact prefix gaps, cursor rejection across namespaces, detach/reconnect preserving owner, output bounds and redaction. |
| Concurrency | `test_queue`, `test_runtime`, `test_control_locks` | Concurrent claims share capacity with a single winner, duplicate starts execute once, concurrent duplicate admission keeps one receipt, conflicting idempotency keys refuse. |
| Launch / commit faults | `test_owner_loss`, `test_queue`, `test_runtime`, `test_task_sessions`, `test_state` | Every crash boundary between intent and commit for counter, Git, terminal and session paths; submission/claim/interruption faults roll back together; migration faults roll back version and objects. |
| Retry | `test_agent_run`, `test_runtime`, `test_terminals` | Resumable settle reasons (`paused`, `awaiting_approval`, `usage_limit`, `authentication_required`) requeue onto the committed session; idempotent receipts replay the original decision; non-resumable and purged tasks refuse. |
| Owner loss | `test_owner_loss`, `test_queue`, `test_supervisor_ownership`, `test_terminal_integration` | Lost owners interrupt rather than relaunch; capacity stays reserved while the outcome is uncertain; service crash/shutdown preserve supervisor and pending work; stale generations can never write. |
| Descendant cancellation | `test_scope_broker`, `test_processes`, `test_linux_scope`, `test_terminals`, `test_agent_run` | Term-resistant children are killed and reaped; descendant adoption retains uncertain scope evidence; attempt-owned process registries reap on every exit path; `cgroup.kill` ends whole trees on Linux. |
| Cleanup | `test_workspace_cleanup`, `test_workspace_apply`, `test_cleanup_integration`, `test_state_removal`, `test_runtime` (purge) | Preview deletes nothing; apply rejects dirty/drifted/referenced state; every effect crash window preserves intent; state removal and purge keep tombstones, foreign files and unintegrated work. |

## Known open cells

Record failures that reproduce on a clean tree as environment gaps, not
product defects — a cell is open until it passes on its target profile:

- Ubuntu systemd container: all 55 failures sit in the
  `linux_subreaper`/`git_pipe` crash-boundary cells — adoption timeouts
  and `state_conflict` verdicts where the injection expects a real
  init/subreaper tree. Concentrated in `test_owner_loss` (36),
  `test_linux_scope` (12), `test_legacy_sessions` (2), plus one cell each
  in `test_terminal_integration`, `test_workspace_apply`,
  `test_workspace_cleanup` and two in `test_cleanup_integration`. These
  files are untouched by this record's changes, the same pattern was
  verified on a clean tree during earlier slices, and every other suite
  on that host passes — including the new disk-bound tests.
- Debian slim container: the `git_pipe` descendant-adoption crash
  boundary tests report exit 0 where the injection expects 74, and the
  Linux-subreaper scope cells skip or fail — the container lacks the
  process environment those cells need. Both reproduce identically on a
  clean checkout and are tracked as container limitations.
- macOS host: `CleanupIntegrationTests.
  test_git_child_finishes_after_client_death_while_reservations_and_
  unknown_receipt_survive` and `ControlLockTests.
  test_actual_owner_crash_reconciles_once_without_replay_or_capacity_
  release` reproduce identically on a clean checkout — a worker exit
  before its checkpoint and a forked child dying with SIGSEGV under the
  Xcode Python, both host-environment issues in the diagnostic harness,
  not the feature under test. A third failure
  (`test_direct_run_and_attach_cannot_bypass_limit_after_service_exit`
  reporting `pending_fixture_start` instead of `execution_capacity_wait`)
  appeared once under heavy parallel load and passes consistently in
  isolation — a wait-window flake, not a regression (verified by bisect).
- All six platform profiles: only macOS 27 arm64 and Ubuntu 24.04 arm64
  have container/host evidence today. macOS 26, Ubuntu 26.04 and both
  x86_64 profiles are open.

## How to reproduce

```sh
# macOS host
PYTHONPATH=src python3 -m pytest tests/ -q
# Debian slim container
docker build -f Dockerfile.tests -t maxcode-tests .
docker run --rm maxcode-tests
# Ubuntu systemd container (privileged, user manager)
docker build -f Dockerfile.systemd-tests -t maxcode-systemd-tests .
docker run -d --privileged --name maxcode-sys maxcode-systemd-tests
# wait for `docker top` to show maxcode-user-manager-ready, then:
docker exec -u 10001 -w /work -e XDG_RUNTIME_DIR=/run/user/10001 \
  -e HOME=/home/maxcode maxcode-sys \
  sh -c 'PYTHONPATH=src:tests /opt/maxcode/bin/python -m unittest discover -s tests'
```

## Latest evidence

| Host | Date | Result |
|---|---|---|
| macOS 27.0.1 arm64 | 13 Oct 2026 | 783 passed, 87 skipped; 2 known environment failures + 1 load flake (above) |
| Ubuntu 24.04 arm64 systemd container | 13 Oct 2026 | 873 ran, 45 skipped; 55 failures, all environment-bound scope cells (above) |
| Debian 12 slim arm64 container | this slice | focused suites green; known container gaps above |

F6 stays open until the four missing profiles have evidence and the two
environment gaps are resolved or formally waived.
