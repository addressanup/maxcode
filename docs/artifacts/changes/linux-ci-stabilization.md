# Linux CI stabilization

Tier 3, solo assurance. Restore the declared Linux workspace and descendant
lifecycle before attempting a live coding task. The starting commit is
`a7736def2a81d4fb55802f2add58b824b2f8f95d`.

## Problem and change

The supervisor prepares Git workspaces before initializing its requested
Linux subreaper scope. The first Git admission therefore sees a pending
scope and refuses execution. This reproduces in the existing installed CLI
test and explains the same admission traceback in hosted Ubuntu CI.
Initialize and confirm the empty scope before any workspace command.
Unavailable scope setup must settle before spawning Git or changing a
workspace. Preserve owner fencing, conservative owner-loss handling and
the distinction between root exit and confirmed descendant cleanup.

The full Debian run also exposed a test-isolation defect: the credentials
doctor test probed the real home instead of its temporary configuration
directory. A numeric container user has no writable home. Use the same
isolated configuration root as the other credential CLI tests.

## Acceptance and verification

- The existing repeated-workspace CLI regression passes on Linux.
- Scope-unavailable workspace runs fail before workspace preparation.
- Linux scope, owner-loss, session, terminal and cleanup suites pass.
- Full Linux and macOS suites, lint, types and the persistence demo pass,
  with platform skips stated explicitly. Containers supply development
  evidence rather than qualification for every supported native profile.
- Inspect the final diff and record actual results here; do not waive
  failing ownership tests as environment limitations without diagnosis.

## Risk and rollback

Ordering affects process authority and cleanup, so use the existing real
process crash matrix and stale-owner tests. No format or schema changes
are planned. Reverting this change restores the previous code and its
known workspace-admission defect without migrating stored data.

## Verification so far

21 October 2026: the original installed-CLI regression fails at the starting
commit and passes after the ordering fix. All 141 focused Linux ownership,
crash, legacy-session, terminal and cleanup tests pass in the Debian arm64
container. The native Mac suite passes (874 tests, 87 expected skips), as do
lint, type checking (51 files) and the persistence demo. The first full
Debian run executes 876 tests with 54 skips and only the credentials-doctor
test failing; after isolating its configuration root, all five credential
CLI tests pass in that same numeric-user container. A fresh Ubuntu systemd
run passes all 877 tests (45 skips), and the subsequent Codex-adapter full
regression passes 890 tests (45 skips) there and 890 tests (88 skips) on
the native Mac. Review: solo self-review of initialization order,
unavailable-scope refusal, unchanged fencing and absence of migrations.
