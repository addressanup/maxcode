# F5 sandbox backends

Tier 3, solo assurance, based on `a1af3ba4834d15850b0095e79ce1e5026416f8bf`.
On 11 October 2026 the user approved building the sandboxes selected in the
[platform decision](release-platform-decision.md): Seatbelt on macOS and
bubblewrap on Linux. This slice adds the policy, both backends, a runner that
wraps one command, `harness sandbox check` and a doctor report. No run or
agent tool uses the runner yet; that comes with model-directed execution.

## User decisions

The user chose these boundaries on 11 October 2026:

| Area | Rule |
|---|---|
| Reads | Everything except maxcode's state directory and configuration directory (which will hold its credentials) and common secret locations: `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.kube`, `~/.azure`, `~/.config/gcloud`, `~/.password-store`, `~/Library/Keychains`, and the files `~/.git-credentials`, `~/.netrc`, `~/.npmrc`, `~/.pypirc`, `~/.docker/config.json`, `~/.config/gh/hosts.yml`, `~/.codex/auth.json` and `~/.claude/.credentials.json`. Secrets kept elsewhere, such as a project's `.env` file, stay readable. |
| Writes | The workspace and a private per-run temporary folder, which `TMPDIR`, `XDG_CACHE_HOME` and `CLANG_MODULE_CACHE_PATH` point at. A `.git` entry inside a writable root stays read-only, so a command cannot redirect or hook the repository that maxcode later runs Git on outside the sandbox. |
| macOS extras | After testing showed Xcode and Swift cannot build otherwise, the user also allowed writes to the per-user temporary folder (`/private/var/folders/…/T`) and `~/Library/Caches/org.swift.swiftpm/manifests/ManifestLoading`. |
| Network | None. |

## What testing found

On the diagnostic Mac (macOS 27.0.1, Xcode 27.0):

- **The sandbox must deny by default.** A profile that allowed everything except
  file writes and network let a sandboxed command open apps through Launch
  Services and run AppleScript, which can drive other apps outside the
  sandbox. The profile therefore starts from `(deny default)`, as Codex's does,
  and allows only named operations and Apple services.
- **Xcode needs 15 Apple services.** With `(deny default)`, an `xcodebuild test`
  of a native task needs: Open Directory user lookup, notifications, logging
  (`logd`, `diagnosticd`), preferences (`cfprefsd`), the per-user directory
  helper, FSEvents, system configuration, `trustd`, CoreServices, the Launch
  Services *read-only* map (`lsd.mapdb`), power management (to hold off sleep
  while testing) and the test manager (`com.apple.testmanagerd.*`). The Launch
  Services service that opens apps stays denied.
- **Swift cannot nest sandboxes.** SwiftPM and Xcode sandbox package manifests
  themselves, and macOS refuses a sandbox inside another. Builds inside the
  sandbox must pass `swift … --disable-sandbox` or
  `xcodebuild -IDEPackageSupportDisableManifestSandbox=YES`, so maxcode's
  sandbox replaces the inner one. Private cache flags keep SwiftPM's shared
  caches out of the picture (`--manifest-cache local --cache-path …`; for
  Xcode, `-clonedSourcePackagesDirPath`, `-packageCachePath` and
  `-resultBundlePath`).
- **Rules must name resolved paths.** Seatbelt matches the real path, such as
  `/private/var/…`, not `/var/…`.
- **Leaks and escapes were blocked.** Under the final profile, a command could
  not read a planted secret in a temporary keychain that the same user reads
  outside the sandbox, could not open an app, could not register a launchd
  job, and could not resolve or reach a network host. AppleScript that drives
  other apps needs `appleevent-send`, which the profile never allows; it was
  not run live, to avoid privacy prompts.

