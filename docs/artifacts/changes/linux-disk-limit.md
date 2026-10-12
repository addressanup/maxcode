# Linux disk limit

Adds `disk_bytes` enforcement on Linux for workless counter runs. A disk
request forces the command sandbox, and inside that sandbox the only writable
filesystem is a size-capped tmpfs bound at `/tmp`. Every allowed write —
scratch, caches, `TMPDIR`, outputs the fixture would emit — lands there, so
aggregate run-owned storage cannot exceed the cap. Host filesystems are
read-only or hidden, so there is no writable host path outside the cap.

## Mechanism

A payload cannot mount filesystems inside bubblewrap, so the capped mount is
made by a gate outside it:

1. `unshare --user --map-root-user --mount --propagation private` opens a
   private user and mount namespace. The gate is root there.
2. The gate mounts a tmpfs with `size=disk_bytes` over the run's private
   temporary directory.
3. Bubblewrap binds that directory at `/tmp` inside the sandbox, drops
   `CAP_SYS_ADMIN` from the payload and starts it with `/tmp` as its working
   directory and `TMPDIR`.

The cap is a kernel `size` option on the filesystem itself: the enforcement
does not live in maxcode, so it keeps holding if the supervisor or broker is
lost — the namespace and mount belong to the wrapped process tree, and every
descendant inherits them.

## Admission

- `disk_bytes` is enforced only on Linux, only for the counter fixture, and
  only for a run without a workspace request. `submit` refuses
  `disk_bytes` + `--repository` with `resource_limit_unavailable` before any
  transaction — workspace storage enforcement arrives with agent execution.
- A disk request implies `sandbox`, recorded on the snapshot like an explicit
  `--sandbox`, and joins the same idempotency fingerprint.
- `supported_controls()` reports `disk_bytes` supported only when a live probe
  proves the whole chain: the tools exist, the user namespace opens, the capped
  mount succeeds and a write past the cap fails. Refusal precedes state
  creation, exactly like the other controls.
- The broker refuses a disk-limited run whose snapshot lacks the sandbox flag
  with `disk_limit_unavailable` rather than launching unfenced. Both guard
  layers fail closed.

## Honest limits

- The bound is RAM-backed tmpfs, not host disk quota: the capped bytes are
  charged to memory, so large caps should pair `disk_bytes` with
  `memory_bytes`. For the diagnostic profile this is still the honest
  mechanism — it hard-bounds every filesystem write the run can make.
- There is no `disk_limit_exceeded` outcome. Writes past the cap fail with
  `ENOSPC` inside the sandbox, so a capped-out run surfaces as a fixture
  failure like any other sandboxed write denial.
- `CAP_SYS_ADMIN` is dropped from the payload, and in testing the tested
  mount-escape paths (remount `rw`, nested-namespace tmpfs) fail. A kernel
  that still lets the payload mount a fresh filesystem would let it exceed the
  cap only with RAM-backed tmpfs, which `memory_bytes` bounds; host filesystems
  stay read-only or hidden regardless.
- macOS reports `disk_platform_unsupported`; Seatbelt has no size bound. Any
  non-Linux host, any missing tool, or a kernel that blocks user namespaces
  keeps `disk_bytes` refused.

## Verification

- Unit tests cover the gate shape (unshare → mount → bwrap with
  `--cap-drop`/`--chdir`), probe failure modes, refusal for Seatbelt or a
  workspace-bearing policy, the submission-time sandbox implication and
  fingerprint, the workspace refusal before transactions, and the
  disk-without-sandbox launch refusal.
- On capable Linux hosts a real test runs `wrap` end to end: a write under
  the cap succeeds, over-cap writes fail, a descendant write fails, remount
  and nested-mount escapes fail and a host-path write is denied.
- Verified live on Ubuntu 24.04 in a privileged container: a disk-only run
  finished with the recorded sandbox; `disk_bytes` + `memory_bytes` ran with
  the sandbox inside the systemd scope; idempotency conflicted on a changed
  cap; workspace + disk refused.

Built on the 12 October 2026 sandbox wiring commit.
