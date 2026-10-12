# Development harness

The implementation is a Python package under `src/`: `harness_state` owns
canonical snapshot/blob persistence; `harness_runtime` owns diagnostic CLI,
queue, supervision, process tracking and Git workspaces. Each package includes
its JSON Schema. `tests/` uses unittest with real temporary databases/processes;
`examples/` contains a deterministic persistence demo; `schemas/examples/`
contains canonical fixtures; `evals/macos-native/` holds the
[native Mac evaluation tasks](../../evals/macos-native/README.md). Product
contracts and handoffs live in `docs/`.

Run the same commands as [CI](../../.github/workflows/tests.yml):

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -c constraints.txt -e '.[dev]'
.venv/bin/python -m pip check
.venv/bin/python -m ruff check src tests examples
.venv/bin/python -m mypy
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python examples/session_store_demo.py
```

Ruff enables import, syntax and Pyflakes correctness checks (`E4`, `E9`, `F`).
Mypy checks all source modules and the demo, including unannotated function
bodies. It targets Python 3.9 syntax/types and Linux stdlib declarations because
`linux_scope.py` deliberately uses Linux-only primitives behind capability
checks. It is incremental checking, not strict typing or proof that all dynamic
records have static types. Tests verify behavior on each actual OS.

The [pinned Linux image](../../Dockerfile.tests) installs the same constrained
package/dev tools, runs lint/types/tests/demo as UID 10001, and stores databases
inside the container. Reproduce from the repository root:

```sh
docker build -f Dockerfile.tests -t maxcode-foundation-tests:local .
docker run --rm --init maxcode-foundation-tests:local
```

The default suite checks the evaluation tasks' structure on both platforms.
Grading every task with Swift and Xcode is a native Mac opt-in:

```sh
MAXCODE_MAC_EVAL_ORACLE=1 .venv/bin/python -m unittest discover -s tests -p test_eval_tasks.py -v
```

Linux systemd tests run in a privileged container whose first process is
systemd, on Ubuntu 24.04 by default; the Dockerfile names the Ubuntu 26.04 base
to pass as `BASE`. Do not `docker exec` into the container while it boots: that
process lands in the container's root control group and stops systemd from
enabling the memory, CPU and process controllers. Wait for the
`maxcode-user-manager-ready` process in `docker top` instead. Opting in with
`MAXCODE_SYSTEMD_UNITS=1` also runs the native limit tests, which fail rather
than skip when the controllers are missing.

```sh
docker build -f Dockerfile.systemd-tests -t maxcode-systemd-tests:local .
docker run -d --rm --name maxcode-systemd-tests --privileged --cgroupns=private \
  --tmpfs /run --tmpfs /run/lock maxcode-systemd-tests:local
until docker top maxcode-systemd-tests | grep -q maxcode-user-manager-ready; do sleep 0.5; done
docker exec -u maxcode -w /work/tests -e MAXCODE_SYSTEMD_UNITS=1 maxcode-systemd-tests \
  /opt/maxcode/bin/python -m unittest -v test_systemd_units test_systemd_platform \
  test_linux_limits test_cpu_watch test_linux_limits_platform test_service_install_platform
docker stop maxcode-systemd-tests
```

The native launchd job tests register real jobs in the current user's
`gui/<uid>` domain and remove them afterwards. Because launchd jobs cannot read
this checkout on the Desktop, they copy the runtime and its dependencies to a
temporary directory first. The installed-agent test writes its plist to a
temporary directory too, never to `~/Library/LaunchAgents`:

```sh
MAXCODE_LAUNCHD_JOBS=1 .venv/bin/python -m unittest discover -s tests -p 'test_launchd_jobs_platform.py' -v
```

`sandbox check` probes the command sandbox on every run and uses only
temporary folders. On macOS, two opt-in groups exercise it further:
`MAXCODE_SANDBOX_ESCAPES=1` checks that a sandboxed command cannot open apps,
register a launchd job or read a planted keychain secret, and
`MAXCODE_SANDBOX_XCODE=1` grades one Swift and one Xcode task inside the
sandbox (about 45 seconds). On Linux, `MAXCODE_SYSTEMD_UNITS=1` in the
systemd container also checks that a sandboxed command cannot reach the user
manager.

```sh
MAXCODE_SANDBOX_ESCAPES=1 MAXCODE_SANDBOX_XCODE=1 \
  .venv/bin/python -m unittest -v tests.test_sandbox_platform