On Linux (bubblewrap 0.9.0 on Docker's 7.0 kernel):

- In a privileged container, bubblewrap enforced every boundary above.
- In an ordinary Docker container, its default seccomp filter blocks the user
  namespace bubblewrap needs, so the sandbox is unavailable there. Real Ubuntu
  24.04 also blocks unprivileged user namespaces through AppArmor unless a
  profile allows bubblewrap; that profile belongs to packaging (D1), and a
  Landlock fallback remains later work.

## Design

**Policy.** One policy lists writable roots, read-only paths inside them,
hidden paths and whether network is allowed (never, in this slice). All paths
are resolved before use. Hidden paths that do not exist are skipped, because a
command cannot create them either.

**macOS.** `/usr/bin/sandbox-exec -p <profile> -- <command>`. The profile is
`(deny default)` with process execution and forking, signals and process
information for its own processes, `sysctl` reads, all file reads except the
hidden paths, writes to the writable roots, the per-user temporary folder, the
Swift diagnostics folder and the needed devices (`/dev/null`, `/dev/zero`,
`/dev/ptmx`, terminals, `/dev/fd`), read-only `.git` entries, pseudo-terminals,
POSIX semaphores and shared memory, preference reads, IOKit, and the 15 named
services.

**Linux.** `/usr/bin/bwrap` with a read-only view of `/`, fresh `/dev`,
`/proc` and `/tmp`, the writable roots bound read-write, `.git` entries bound
read-only, hidden directories covered by empty read-only tmpfs mounts and
hidden files by `/dev/null`, the user runtime directory (systemd and D-Bus
sockets) hidden, and new user, PID, IPC, UTS and network namespaces, in a new
session. Without the systemd and D-Bus sockets, a command cannot start a
service outside the sandbox.

**Availability.** Each backend runs a trivial sandboxed command once to prove
it works. A missing tool or failed probe makes the sandbox unavailable with a
reason code; nothing falls back to running unsandboxed.

**Check.** `harness sandbox check` builds a policy over temporary folders,
runs fixed probes inside the sandbox and reports each boundary: workspace and
temporary writes succeed; writes elsewhere, `.git` rewrites, hidden reads,
state reads and network connections fail; a child process inherits the
limits. It exits 0 when every boundary holds, 8 when no sandbox is available
and 1 when a boundary fails.

## Acceptance

- On macOS and on Linux with bubblewrap, every boundary in the check holds.
- On macOS, `swift test` and `xcodebuild test` of native tasks pass inside the
  sandbox (AT-13's build/check fixture), with the flags above.
- Where no sandbox works, the runner refuses and doctor and the check say why.

## Run wiring (added after this brief)

`run --sandbox` now persists `{"required": true, "backend": ...}` on the task
(runtime format 11) and joins the idempotency fingerprint. The dedicated
supervisor wraps the fixture command at the process boundary: Seatbelt on
macOS, bubblewrap on Linux, inside the `systemd-run` scope when limits also
apply. A run without a workspace executes from a private per-run folder; the
state directory, configuration and credential paths stay hidden. A wrapping
failure stops the run with `sandbox_unavailable` and nothing launches
unfenced. The terminal fixture keeps its PTY.

## Compatibility, risks and rollback

The persisted field moves diagnostic runtime format to 11; format-10 code
cannot open an upgraded state directory, so it cannot run a sandboxed task
without the fence. Doctor gains an optional `sandbox` object; the
`security_isolation` capability stays false until model-directed execution
runs inside the sandbox by default.

Risks: `sandbox-exec` is deprecated and could be removed; the backend probes
it every time. The allowed Apple services and the shared temporary folder are
broader than the workspace; the services were chosen by testing two task
types, so other tools can need more. The secret list is a minimum. Linux
evidence comes from privileged containers, not Ubuntu hosts with AppArmor.
AppleScript driving other apps was reasoned about but not run live, to avoid
privacy prompts.

Rollback removes the module, command and doctor field.

## Verification and self-review

| Check | Result |
|---|---|
| Static | Ruff and mypy (37 source/demo modules) pass. All 93 Python files parse as Python 3.9. |
| Unit | 10 new tests cover the policy, profile and argument generation, capability probing and the CLI paths. |
| `sandbox check` on this Mac | All 11 boundary probes hold: workspace/private-temp writes allowed, writes elsewhere and `.git` rewrites, state/secret reads, network and child escapes denied. |
| `sandbox check` on Linux | The same 11 probes hold in a privileged Ubuntu container; the Debian container reports `user_namespaces_unavailable` and exits 8. |
| Escape tests (opt-in) | On this Mac a sandboxed command cannot open an app, register a launchd job or read a planted keychain secret. In the Ubuntu container it cannot reach the systemd user manager. |
| Xcode under Seatbelt (opt-in) | One SwiftPM and one `xcodebuild` task each grade inside the sandbox: the reference fix passes and the broken version fails. About 43 seconds. |
| Full suites | macOS: 603 tests, 84 expected skips, 519 pass (497.563 s). Debian image: 603 tests, 560 pass, 43 skips (250.864 s). Ubuntu 24.04 and 26.04 systemd images: 90 tests each, all pass. |
| Packaging | The wheel contains `sandbox.py`; it installs and imports on the Mac's CPython 3.9.6. |
| Image match | Every file copied into the test images matches this commit. |
| Documentation | All 54 Markdown files, 517 local links/anchors, code fences and diff whitespace pass; the numbered requirements and 29 release-test rows are unchanged. |

Self-review: no test starts a sandboxed run through the broker, because no
model-directed command path exists yet; the runner is exercised through
`sandbox check` and the graded tasks. The shared temporary-folder allowance
is user-approved but broad: a later slice could give each run a private
`TemporaryDirectory.*` rule if tools prove predictable. `systemd-run --wait`
against the user manager needs the session bus, not the private socket; the
container's manager can also take seconds to accept connections after the
socket file exists, which the escape test retries around.
