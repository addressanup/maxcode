# F5 per-user service contract and preflight

Tier 2, solo assurance, based on `052f3247338977de33de3ee58a2426c7e2ab7937`.
All six foundation criteria have current evidence. On 10 October 2026 the user
selected terminal/client closure while logged in as the first installed-service
scope. Full OS account logout survival is outside that scope.

## Scope and acceptance

Add a read-only `harness service preflight` command and the same report in
`doctor`. Observe the current user's native manager with one fixed, bounded
query. A successful query is manager reachability only: installation,
supervisor integration, logout survival and resource enforcement remain
unsupported. Preflight must not create/open state, reconcile tasks, acquire
runtime locks, start/stop jobs, install files or change host configuration.

The Mac candidate is a per-user launchd GUI-domain agent. The Linux candidate is
a systemd user service. Retain the existing diagnostic OS/CPU profiles; this
slice selects no release support range. Unknown platforms, root or mixed-UID
execution, missing executables/sockets, unsafe socket paths, command failures
and timeouts produce explicit observations without falling back to another
identity, manager domain or remote endpoint.

Test fixed commands, clean environments, bounded probes, failures, truthful
schema fields, and fresh/current/legacy/future state preservation. Run focused
checks and both platform suites, constrained installs, lint/types and the demo.
Do not turn a mocked Linux manager response into native lifecycle evidence.

## Service design

The selected lifetime preserves queued records, live owners and retained output
across client closure and dispatcher restart while the OS account remains
logged in. Logout, manager loss and host shutdown can interrupt work. On return,
reconcile ownership conservatively; do not automatically retry unknown effects
or free uncertain reservations. This scope does not promise uninterrupted
execution during host sleep, nor automatic task resume after reboot.

The dispatcher and each run supervisor need separate manager-owned jobs. Each
supervisor remains the foreground process of its job, holds its existing run
lease and retains actual process/PTY handles. Its job must not restart an
execution after owner loss. A manager label, unit name or recorded PID does not
replace the lease or prove scope termination. Registration/launch crash windows
need durable intent and reconciliation before integration can admit work.

| Option | Fit with the selected lifecycle |
|---|---|
| Install the existing dispatcher and retain detached children in its job | Insufficient: manager stop semantics can include the children. `setsid` does not create an independently managed run. |
| Disable manager cleanup to let children escape | Rejected as the design direction: escapes do not establish independent ownership, bounded cleanup or resource enforcement. |
| Separate dispatcher and per-run jobs under the user's manager | Recommended integration direction: independent lifecycle with native-manager ownership, subject to launch/crash and native-tool probes. |

Apple documents user agents as tied to login and requires managed processes not
to daemonize. Its archived guide is design context, not current-host lifecycle
qualification. [Apple launchd guide](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html).
The installed macOS 27.0.1 `launchctl(1)` manual distinguishes `gui/<uid>` from
`user/<uid>`: the latter can exist without a GUI login. The probe deliberately
queries the GUI domain and ignores its unstable human-readable output. The
local `launchd.plist(5)` manual describes process-group cleanup after job exit;
it does not promise arbitrary-descendant containment.

