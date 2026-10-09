# Workspace Git live-resource ownership

Tier 3, solo assurance. Starting commit
`768b22e641a0ce074d32170711d86fa1c48d8ebe` has a complete six-step foundation.
Continue F1 with broker ownership of existing supervisor-owned Git preparation
commands. The counter already requires a live run lease; preparation currently
relies on its caller to retain that authority.

Share the counter's retained-handle lifecycle with one broker per Git command.
Bind all preparation commands and workspace state writes to the generation
returned by the original run claim. Preserve bounded output, fixed
Git environment, cancellation, Linux scope draining and observational client
commands. This trusted internal component adds no CLI execution capability,
recovery takeover, saved-PID control, cleanup operation or database migration.

Acceptance:

- Every owned Git launch requires the matching live run lease and original
  owner generation. Missing, expired, foreign or forked authority cannot launch
  or signal; later commands cannot silently adopt a changed generation.
- Admission persists before launch; the broker retains the real handle before
  recording success. Resource identity survives reopening the store. Each
  command has one execution attempt and declares owner loss not recoverable.
- Workspace intent, readiness, failure and cancellation writes compare the
  expected generation inside their transaction. Stale completion cannot release
  capacity or authorize fixture execution.
- Cancellation prevents later commands; launch/record/owner-loss failures retain
  uncertainty and capacity when evidence is insufficient. Emergency teardown
  uses only the original live handle and still-held lease.
- Focused fault tests and the complete Linux suite pass. Native broker and
  runtime coverage is reported separately from the existing system Git/Xcode
  license prerequisite. Counter and Linux descendant behavior remain covered.

Risks: generation checks must survive the gaps between commands and between
checks and writes; storage failures must not strand an owned live child;
preparation effects and direct-child exit must not imply whole-scope cleanup.
Keep the canonical operation/session linkage and broader resource recovery in
their remaining backlog slices.

Rollback: stop active supervisors before reverting the implementation commit.
Diagnostic format 5, CLI/schema and original receipts remain compatible. Keep
workspaces and uncertain reservations; rollback is not cleanup. Verification
and truthful self-review are recorded below.

## Implemented boundary

`CounterBroker` and `WorkspaceGitBroker` share a private process-handle lifecycle.
The Git adapter constructs its existing commands and sanitized environment,
creates a new one-attempt broker for each owned command, and retains separate
stdout/stderr collection with the existing 2 MiB cap and 30-second deadline.
Observational client Git commands still use the bounded unowned runner.

The supervisor passes its claimed generation into `ProcessOwner`; constructing
a later broker reads current state for comparison without adopting a new
generation. Workspace intent, readiness, failure and preparation-cancellation
writes compare that generation in their SQLite transaction. Existing resource
updates already compare the admitted resource generation transactionally.
The launch descriptor retains task/run/resource identity and declares
`retained_by_owner` continuity with `not_recoverable` owner loss.

One review repair closes the claim-to-owner-construction race as well as the
between-command race. Failing normal control does not authorize recovery:
emergency teardown retains the original child handle and requires its original
live lease. Unconfirmed records and interrupted capacity remain reserved.

This remains a trusted in-process API. It does not sandbox arbitrary Python or
SQLite access, qualify a native execution profile, or add an authenticated
command service. Linux adopted descendants still use their existing separate
pidfd scope machinery; extending lease fencing to those handles and qualifying
the remaining F1 recovery behavior remain next work. Canonical operation/session
linkage remains F2. Direct-child exit never authorizes workspace deletion.

## Verification and self-review

9 October 2026, final runtime source:

| Check | Result |
|---|---|
| Constrained wheel install and `pip check` in the pinned Linux image | Pass. |
| Ruff and mypy | Pass on Linux and macOS; 17 source/demo modules checked. |
| Linux full suite | 193 tests passed, no skips, 78.629 seconds, UID 10001; Linux 7.0.12 linuxkit aarch64, Python 3.11.17, SQLite 3.40.1, Git 2.39.5. |
| Native Mac suites excluding system Git workspaces | 167 tests run: 140 passed, 27 Linux-only skips, 20.939 seconds; macOS 27.0.1 arm64, Python 3.11.15, SQLite 3.53.1. |
| New coverage | 16 portable Git broker/fencing tests and two real-workspace generation-race tests; all pass in Linux, all 16 portable cases also pass natively. |
| Persistence demo | Pass on Linux and macOS. |
| Local documentation links and diff whitespace | Pass. |

The 26 native workspace tests are excluded from the native command. System Git
still exits 69 because the host's Xcode license is unaccepted; `harness doctor`
reports Git/workspace capabilities unavailable. This includes the 24 previously
blocked cases and the two new cases sharing that setup. All 26 pass in Linux.
No machine-wide license/settings change, hosted CI or release qualification is
claimed. The portable broker tests use deterministic Python commands as Git
stand-ins; the Linux workspace suite supplies real Git integration evidence.

```sh
.venv/bin/python -m ruff check src tests examples
.venv/bin/python -m mypy
PYTHONPATH=tests .venv/bin/python -m unittest test_git_broker test_broker test_processes test_runtime test_queue test_state test_linux_scope -v
.venv/bin/python examples/session_store_demo.py
docker build -f Dockerfile.tests -t maxcode-git-broker-tests:local .
docker run --rm --init maxcode-git-broker-tests:local
```

Solo self-review checked run-claim and between-command generation binding,
transactional workspace writes, cancellation before/after creation, retained
handle cleanup after storage failure, owner-loss uncertainty, queue capacity,
Linux descendant compatibility, output/time bounds, source checkout preservation,
unchanged schema/format/receipts and rollback. The final source and tests passed
after the claim-generation repair. No independent review or published PR is
claimed. Remaining F1 work is explicit in the backlog.
