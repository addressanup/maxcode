# Durable diagnostic terminal and bounded input

Tier 3, solo assurance, based on `b605f15cf1f0b61fec9ff41de191d4b8674f5ac6`.
All six foundation steps remain complete. This implements the next F3 slice under the
[native platform contract](pty-platform-contract.md): opt-in fixed PTY fixture,
supervisor-owned terminal, canonical checkpoints, explicit bounded user input
and typed output replay. General commands, interactive stdin forwarding, resize,
installed services and model execution remain later work.

Acceptance:

- New `terminal` fixture uses a fresh isolated helper with its own controlling
  terminal, 24x80 dimensions, noncanonical/no-echo input and explicit VINTR.
  Existing counter commands retain their behavior and original request digests.
- Runtime format 7 adds nullable terminal state without changing old events,
  receipts or checkpoints. A terminal has its own ID and a single admitted
  process resource in the existing run/session and owner generation. Checkpoints
  preserve terminal state and exact input provenance/bytes/outcomes.
- `input` is an explicit, finite JSON operation bound to expected run, terminal
  and owner generation. Only user-origin input is accepted. Each request is
  1–4096 bytes; a run accepts at most 64 requests/64 KiB total and at most
  16 pending requests/32 KiB pending bytes. Admission expires after five seconds.
  A committed dispatch intent precedes one nonblocking write. Written/partial,
  rejected and unknown outcomes are distinct; retries return the original
  receipt and never resend a dispatched prefix or unknown request.
- The supervisor drains bounded output with no client. `terminal_output` cursors
  include task and terminal identity and observed byte offsets. Retained prefix
  bytes and discarded ranges are explicit, including overflow after reconnect.
- Cancellation competes with input dispatch in the existing write transaction.
  Owner/lease/generation failures fence further I/O. Owner loss rejects queued
  input, marks dispatch uncertainty, preserves capacity and never reconstructs
  a master fd or process handle. EOF and root exit do not replace scope evidence.
- Real CLI reconnect/input/interrupt/cancel and queue restart tests preserve
  terminal ownership; targeted stale-owner, partial/backpressure, fault/crash,
  migration, historical projection and Linux scope tests pass. Both full native
  platform suites, constrained install, lint/types and demo pass.

Use private temporary state and fixed finite fixtures only. Database migration
is additive but older binaries reject format 7. Stop all service/supervisor
processes before installing changed code; rollback uses the matching old code
and a consistent pre-migration backup. Do not downgrade a live database or drop
terminal/input history. Runtime PTY support is limited to this trusted diagnostic
fixture; the remaining F3 qualification and full Foundation/release gates are
not inferred from a passing slice.

## Implementation

[TerminalBroker](../../../src/harness_runtime/terminal_broker.py) retains the
master, slave during launch, readiness pipe and original `Popen`. Every I/O path
checks the live run lease, its acquiring process, original owner generation and
terminal/resource identity. A fresh Python `-I` helper establishes the controlling
terminal and foreground group, then acknowledges readiness through the private
pipe. The shared process monitor retains the child before closing parent copies
of the slave/readiness writer. Failure after spawn crosses its existing emergency
cleanup path. The terminal is marked open only after the readiness commit.

[Terminal state](../../../src/harness_runtime/terminal_state.py) keeps admission,
input intent/result, EOF and final settlement in the existing transaction domain.
Each terminal event supplies its stable terminal/input IDs and uses the same
canonical checkpoint/blob/correspondence path as other task events. The
[projection](../../../src/harness_runtime/session_projection.py) checks terminal
resource binding, queue bounds, bytes, owner generation and outcome counts before
exposing historical evidence. Terminal metadata and input records are a separate
optional descriptor; the existing resource inventory continues to describe
processes. No fd, recovered authority or fabricated model epoch is serialized.

An acknowledged input is queued. A successful OS write does not prove child
consumption. Cancellation first rejects queued inputs; a committed dispatch may
perform its one write even if cancellation arrives afterward. A write interrupted
by owner loss or a failed result commit is unknown and cannot be retried. Known
partial results preserve their accepted count; EAGAIN rejects with zero bytes.
Request receipts stay immutable, including when later status has advanced.

Terminal output uses observed offsets and explicit half-open discarded ranges;
counter output retains its original retained-offset contract. The owner keeps
draining without a client. Linux PTY EIO is translated to EOF only in the terminal
reader. Mac EOF after session-leader exit remains an observation, never proof of
descendant completion. Linux scope draining still requires adoption, durable
resource exits and kernel-confirmed emptiness.