Systemd groups a service's processes in its own cgroup; separate services can
be registered programmatically. Controller delegation requires explicit
authority and actual controller availability. Independent jobs therefore do
not establish the existing CPU-time, resident-memory, storage or process-count
request semantics. [Systemd cgroup delegation](https://systemd.io/CGROUP_DELEGATION/).
The Linux integration must preserve per-run jobs across dispatcher stop without
dependencies that propagate that stop to them. It must not enable lingering or
change logout policy as an incidental setup action.

## Probe boundary and compatibility

Mac runs `/bin/launchctl print gui/<uid>`. Linux checks the conventional private
user-manager socket, then queries only the manager's Version property with
`/usr/bin/systemctl --user`. Neither probe reads job environments into memory or
returns command output. Standard streams are disconnected, the command deadline
is two seconds, and the child environment contains only fixed locale/path values
and, on Linux, the validated local runtime/socket addresses. Caller PATH,
provider credentials and remote bus addresses are not inherited.

Systemd v252's client connects directly through `XDG_RUNTIME_DIR/systemd/private`
and can otherwise fall back to the user bus. Preflight constrains both paths to
the same local private socket. [Systemd client connection source](https://github.com/systemd/systemd/blob/v252/src/shared/bus-util.c#L213).
Directory/socket checks are observations in the trusted diagnostic user profile,
not a new isolation boundary against that same user replacing paths.

The standalone command ignores `--state-dir` and returns exit 0 when its report
is produced, including an unavailable manager. `doctor` retains its existing
state-directory validation/creation behavior but opens no database for this
report. The new doctor field is optional in the v1 response schema; historical
responses remain valid. Older schemas cannot validate the new fields until
updated. Canonical/runtime formats remain 2/8 and admission stays unchanged.

Rollback removes the command/report, module and tests. There is no stored-state
migration or service registration to undo. Native installation and lifecycle
qualification, native resource enforcement, execution-identity isolation,
release platform/toolchain selection and F6 remain open.

## Verification and self-review

10 October 2026, against candidate `34c4bf93b35103bf107e349b62b0542294ecd1e8`.
All 70 tested source/test/schema/config files match its Git blobs. Both profiles
retain their existing diagnostic scope. The native Mac is macOS
27.0.1 build 26A434 / Darwin 27.0.0 arm64, CPython 3.11.15 and SQLite 3.53.1.
The Linux container uses the existing digest-pinned Debian Bookworm test base
on Linux 7.0.12-linuxkit aarch64, CPython 3.11.17, SQLite 3.40.1, UID 10001 and
`--init`; all state remains inside each test environment.

| Check | Result |
|---|---|
| Fourteen new preflight tests | Pass on Mac in 0.249 seconds and Linux in 0.307 seconds. |
| Thirteen existing mandatory-admission tests | Pass on Mac in 2.451 seconds and Linux in 2.655 seconds. |
| Full native Mac suite | 416 total: 372 pass and 44 Linux-only cases skip in 324.207 seconds. |
| Initial full Linux suite | 416 tests in 951.980 seconds; two failures and one error in three existing Linux scope methods. All 14 new tests pass. |
| Unchanged Linux recheck | All three affected methods pass in 2.248 seconds. |
| Final full Linux rerun | All 416 pass in 299.048 seconds on the same image, source and deadlines. |
| Constrained editable/wheel installation and dependency checks | Pass. |
| Ruff and mypy | Pass on both profiles; 26 source/demo modules. |
| Persistence demo | Pass on both profiles. |
| Compatibility | All 62 Python files parse as Python 3.9; packaged JSON Schemas validate. The 73 numbered requirements and 29 release-test rows are unchanged; the specification adds the user's service-scope contract. |
| Documentation | All 39 Markdown files and 385 local links/anchors, code fences and diff whitespace pass. |

The native Mac probe observes `service_manager_observed`. The actual Linux image
reports `service_manager_executable_unavailable`; systemctl is absent.
Successful Linux replies and error paths are
unit-tested with mocks, not presented as positive native-manager qualification.
No job was registered or installed, and no host/logout configuration changed.

All 70 source/test/schema/config files match the tested Linux image byte-for-byte;
all 29 installed package Python/schema files match its source. The image is
`maxcode-service-preflight-tests:local`, ID
`sha256:6128024ff694c62c448bd8e8e7388eabdfd3a643743de70fc1995d61ae22c26b`.
Only the CLI, its response schema, one new probe module and one new test module
change application/test behavior. Ownership/dispatch, state formats, resource
admission, dependency pins, the image definition and CI are unchanged.

Solo self-review covers fixed local commands, sanitized environments, socket
identity checks, bounded/discarded subprocess output, effect ordering, schema
compatibility, capability claims and rollback. The standalone command never
constructs Runtime or opens SQLite. Tests preserve exact file bytes and entries
with current, legacy-version and future-version headers (8, 6, 999), and with
invalid database/path contents. An early new test failed on an invalid fixture
interval and then a misread receipt shape; the test setup was corrected without
changing production assertions or existing tests. This is self-review, not an
independent audit. F5 native service integration and resource enforcement remain
unqualified, as do hosted CI, native Xcode and release support.

The initial Linux run reports a 60-second worker timeout in
`test_inventory_failure_uses_best_effort_cleanup_and_blocks_completion`, CLI
exit 10 rather than 3 in
`test_installed_cli_scope_contract_and_repeated_git_preparation`, and an unknown
rather than empty scope in `test_later_generation_is_reaped_with_one_drain_deadline`.
During the run, Docker's read-only `inspect` and `top` requests also time out;
one observation found the test log unchanged for 131.7 seconds. Docker later
responds without a restart. These observations do not establish the precise
cause of the test failures. The three methods pass together on an unchanged
recheck, followed by the successful full rerun. No existing assertion, deadline
or fixture was changed, and passing reruns do not establish timing reliability
under every load.