```

CI installs a wheel on Linux and macOS with Python 3.11 and runs the checks plus
demo. Actions and the Linux base image are pinned by commit/digest. Moving
hosted runners are development coverage, not pinned release OS/CPU profiles.
Hosted CI evidence requires publication and an actual run; neither has occurred.

## Configuration and logging

The CLI reads `XDG_STATE_HOME` when choosing the default state directory, with
`~/.local/state/maxcode` as the fallback; `--state-dir` overrides it. The reviewed
[environment example](../../.env.example) contains no secrets and is not loaded
automatically. Diagnostic children receive the runtime's fixed minimal
environment, not provider credentials from the caller. Tests use private
temporary directories; do not run verification against live task databases.

Logging currently means durable typed task-control events, bounded fixture output
and structured CLI result/error JSON, documented in the
[runtime replay contract](../diagnostic-runtime.md#persistence-and-replay).
`attach`/`status` expose those records and explicit reason codes. The detached
supervisor's stdout/stderr are discarded; an unexpected failure is reconciled
conservatively, not diagnosed with a retained traceback. Redaction, telemetry,
general agent-output logs and complete release observability are future work.
That limitation is acceptable only for the current fixed diagnostic profile.

## Verification at this assessment

9 October 2026: package install, `pip check`, Ruff, mypy (16 source files) and
persistence demo pass on macOS 27.0.1 arm64, Python 3.11.15, SQLite 3.53.1.
The full native suite ran 161 tests: 110 passed, 27 Linux-only cases skipped,
and 24 workspace cases failed because sanitized system `/usr/bin/git` exits 69
at the host's unaccepted Xcode license. Direct Command Line Tools Git 2.54.0
works for repository inspection, but the runtime intentionally uses system Git
under its own clean environment; changing the outer shell PATH cannot repair
that prerequisite. No license agreement or machine-wide developer setting was
changed. Re-run native workspace checks after the owner resolves that setup.

The complete constrained install, dependency check, Ruff, mypy, all 161 tests
(80.673 seconds, no skips) and persistence demo pass in the pinned Linux test
image on Linux 7.0.12 linuxkit aarch64, Python 3.11.17, SQLite 3.40.1. This supplies
passing harness evidence. It does not repair the native Mac Git prerequisite,
prove hosted CI, or qualify a release platform. The final source diff received
solo self-review; static-check repairs add type information and spell out
existing nullability guards without changing the runtime contract. Any later
runtime change must repeat relevant checks against its own final source.

The subsequent [fixed-counter broker verification](../artifacts/changes/fixed-counter-broker.md#verification-and-self-review)
reassesses the harness against that runtime change: 175 Linux tests pass, 124
native Mac tests pass with 27 Linux-only skips, and all 17 source/demo modules
pass mypy. The same 24 native Git cases remain blocked by host setup.

The subsequent [Git preparation broker verification](../artifacts/changes/workspace-git-broker.md#verification-and-self-review)
reassesses the harness again: the constrained Linux wheel install, dependency
check, Ruff, mypy, all 193 tests and demo pass. Native Mac coverage passes 140
tests with 27 Linux-only skips; 26 workspace cases (the earlier 24 plus two new
generation-race tests) are excluded because system Git remains blocked by the
Xcode license. All 17 source/demo modules pass mypy. No native workspace,
hosted CI or release qualification is inferred from the Linux result.

The subsequent [Linux descendant lease-fencing verification](../artifacts/changes/descendant-lease-fencing.md#verification-and-self-review)
reassesses the final harness: constrained installs, dependency checks, Ruff,
mypy (17 modules) and the demo pass on both platforms. All 211 Linux tests pass
in 82.841 seconds. The complete native Mac suite runs all 211 tests: 181 pass and
30 Linux-only cases skip in 39.806 seconds. System Git now reports 2.54.0 (Apple
Git-157), and all 26 native workspace tests pass; the earlier host prerequisite
no longer blocks this suite. No license or developer setting was changed by
this work. Native Xcode execution, hosted CI and release profiles remain separate
qualification obligations.

The subsequent [fork ownership repair](../artifacts/changes/fork-lock-ownership.md#verification-and-self-review)
reassesses the current harness: constrained installs, dependency checks, Ruff,
mypy (17 modules) and the demo pass on both platforms. All 215 Linux tests pass
in 83.912 seconds. The full native macOS suite runs 215 tests: 185 pass and 30
Linux-only cases skip in 36.018 seconds. Four new test methods cover ten real
fork/release/crash variants. This supplies local diagnostic ownership evidence;
complete F1 recovery, native Xcode, hosted CI and release qualification remain
separate work.

The subsequent [supervisor interruption repair](../artifacts/changes/supervisor-interruption-fencing.md#verification-and-self-review)
reassesses the current harness: constrained installs, dependency checks, Ruff,
mypy (17 modules) and the demo pass on both platforms. All 222 Linux tests pass
in 86.814 seconds. The complete native macOS suite runs 222 tests: 192 pass and
30 Linux-only cases skip in 35.698 seconds. Seven new test methods exercise
stale supervisor failure paths, matching-owner reporting, transactional races
and rollback, invalid generations, terminal records and failed error reporting.
Existing real Linux descendant tests now inspect state before reconciliation.
This remains local diagnostic evidence; full F1 recovery, native Xcode, hosted
CI and release qualification remain separate work.

The subsequent [owner-loss qualification](../artifacts/changes/owner-loss-qualification.md#verification-and-self-review)
closes F1 for the declared diagnostic resources. The complete suite runs 226
tests: all pass on Linux in 103.587 seconds; 194 pass and 32 Linux-only tests skip
on native macOS in 42.744 seconds. The new matrix covers 34 native direct-child
crash cases and 72 Linux cases, with four real descendant-adoption crash
variants. Final workspace-preservation assertions passed a focused rerun on
both platforms after the full suites. Package/dependency checks, Ruff, mypy
(17 source/demo modules) and the demo pass. Runtime source is unchanged.
F2 is next; the complete Foundation, native Xcode, hosted CI and release profiles
remain separate obligations.

The subsequent [diagnostic session checkpoint slice](../artifacts/changes/diagnostic-session-checkpoints.md#verification)
starts F2. On 9 October 2026 the final full suite passes all 240 Linux tests in
112.603 seconds; native macOS passes 208 with 32 Linux-only skips in 48.081 seconds.
The final Linux focused integration/deep-chain run passes 15 tests in 13.703
seconds. Constrained editable/wheel installs, dependency checks, Ruff, mypy
(17 source/demo modules), demo and local document links pass. The brief records
two earlier Linux deep-chain deadline misses, their isolated rerun, removal of
redundant blob verification, and final complete reruns with unchanged cleanup
deadlines. These results preserve the diagnostic boundary; they do not qualify
arbitrary execution, native Xcode or a release platform. F2's operation/resource
projection and legacy binding remain next.

The subsequent [diagnostic operation/resource projection](../artifacts/changes/diagnostic-resource-projection.md#verification)
continues F2 without changing stored formats or execution paths. On 9 October
2026 the final native suite passes 219 tests with 32 Linux-only skips (251 total,
53.755 seconds); the final Linux suite passes all 251 tests in 122.314 seconds.
Constrained editable/wheel installations, dependency checks, Ruff, mypy
(18 source/demo modules), persistence demo and local documentation checks pass.
The brief records an initial Linux workspace CLI wait timeout, its isolated
0.857-second pass and the unchanged successful full rerun; no deadline or test
obligation was relaxed. Historical projections now participate in the existing
root/adoption crash matrix. Legacy binding and remaining F2 integration
qualification are next; native Xcode, hosted CI and release profiles remain
separate obligations.

The subsequent [explicit legacy-session binding](../artifacts/changes/legacy-session-binding.md#verification)
continues F2 while retaining database formats 2/6. The full native suite passes
231 tests with 32 Linux-only skips (263 total, 73.015 seconds); all 263 Linux tests
pass in 140.294 seconds. Constrained editable/wheel installs, dependency checks,
Ruff, mypy (18 modules) and the persistence demo pass. Tests cover explicit
baseline history, all legacy runtime formats, concurrent binding/import/control
requests, SQL faults, eleven binding process-crash boundaries and a live counter
binding without owner transfer. A native compatibility probe confirms prior
format-2/6 stores can read and advance the new baseline. Remaining F2 integration
qualification, native Xcode, hosted CI and release profiles remain separate.

The subsequent [diagnostic session integration qualification](../artifacts/changes/session-integration-qualification.md#verification)
closes F2 for the single-run diagnostic scope. The full native suite passes
236 tests with 35 Linux-only skips (271 total, 69.908 seconds); all 271 Linux
tests pass in 154.431 seconds. The expanded crash matrix covers 68 native
direct-child cases and 144 root cases on Linux, plus eight actual Linux
descendant-adoption crash variants. CLI reconnect/truncation/replay and mixed
new/legacy queue service shutdown/crash/restart preserve exact canonical links.
Constrained packages, dependency checks, Ruff, mypy (18 modules), demo and local
documentation checks pass. Runtime code and database formats are unchanged.
F3 begins with its scheduled PTY/service decision; model execution, native Xcode,
hosted CI, complete Foundation and release profiles remain separate obligations.

The subsequent [F3 PTY platform contract and native probes](../artifacts/changes/pty-platform-contract.md#verification)
establish the diagnostic launch mechanism while retaining foreground dispatch.
The full native suite passes 245 tests with 35 Linux-only skips (280 total,
71.519 seconds); all 280 Linux tests pass in 156.742 seconds. All nine new native
probes pass on each profile, covering controlling/foreground terminal identity,
binary input, interrupts, resize, backpressure, descriptor isolation, EOF and
hangup. The real descendant probe establishes different Mac/Linux terminal
behavior after session-leader exit and preserves the need for independent
scope-completion evidence. Dependency checks, Ruff, mypy (18 modules), demo,
CLI capability and local documentation checks pass. Runtime source, schemas,
dependencies and installed capabilities are unchanged; the Linux image reuses
the previously verified constrained wheel. F3's platform decision is complete,
but durable terminal/input/replay and actual runtime/client integration remain
next. Installed services, release profiles and the complete Foundation gate
remain separate work.

The subsequent [durable diagnostic PTY/input slice](../artifacts/changes/durable-pty.md#verification)
passes all 308 Linux tests in 186.612 seconds. The full native macOS suite passes
269 with 39 Linux-specific skips (308 total) in 82.438 seconds. All 28 new terminal
tests pass on Linux; Mac runs the 24 applicable cases. The tests include real
client/dispatcher reconnect, binary input, gaps, cancellation and interrupt,
partial/backpressure writes, stale ownership, failed commits, additive format-7
migration and historical projection validation. Seventeen native crash boundaries,
eight additional Linux scope cases and two descendant-adoption crash cases retain
unknown outcomes without replay. A real Linux PTY descendant is adopted and drained.
Constrained installs, dependency checks, Ruff, mypy (21 modules), demo, installed
Mac capability checks and documentation checks pass. Canonical comparison confirms
the tested Linux image matches all 55 current source/test/schema/config files.
Solo self-review repaired the helper-exit/readiness race before the final suites.
Runtime format 7 adds optional terminal/input state; canonical database format 2
and old counter history remain unchanged. Broader F3 integration qualification is
next; installed services, native Xcode, hosted CI and the complete Foundation gate
remain separate work.

The subsequent [PTY integration qualification](../artifacts/changes/pty-integration-qualification.md#verification)
closes F3 for the fixed diagnostic fixture. Thirteen new tests join concurrent
repository terminals, mixed queues, dispatcher loss, separate workspace edits,
input acknowledgment loss, real syscall counts, multi-page replay and preparation/
dispatch/storage failures. The final Mac suite passes 281 tests with 40 Linux-only
skips (321 total, 112.998 seconds); Linux passes all 321 in 193.606 seconds. Focused
integration checks pass 12 plus one skip on Mac and all 13 on Linux. Install and
dependency checks, Ruff, mypy (21 modules), demo and documentation checks pass.
All 57 source/test/schema/config files match the tested Linux image byte-for-byte.
The existing 30-generation cleanup stress test failed once in the first Linux
full run, then passed unchanged in isolation and in the full rerun; its bounded
emergency-cleanup limitation is retained in the handoff. No runtime, schema,
dependency, deadline or capability change was needed. F4's read-only workspace
cleanup preview is next; the complete Foundation and release gates remain open.

The subsequent [read-only cleanup preview](../artifacts/changes/workspace-cleanup-preview.md#verification)
starts F4. All 345 Linux tests pass in 204.721 seconds; native macOS passes 304
with 41 Linux-only skips (345 total, 161.748 seconds). The 24 new preview tests
also pass as a focused Linux run in 13.765 seconds. Constrained editable/wheel
installs, dependency checks, Ruff, mypy (22 modules), persistence demo and local
documentation checks pass. All 59 source/test/schema/config files match the tested
Linux image byte-for-byte, and the installed package matches its image source.
The existing workspace CLI test was updated from expecting an unknown command
to checking a blocked preview and preserved edit. No product timeout or data
preservation assertion was relaxed. Preview uses existing state through read-only
connections, preserves worktrees/references/history, and reports uncertainty;
formats stay canonical 2 / runtime 7. Guarded apply is next. The full Foundation,
native Xcode, hosted CI and release gates remain separate work.

The subsequent [guarded cleanup apply](../artifacts/changes/workspace-cleanup-apply.md#verification)
continues F4. On 10 October 2026, all 372 Linux tests pass in 253.750 seconds;
native macOS passes 330 with 42 Linux-only skips (372 total, 294.013 seconds).
The 27 new apply tests also pass as a focused Linux run in 41.155 seconds. They
cover clean deletion and source/history preservation, stale plans, ownership,
retained references, physical content, concurrent requests, durable reservations,
commit failures and interrupted effects without replay. Constrained installs,
dependency checks, Ruff, mypy (24 modules), persistence demo, schema definitions
and local documentation checks pass. All 62 source/test/schema/config files match
the tested Linux image, including all 27 installed package Python/schema files.
The brief records an existing cancellation test's first-output race and its
readiness repair; product deadlines and shutdown assertions remain unchanged.
The final case-alias regression covers native Mac path aliases and conservative
retention on case-sensitive filesystems. Runtime format 8 fences cleanup records;
canonical format 2 and old snapshots/receipts remain unchanged. Unknown effects
require inspection and cannot be retried automatically. F4 integration
qualification is next; external writer isolation, unknown-effect recovery,
native Xcode, hosted CI and the complete Foundation/release gates remain open.

The subsequent [cleanup integration qualification](../artifacts/changes/cleanup-integration-qualification.md#verification)
tests F4 across real CLI reconnects, terminal replay, foreground-service restart,
retained dependencies, client/owner death, legacy binding and concurrent cleanup.
Eleven new cases pass on Linux in 31.911 seconds; native Mac passes nine with two
Linux-only skips in 56.326 seconds. The full native suite passes 339 tests with
44 Linux-only skips (383 total, 474.448 seconds), and its persistence demo passes.
All 383 Linux tests pass in 366.730 seconds, and its persistence demo passes.
Constrained installation/dependency checks, Ruff, mypy (24 modules), schema and
documentation checks pass. All 64
source/test/schema/config files match the tested Linux image, and all 27 installed
package Python/schema files match its source. The brief records the first native
test's corrected expectation for a live-lock conflict and the finite forwarding
child used to prove that an admitted removal can finish after client death.
Runtime code, schemas, formats 2/8, dependencies and existing tests are unchanged.
The first Linux full run had four failures and two errors in existing scope and
owner-loss cases; the five affected methods and the full suite subsequently pass
unchanged. The brief retains that timing limitation and the measured runs.
F4 is complete for the diagnostic preview/apply contract. F5's platform,
installed-service and resource-admission decisions are next; general output
retention, native Xcode, hosted CI and full Foundation/release qualification
remain separate work.

The subsequent [mandatory resource-admission contract](../artifacts/changes/resource-admission-contract.md#verification-and-self-review)
starts F5. On 10 October 2026, all 13 new tests pass on both diagnostic profiles.
The full native Mac suite passes 352 tests with 44 Linux-only skips (396 total,
324.339 seconds). The final Linux rerun passes all 396 in 276.720 seconds.
Constrained editable/wheel installation, dependency checks, Ruff, mypy
(25 source/demo modules) and the persistence demo pass on both platforms.
All 66 source/test/schema/config files match the Linux image, and all 28 installed
package Python/schema files match its source. Python 3.9 syntax, JSON Schemas
and documentation checks pass; numbered requirements and release tests are
unchanged. Formats remain canonical 2 / runtime 8.

The first Linux full run had four failures and one teardown error across three
existing scope methods. The same three methods pass unchanged in 14.902 seconds;
the final full suite also passes unchanged. The brief preserves the initial
assertions and timing limitation without claiming a root cause. The new tests
pass in both full runs. CPU, memory, disk and process controls remain unsupported:
requests requiring them are rejected before submission effects. Native enforcing
backends, installed-service/session behavior and release platform choices remain
F5 work; the complete Foundation and release gates remain open.

The subsequent [native resource-limit probes](../artifacts/changes/native-resource-probes.md#verification-and-self-review)
continue F5 feasibility without changing runtime behavior. Six new probes expose
CPU, resident-memory, file-size and user-process scope differences on the existing
native profiles. Together with the 13 admission tests they pass on both targets.
The full native Mac suite passes 358 with 44 Linux-only skips (402 total,
318.258 seconds); the final Linux rerun passes all 402 in 293.139 seconds.
Dependency checks, Ruff, mypy (25 source/demo modules), the demo, Python 3.9
syntax and schema/documentation checks pass. All 68 source/test/schema/config
files match the tested image; all 28 installed package files match its source.

The first full Linux run had two failures in subcases of one existing Git
scope-cleanup test, which expects its two-second descendant fixture to remain
live or unknown at observation. All three subcases pass on unchanged isolated
recheck, and the full rerun passes unchanged. The brief preserves the observations
without claiming their exact cause or universal timing reliability. All 19
resource tests pass in both full runs. Current runtime code, formats 2/8, schemas,
dependency pins, CI and existing tests remain unchanged. These probes qualify
mechanism observations, not a positive enforcement backend or installed service;
F5 and full Foundation/release qualification remain open.

The subsequent [native service preflight](../artifacts/changes/native-service-preflight.md#verification-and-self-review)
records the user's logged-in service scope and adds read-only native manager
observations. On 10 October 2026, all 14 new tests and 13 resource-admission tests
pass on both diagnostic profiles. The native full suite passes 372 with 44
Linux-only skips (416 total, 324.207 seconds); the final Linux rerun passes all
416 in 299.048 seconds. Constrained installs, dependency checks, Ruff, mypy
(26 modules), the demo, Python 3.9 syntax and JSON Schema checks pass. All 70
source/test/schema/config files match the image; all 29 installed package files
match its source. Formats remain 2/8.

The initial Linux run records two failures and one timeout error in three
existing scope methods while Docker control queries also stall. An unchanged
three-method recheck and full rerun pass; the brief retains those observations
without attributing a precise cause. Mac manager reachability is observed;
the Linux image reports missing systemctl. Neither report establishes service
installation, native lifecycle qualification or resource enforcement. Those
F5 boundaries and the full Foundation/release gates remain open.

The subsequent [native launchd probes](../artifacts/changes/native-launchd-probes.md#verification-and-self-review)
pass all three native cases and fourteen local helper cases on the recorded Mac
profile. The final Mac suite passes 386 tests with 47 expected skips (433 total);
the three native opt-in cases also pass separately. All fourteen helper tests,
dependency checks, Ruff, mypy and the demo pass in the Linux image. All 74
source/test/schema/config files match that image, with production files and
formats 2/8 unchanged. The initial Linux full run fails in existing scope cases;
a later full attempt repeats scope failures and is stopped after an owner-loss
test stalls. Isolated passes do not resolve those failures. The brief retains
the observations; full Linux regression qualification needs a controlled runner
and investigation. This does not qualify installed runtime services or complete F5.

The subsequent [agent policy primitives](../artifacts/changes/agent-policy-primitives.md#verification-and-self-review)
add the model-free `harness_agent` package by user decision before F6. Its 31
tests pass on CPython 3.11 and the Mac's CPython 3.9, and each of 18 injected
single-rule faults fails at least one of them. On 11 October 2026 the final
native suite passes 417 tests with 47 expected skips (464 total, 290.100
seconds); the Linux image passes 461 tests with 3 opt-in skips in 249.333
seconds. Ruff, mypy (31 modules), the demo, dependency checks, Python 3.9 syntax
and a clean wheel install pass. All 82 source/test/schema/config files match the
image, and all 34 installed package files match its source. Both suites also
passed on an earlier candidate before a behavior-neutral rename. Two passing
Linux runs do not establish timing reliability for the existing scope cases.
No runtime path calls the package; formats 2/8, schemas and dependencies are
unchanged.

The subsequent [native Mac evaluation tasks](../artifacts/changes/macos-native-eval-tasks.md#verification-and-self-review)
add 20 Swift/Xcode tasks, a grader and nine tests, and copy `evals/` into the
Linux image. On 11 October 2026 the final native suite passes 425 tests with 48
expected skips (473 total, 277.671 seconds), and the Linux image passes 469
with 4 skips in 258.215 seconds. The opt-in native grading passes all 60 runs
in 127.947 seconds. Ruff, mypy, the demo and Python 3.9 syntax pass. All 208
source, test, schema, configuration and task files match the image, and all 34
installed package files match source.

The subsequent [Linux supervisor units](../artifacts/changes/systemd-supervisor-units.md#verification-and-self-review)
add the opt-in systemd backend, 29 tests and the systemd test image. On 11
October 2026 the final native suite passes 448 tests with 54 expected skips
(502 total, 294.341 seconds); the Debian image passes 492 with 10 skips in
253.965 seconds. The Ubuntu 24.04 (systemd 255) and 26.04 (systemd 259)
images each pass all 29 systemd tests and the 24 queue tests. Ruff, mypy, the
demo, Python 3.9 syntax and a clean wheel install pass. All 211 tested files
match each image, and all 35 installed package files match source.

The subsequent [Linux memory and process limits](../artifacts/changes/linux-resource-limits.md#verification-and-self-review)
move the runtime format to 9 and add 22 tests. On 11 October 2026 the final
native suite passes 464 tests with 60 expected skips (524 total, 301.584
seconds); the Debian image passes 508 with 16 skips in 257.564 seconds. The
Ubuntu 24.04 and 26.04 systemd images each pass 88 systemd, limit and queue
tests with controllers enabled. Ruff, mypy, the demo, Python 3.9 syntax and a
clean wheel install pass. All 214 tested files match each image, and all 36
installed package files match source.

The subsequent [Linux CPU-time limit](../artifacts/changes/linux-cpu-limit.md#verification-and-self-review)
moves the runtime format to 10 and adds 16 tests. On 11 October 2026 the final
native suite passes 476 tests with 64 expected skips (540 total, 298.745
seconds); the Debian image passes 520 with 20 skips in 254.010 seconds. The
Ubuntu 24.04 and 26.04 systemd images each pass 104 systemd, limit, watcher and
queue tests, including CPU budgets enforced after owner loss. Ruff, mypy, the
demo, Python 3.9 syntax and a clean wheel install pass. All 216 tested files
match each image, and all 37 installed package files match source.

The subsequent [macOS supervisor jobs](../artifacts/changes/launchd-supervisor-jobs.md#verification-and-self-review)
add the launchd backend and 21 tests. On 11 October 2026 the final native
suite passes 491 tests with 70 expected skips (561 total, 286.952 seconds);
the Debian image passes 535 with 26 skips in 263.151 seconds. The 6 opt-in
native launchd tests pass on this Mac from a relocated runtime copy, and the
Ubuntu 24.04 and 26.04 images each pass 119 systemd, limit, queue and launchd
tests. Ruff, mypy, the demo, Python 3.9 syntax and a clean wheel install pass.
All 219 tested files match each image, and all 38 installed package files
match source.

The subsequent [queue service installation](../artifacts/changes/service-install.md#verification-and-self-review)
adds `service install` and `service uninstall` and 19 tests, and makes macOS
supervisor jobs `Interactive` after launchd's default limits slowed them. On 11
October 2026, on a busy Mac, the final native suite passes 506 tests with 74
expected skips (580 total, 617.326 seconds); the Debian image passes 550 with
30 skips in 250.386 seconds. The 7 native launchd tests pass, and the Ubuntu
24.04 and 26.04 images each pass 151 systemd, limit, queue, install and launchd
tests plus a user-manager restart check. Ruff, mypy, the demo, Python 3.9
syntax and a clean wheel install pass. All 222 tested files match each image,
and all 39 installed package files match source. One earlier full Mac run
failed an existing cleanup-integration test under load; it passed alone and on
the next full run.

The subsequent [sandbox backends](../artifacts/changes/sandbox-backends.md#verification-and-self-review)
wrap one command in Seatbelt on macOS or bubblewrap on Linux and add
`sandbox check`, a `sandbox` doctor report and 33 tests. On 12 October 2026
the final native suite passes 519 tests with 84 expected skips (603 total,
497.563 seconds); the Debian image passes 560 with 43 skips in 250.864
seconds, reporting the sandbox unavailable there. The Ubuntu 24.04 and 26.04
systemd images each pass 90 systemd, limit, queue, install and sandbox tests,
including the user-manager escape check. The macOS escape and sandboxed
Xcode/Swift probes pass opt-in on this Mac. Ruff, mypy, the demo and Python
3.9 syntax/install pass, and every file in the test images matches source.

The subsequent sandbox run wiring stores `run --sandbox` on the task (runtime
format 11), wraps the fixture command at the process boundary inside any
systemd scope and adds 6 tests. On 12 October 2026 the final native suite
passes 525 tests with 84 expected skips (609 total, 290.033 seconds); the
Debian image passes 565 with 44 skips in 257.968 seconds, refusing sandboxed
runs where no backend exists. The Ubuntu 24.04 and 26.04 systemd images each
pass 120 systemd, limit, queue, install and sandbox tests, including real
sandboxed counter and terminal fixtures plus a run combining limits and the
sandbox. Ruff, mypy and Python 3.9 syntax/install pass.

The subsequent [Linux disk limit](../artifacts/changes/linux-disk-limit.md#verification)
enforces `disk_bytes` for workless counter runs: the request implies the
command sandbox, whose only writable filesystem becomes a size-capped tmpfs
bound at `/tmp` by a private user/mount-namespace gate outside bubblewrap. The
bound holds under owner loss because it is a kernel mount, and the payload's
mount power is dropped. Workspaces stay outside the bound and are refused with
`resource_limit_unavailable`. A Python 3.13+ `Path.resolve` change that had
silently disabled symlink-loop detection in the cleanup reference scan was
fixed during qualification. On 12 October 2026 the final native suite passes
531 tests with 85 expected skips (616 total, 320.207 seconds); the Debian
image passes 571 with 45 skips in 265.866 seconds, refusing disk requests
where user namespaces are unavailable. The Ubuntu 24.04 and 26.04 systemd
images each pass 573 with 43 skips (254.898 and 221.149 seconds), including
real capped-filesystem writes, mount-escape refusals, a disk+scope run and a
disk-only run finishing inside the fence. Ruff, mypy and Python 3.9
syntax/install pass.

The subsequent [credential store](../artifacts/changes/credential-stores.md)
lands the A1 storage half: a mode-0600 profile index in the per-user config
directory, file, Keychain (ctypes, never the `security` CLI) and Secret
Service (`secret-tool`, secrets on stdin) stores, `auth
status|add-key|logout` commands that never open the state directory, and
doctor reporting. ChatGPT `auth login` remains deferred. On 12 October 2026
the final native suite passes 549 tests with 87 expected skips (636 total);
the Debian image runs the 19 credential tests, including a real-subprocess
stub `secret-tool`. Ruff, mypy and Python 3.9 syntax/install pass.
