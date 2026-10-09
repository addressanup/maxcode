# Linux descendant lease fencing

Tier 3, solo assurance. The six product-foundation steps remain complete at
`bad84cdafcb15328e7cde09b84709ef5dcc7c24e`. This continues F1 after the counter
and Git preparation brokers; it does not complete the Foundation delivery stage.

LinuxScope currently retains real pidfds but does not bind their use to the
supervisor's live run lease. Bind setup, command ancestry, adoption, inspection,
normal signalling, reaping and scope confirmation to the original run owner and
generation. Preserve bounded emergency teardown of actual owned descendants
while that same lease is still held. No saved PID can reconstruct authority.

Acceptance:

- Reject absent, foreign, expired, fork-inherited or closed leases before
  process-control effects. Do not refresh the claimed generation from storage.
- Bind every command's descendants to its admitted root resource; descriptors
  identify task/run/root/resource/generation and declare retained-by-owner
  continuity with no recovery after owner loss.
- Fence adoption, resource updates, empty-scope confirmation and unavailable
  setup records transactionally against the expected generation. A stale owner
  cannot publish completion or release capacity.
- Storage or recorded-owner failure permits only bounded teardown through the
  original lease and live kernel child/pidfd evidence. Lease loss prevents even
  emergency control. Failed records remain uncertain; no scope-empty assertion
  or automatic replay follows emergency cleanup.
- Exercise real Linux descendant trees, stale-generation races, owner/lease
  loss, persistence failures, cancellation and root-command ancestry. Run the
  complete Linux and native macOS suites plus install, lint, types and demo.

Risks: checking durable authority must not block emergency cleanup after storage
failure; rejecting lease loss must not fall back to PID signalling; child reap,
pidfd close and record failure must preserve uncertainty; sequential Git commands
must not inherit an earlier command's handles. Existing deadlines, adoption cap,
and kernel empty-scope proof remain in force. This is a trusted diagnostic API,
not isolation against arbitrary Python/SQLite access or an execution profile for
agents.

Compatibility/rollback: retain the CLI, JSON schemas, idempotency receipts and
diagnostic database format 5. Stop active supervisors before changing installed
code or reverting this code commit. No migration is required and rollback must
not release interrupted reservations. Review is solo self-review.

## Implemented boundary

`LinuxScope` retains the `ProcessOwner`'s original claim generation and run
lease. Setup rechecks ownership after probing Linux primitives. Each root
admission binds the scope to that command resource before launch; the next
command requires committed and kernel-confirmed emptiness. Descendant
descriptors expose stable task/run/root/resource identity and explicit
`retained_by_owner` / `not_recoverable` behavior without serializing a pidfd.

Normal discovery, adoption, inspection, signalling and reaping require the
matching live lease and current durable owner. Scope confirmation independently
rechecks kernel emptiness. Adoption, process updates, setup failure and empty
scope compare the original generation in the same transaction as their events.
Closing invalidates the scope and releases its handles; fork-inherited copies
cannot control descendants or restore the parent's subreaper configuration.

Emergency cleanup retains the existing bounded KILL-only behavior. The original
lease and command binding still authorize acquisition from this dedicated
worker's live, unreaped children and use of retained pidfds when storage or the
recorded owner fails. Every attempted durable write still checks the original
generation. An expired lease authorizes neither signals nor reaping, and no
emergency path confirms `empty`, releases uncertain capacity, or replays work.
Kernel-handle behavior uses the existing Python
[pidfd acquisition](https://docs.python.org/3/library/os.html#os.pidfd_open) and
[signalling](https://docs.python.org/3/library/signal.html#signal.pidfd_send_signal)
interfaces; no new Linux primitive or dependency was introduced.

This remains a trusted in-process API. Canonical operation/session linkage is
F2; PTYs and other future resource classes need their own contracts. Complete
F1 owner-loss/recovery qualification and the broader Foundation fault matrix
remain pending. Neither direct-child Mac evidence nor these diagnostic Linux
tests qualify general agent execution, native isolation or workspace deletion.

## Verification and self-review

9 October 2026, final runtime source:

| Check | Result |
|---|---|
| Constrained package install and `pip check` | Pass on macOS (editable install) and Linux (wheel in the pinned test image). |
| Ruff and mypy | Pass on both platforms; 17 source/demo modules checked. |
| Complete Linux suite | 211 tests passed, no skips, 82.841 seconds; UID 10001, Linux 7.0.12 linuxkit aarch64, Python 3.11.17, SQLite 3.40.1, Git 2.39.5. |
| Complete native macOS suite | 211 tests run: 181 passed, 30 Linux-only skips, 39.806 seconds; macOS 27.0.1 arm64, Python 3.11.15, SQLite 3.53.1, Git 2.54.0 (Apple Git-157). |
| New coverage | 15 portable lease/store authority tests and three Linux integration tests covering multiple fixture/Git and owner-loss variants. All pass on their supported platform. |
| Persistence demo | Pass on both platforms. |
| Local documentation links and diff whitespace | Pass. |

All 26 native workspace tests now pass. The host's earlier system-Git/Xcode
prerequisite no longer blocks them; this change did not alter machine-wide
licenses or developer settings. Passing Git tests does not qualify native Xcode
execution or a release platform. No hosted CI or independent review is claimed.

```sh
.venv/bin/python -m pip install -c constraints.txt -e '.[dev]'
.venv/bin/python -m pip check
.venv/bin/python -m ruff check src tests examples
.venv/bin/python -m mypy
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/python examples/session_store_demo.py
docker build -f Dockerfile.tests -t maxcode-descendant-broker-tests:local .
docker run --rm --init maxcode-descendant-broker-tests:local
```

Solo self-review checked original claim/lease lifetime, command ancestry,
generation comparisons at transaction boundaries, foreign/forked/closed handles,
reap/record failure ordering, emergency teardown under storage or owner failure,
uncertain capacity retention, Linux cancellation/deep descendant chains, native
Mac compatibility, unchanged CLI/schema/format, and rollback. Review reproduced
and repaired a generation change during the Linux primitive probe before setup.
The final complete suites passed after that repair. Remaining F1 qualification
is recorded in the backlog; this slice is ready for local review.