Runtime format 7 adds one nullable column. Existing counter rows, request digests,
receipts, events and canonical checkpoints remain unchanged; older snapshots that
predate optional session fields still validate under the current draft. Canonical database format 2 and
diagnostic checkpoint format 2 are unchanged. The unreleased CLI/projection v1
schemas expand together with their implementations. No dependency, package-build
configuration, CI policy, listener or service installation changed. Usage and
recovery details are in the [runtime contract](../../diagnostic-runtime.md#diagnostic-terminal-input).

## Verification

Implementation candidate: `698e341ff0a7f2b49fc18e8db6f6d8e16de4f4c5`.
The following foundation assessment changes only documentation.

Recorded 9 October 2026 using private temporary databases and finite trusted
fixtures. Native profile: macOS 27.0.1 (26A434), Darwin 27.0.0 arm64, Python
3.11.15, SQLite 3.53.1, Apple Git 2.54.0. Linux profile: the pinned
[test image](../../../Dockerfile.tests), Linux 7.0.12-linuxkit/aarch64, Debian
Bookworm, Python 3.11.17, SQLite 3.40.1, Git 2.39.5, UID 10001, container-local
state and `--init`. These are diagnostic profiles, not release support ranges.

| Check | Observed result |
|---|---|
| Constrained editable Mac install and fresh Linux wheel build | Passed; `pip check` passed on both. |
| Ruff and mypy | Passed on both; mypy checks 21 source modules. |
| Full native macOS suite | 308 total: 269 passed, 39 Linux-specific skips; 82.438 seconds. |
| Focused Linux terminal suite | All 28 passed; 15.326 seconds. |
| Full Linux suite | All 308 passed; 186.612 seconds. |
| Persistence demo | Passed on both, including verified retained artifact bytes. |
| Installed Mac CLI doctor | Schema-valid, runtime format 7; PTY, terminal fixture and bounded input available. |
| Tested-file comparison | All 55 source/test/schema/config files match the tested Linux image; JSON compared canonically after projection-schema whitespace cleanup. |
| Documentation and patch checks | Local Markdown links/anchors, code fences and `git diff --check` passed. |

Reproduce the full checks with the [standard harness commands](../../foundation/harness.md).
For focused Linux coverage after building this candidate:

```sh
docker build -f Dockerfile.tests -t maxcode-durable-pty-tests:local .
docker run --rm --init maxcode-durable-pty-tests:local python -m unittest discover -s tests -p test_terminals.py -q
docker run --rm --init maxcode-durable-pty-tests:local
```

The 28 new [terminal tests](../../../tests/test_terminals.py) cover:

- Real CLI detach/reconnect, binary input, overflow gaps, original receipts,
  successful quit, execution interrupt versus client SIGINT, queued cancellation,
  graceful/crashed dispatcher restart, stable owner identity and reserved capacity.
- Transactional stale-ID/generation rejection, malformed bytes, expiry, pending
  and lifetime request/byte limits, identical concurrent input and cancellation
  versus dispatch. Nine SQL failure targets preserve all table contents and
  checkpoint/receipt atomicity. Format-6 migration preserves counter history.
- Injected partial-write and EAGAIN results while the broker owns a real child,
  stale generation after intent, expired lease, failed result persistence, and
  child exit before readiness.
- Seventeen abrupt owner-death boundaries on both native profiles: before/after
  claim, process admission, readiness, input intent, OS write, input result, EOF
  and final run commit, plus death immediately after spawn. Eight additional
  Linux scope cases cover readiness, write, EOF and run completion; two more die
  before/after descendant adoption. A separate real detached PTY descendant is
  adopted and drained successfully. Every case checks full canonical history,
  receipts, identities, uncertainty and capacity without signaling saved PIDs.

A failure test caught a real startup race: a zero-exit helper could leave the
monitor during `select()` before the next readiness poll. The exit path now
requires a confirmed handshake; regression and both final full suites pass.
An earlier test-file edit temporarily misplaced methods and was repaired.
The first final Linux focused command used module import instead of discovery
and could not find the repository's test helper; the corrected discovery run
above passes. Neither failure was waived or treated as a passing result.

## Self-review and remaining boundary

Solo self-review covered spawn/ready ordering, cancellation/dispatch ordering,
live lease and generation fences, close/cleanup paths, uncertain writes, receipt
immutability, checkpoint/projection consistency, old counter compatibility and
cursor namespaces. The readiness race was repaired; no unresolved blocker for
this bounded fixture slice remains. No independent reviewer or hosted CI result
is claimed.

F3 remains in progress. Its next integration qualification should combine the
terminal lifecycle with concurrent repository-backed workspaces and mixed counter
queues, client acknowledgment loss, longer paginated replay and boundary failures
across both declared profiles. Runtime resize, interactive stdin forwarding,
general commands, credential/output protection and model-origin input are not
part of this slice. F4 cleanup, F5 installed services/resource enforcement and
F6's complete Foundation matrix keep their existing order and release gates.

The rollback boundary remains the stopped runtime plus matching pre-format-7
backup and code described above. Local branch commits are the integration
boundary; no remote push, PR, deployment, live-state migration or service
installation is part of this change.
