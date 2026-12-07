# Codex CLI external-agent adapter

Tier 3, solo assurance. The user selected this adapter on 21 October 2026
after the built-in ChatGPT plan path stopped at its unauthorized counting
endpoint. Use the installed Codex CLI's own sign-in without reading or
copying its tokens and without changing built-in inference admission.

## Scope and acceptance

Add the explicitly selected `harness run --fixture codex` path, requiring a
bound Git workspace. Pin the tested CLI version and `codex exec` JSONL mode,
`workspace-write`, no approvals, ephemeral execution, a pinned model and
ignored user configuration. Disable child agents for this bounded profile.
Reuse supervisor ownership, time/output bounds, cancellation, owner-loss
reporting, interrupted-task re-execution and candidate verification/export.
Only a complete `turn.completed` event can establish a successful adapter
result; missing, truncated, malformed and failed terminal events cannot.
Report effective controls and limitations through doctor.

Cover discovery/version refusal, pinned argv and scrubbed environment,
success/failure/truncation parsing, actual supervised edits, verification,
acceptance/export, cancellation and owner loss with deterministic stubs on
Linux and macOS. Run a real bounded coding task using the existing Codex
sign-in, then check its candidate independently. User acceptance is recorded
against that specific verified candidate. Keep live artifacts outside this
repository and never record credentials. Run relevant lint, types, lifecycle
regressions and full platform suites before handoff.

## Risks and rollback

Codex controls its internal tools and native sandbox; Maxcode controls the
outer process lifecycle and candidate completion. This profile does not
provide Maxcode's per-tool approvals, token/dollar caps, mid-run pause or
native session continuation. `resume` is re-execution after interruption and
may encounter prior partial edits. Root-process exit on macOS cannot prove
whole-tree descendant cleanup. Explicit `--sandbox` adds Maxcode's outer
OS sandbox; a missing backend refuses instead of falling back. Other Codex
versions are not admitted without new evidence. Revert to remove the new
opt-in adapter; retained task data remains exportable by the matching code.
No database migration is planned.

Sources: [non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode)
and the installed `codex-cli 0.163.0` help. This uses locally saved Codex
authentication, not ChatGPT plan tokens sent to another endpoint.

## Verification and self-review

The new adapter suite passes on the native Mac (15 tests, one Linux-only
skip). The Ubuntu adapter/Claude regression passes 31 tests, including
Codex with the requested Linux descendant scope. Full regressions pass
890 tests on the Mac (88 expected skips) and Ubuntu 24.04 arm64 systemd
container (45 skips). The two latest launcher tests additionally cover
PATH discovery before detaching and the selected installation directory
needed by Node-based Codex launchers. Lint and types pass (52 source files).

Live `codex-cli 0.163.0` executes a slug-function repair using its existing
ChatGPT sign-in. Maxcode records `external_agent_completed`, captures the
changed worktree and passes both the unchanged visible checks and 12
independent checks in disposable candidate copies. The source repository
stays unchanged. The initial function fails the independent checks, so the
checks distinguish the repair from its starting point. Explicit candidate
acceptance and export are pending the user's review. A fresh live retry
also completes and passes both contract checks plus three additional
separator cases. After removing the bytecode cache created by that additional
manual inspection and re-verifying, its source-only candidate is
`candidate-47378f8219574bdd9b4b2a6048a44b6a`, tree
`f9fcf0feb6191505da03148e3b19f097b923193f`, task
`task-fbe2c64beaef4a45853d6c22ee666cc6`.
Live artifacts: `/tmp/maxcode-live-20261021`.

Solo self-review checked exact version refusal, credential/environment
scrubbing, terminal-event requirements, failure and interruption semantics,
workspace-bound verification and backwards-compatible schema additions.
No independent audit or full release qualification is claimed.

Hosted push and PR workflows for the committed branch could not start any
steps: GitHub reports recent account payment failures or an insufficient
spending limit. This is an account-side CI blocker, not a passing hosted
test result. [PR run](https://github.com/addressanup/maxcode/actions/runs/39577951963).

## 7 December 2026 update to `codex-cli 0.173.0`

Updated `TESTED_VERSION` from `0.163.0` to `0.173.0` and separated stderr from
stdout during `--version` discovery so benign CLI warnings cannot break version
parsing. Confirmed all pinned `codex exec` flags remain supported on `0.173.0`.
Verified live on macOS with the user's saved ChatGPT subscription sign-in on an
isolated temporary copy of `evals/macos-native/tasks/semver-ordering`:
Maxcode supervised the run to `external_agent_completed` (exit 0), `harness
verify` passed the contract checks (`candidate-356e7728f0e845fbb0f23b794b40a847`),
all 10 Swift tests including hidden SemVer 2.0.0 rule-11 checks passed, and the
source repository remained untouched.
