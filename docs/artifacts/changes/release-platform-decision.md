# F5 release platforms, sandboxes and limit mechanisms

Tier 2, solo assurance, based on `7169e75af4f5c8cca1c14b7b83bf82f18249841c`.
On 11 October 2026 the user selected the first release's platform targets and
the mechanisms the remaining F5 builds will implement. The F5 backlog row
requires these choices before its affected builds. This is a decision record:
no code, format, schema, dependency, CLI or reported capability changes, and
every mechanism still needs native evidence before it is admitted. F5 remains
open.

## Decisions

| Area | Selection | Basis |
|---|---|---|
| macOS | macOS 26 and 27 on Apple silicon (arm64) | macOS 26 is the last release for any Intel Mac and macOS 27 requires Apple silicon; Apple removes most of Rosetta 2 in macOS 28. The diagnostic Mac runs macOS 27.0.1 on arm64. |
| Linux | Ubuntu 24.04 LTS and 26.04 LTS on x86_64 and arm64 | Standard support until June 2029 and May 2031. Other distributions can run maxcode without a support claim. |
| Service manager | Unchanged: the logged-in user's launchd GUI domain or systemd user manager, with the dispatcher and each run supervisor as separate manager jobs | [Per-user service contract](native-service-preflight.md). |
| Isolation | Same OS user, fenced by an OS sandbox: Seatbelt (`/usr/bin/sandbox-exec`) on macOS; bubblewrap with seccomp on Linux, falling back to Landlock where user namespaces are blocked | The approach Codex CLI and Claude Code use. It needs no administrator setup and keeps native Xcode on the host. |
| Identity | No separate OS account. The sandbox denies agent processes access to runtime state, approval records and credentials | Same-user separation depends on the sandbox, so where no sandbox is available, model-directed execution is unavailable. |
| Linux limits | Per-run transient systemd user units in cgroup v2: `MemoryMax=` for memory, `TasksMax=` for processes, and runtime accounting of the unit's CPU usage, terminating it when cumulative CPU time is exhausted. Disk stays unsupported. | The upstream user manager unit delegates the `pids`, `memory` and `cpu` controllers. |
| macOS limits | All four controls stay unsupported and are reported so; mandatory requests keep rejecting (U3) | No unprivileged whole-tree mechanism was found, and the [native probes](native-resource-probes.md) ruled out inherited POSIX limits. |

Sources: [Apple macOS 26 compatibility](https://support.apple.com/en-la/122867),
[Ars Technica on the end of Intel support](https://arstechnica.com/gadgets/2025/09/macos-26-tahoe-the-ars-technica-review/),
[Ubuntu releases](https://ubuntu.com/project/docs/release-team/list-of-releases/),
[systemd user manager unit](https://github.com/systemd/systemd/blob/main/units/user@.service.in),
[systemd resource control](https://freedesktop.org/software/systemd/man/latest/systemd.resource-control.html),
[Claude Code sandboxing](https://code.claude.com/docs/en/sandboxing),
[Codex Linux sandbox](https://github.com/openai/codex/blob/main/codex-rs/linux-sandbox/README.md)
and [Landlock](https://docs.kernel.org/6.13/userspace-api/landlock.html).

## Findings that shape the builds

- **Seatbelt is deprecated but working.** The macOS 27 manual marks
  `sandbox-exec` deprecated. On the diagnostic Mac a profile that denies writes
  under one directory blocked a write there. Apple could remove the tool, so
  the backend probes it at startup and fails closed.
- **Xcode under Seatbelt is unproven.** Build tools use system services the
  profile must allow. The native Xcode fixture (AT-13) must pass under the
  selected profile before macOS qualifies. Xcode 27.0 and Swift 6.4 are
  installed on the diagnostic Mac.
- **Ubuntu restricts user namespaces.** Ubuntu 24.04 limits unprivileged user
  namespaces through AppArmor, and its bubblewrap package ships no profile
  allowing them
  ([bug 2144531](https://bugs.launchpad.net/bugs/2144531)). The Linux package
  must install a narrow profile or use the Landlock fallback. Landlock has no
  mount or PID namespaces, so each mode reports its own effective boundary.
- **Landlock filters ports, not hosts.** Its network rules (ABI 4, Linux 6.7;
  Ubuntu 24.04 runs 6.8) cover TCP ports only. Allowing named hosts needs a
  local proxy, as Codex and Claude Code use; that design is later work.
- **cgroup limits differ from the request contract.** `TasksMax=` counts
  kernel tasks, including threads; memory can briefly exceed `MemoryMax=`
  before reclaim or termination; cumulative CPU time needs runtime accounting
  with a polling delay. The effective capability report must state these
  semantics, and admission must reject a request needing stricter ones.
- **Delegation can differ by machine.** Distributions or administrators can
  override the upstream delegation. Preflight must read the user manager's
  available controllers before reporting any Linux limit as supported.
- **Python needs a release decision.** Development uses CPython 3.11, which
  reaches end of life in October 2027. Distribution (D1) must ship or require
  a maintained CPython.

## Next F5 slices

1. Linux: launch each run supervisor as a transient user unit, with durable
   launch intent, reconciliation and the three limits. This needs a test
   environment with a systemd user manager; the current test image has none.
2. macOS: per-run launchd jobs with durable launch intent and reconciliation,
   building on the [launchd probes](native-launchd-probes.md).
3. Sandbox backends: a Seatbelt profile generator and a bubblewrap/Landlock
   runner that protect the state directory, deny network by default and pass
   the native Xcode fixture.
4. Installing and removing the dispatcher service on both platforms.

F6 then qualifies six profiles: macOS 26 and 27 on arm64, and Ubuntu 24.04 and
26.04 on x86_64 and arm64. macOS 26 needs a second machine or virtual machine.

## Scope, verification and rollback

Documentation only: the specification (revision 0.10), architecture, README,
F5/F6 backlog rows, orchestration plan and foundation status. Verification
covers local links/anchors, requirement and release-test counts and each cited
fact against its source. Review is self-review. Rollback reverts the document
edits; no data migration exists.

## Verification and self-review

Verified source candidate: `06d21d8d5ce0006db6b83729768c21485d4b6459`.

11 October 2026, documentation only. All 45 Markdown files and 446 local
links/anchors, code fences and diff whitespace pass. The 73 numbered
requirements and 29 release-test rows are unchanged. Each cited fact was read
from its linked source on this date. On the diagnostic Mac, `/usr/bin/sandbox-exec`
ran an allow-all profile, a deny-write profile blocked a write to its directory,
and the manual marks the tool deprecated. `xcodebuild -version` reports Xcode
27.0 (27A266a); `swift --version` reports Swift 6.4. These are observations,
not sandbox or Xcode qualification. No Python, schema, dependency or CI file
changed, so runtime suites were not rerun.

Solo self-review checked the user's four selections, every fact against its
source, that no text claims an implemented sandbox, limit or service, and
consistency across the specification, architecture, README, backlog,
orchestration plan and foundation status. This is self-review, not an
independent audit.
