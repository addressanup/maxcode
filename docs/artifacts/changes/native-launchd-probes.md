# F5 native launchd lifecycle probes

Tier 2, solo assurance, based on `329571e7e27283c124ed1be1d7f8eb3c006c5baa`.
All six foundation criteria retain current evidence. This bounded slice adds
mechanism tests for the already recorded separate dispatcher/run-job direction.
It changes no production runtime, service installation capability or state format.

## Scope and acceptance

Add test-only, explicitly opted-in probes for the current native Mac profile.
Each invocation uses a private temporary directory and random
`org.maxcode.probe.*` labels in the current user's `gui/<uid>` domain. Bootstrap
only finite fixed Python fixtures from temporary plists; do not write login
directories, enable jobs, change manager settings or use privileged identities.
The worker receives a clean environment, owns a real fixture lock, and records a
fresh instance identity and heartbeats. It uses a 40-second loop deadline and a
45-second safety alarm.

Exercise launcher return, dispatcher removal/replacement with the same owner
still heartbeating, duplicate registration, and owner failure without automatic
relaunch during a bounded observation interval. Read identity from the fixture;
never parse unstable `launchctl print` output or signal a stored PID. Confirm
fixture-lock release separately from manager command success.

Record attempted registration before calling launchctl. A failed or timed-out
registration is an unknown effect: never retry its launch automatically. Cleanup
targets only this invocation's exact labels, including uncertain submissions.
An absent label after an unacknowledged registration retains uncertainty and
files; a delayed registration can then be observed and explicitly removed.
Report unconfirmed cleanup and retain its directory for explicit repair. Regular
test discovery must never register native jobs; opted-in unavailable prerequisites
fail visibly instead of yielding a successful skipped qualification.

The current Linux image lacks a systemd user manager. Linux lifecycle probes,
runtime queue/supervisor integration, launch-intent persistence and crash
reconciliation, arbitrary descendants, logout, Xcode and resource enforcement
remain separate work. These fixed workers are not the real runtime dispatcher
or supervisor; a mechanism result cannot qualify their integration.

## Research and effect boundary

Apple describes per-user agents as belonging to the logged-in user and managed
jobs as foreground processes. Its [launchd guide](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html)
is design context. The installed macOS 27.0.1 `launchctl(1)` and
`launchd.plist(5)` manuals supply the candidate commands and plist keys:
`bootstrap gui/<uid> <path>`, exact-service `bootout`, `RunAtLoad=true`,
`KeepAlive=false`, finite `ExitTimeOut`, and default process-group cleanup.
No demand, calendar, socket or retry trigger is added.

Running the native tests temporarily registers jobs with the user's host manager.
The explicit opt-in confines those reversible verification effects to this test
invocation. Verify the local helper before running the native command:

```sh
MAXCODE_LAUNCHD_PROBES=1 .venv/bin/python -m unittest discover -s tests -p 'test_launchd_platform.py' -v
```

Rollback removes the test files and documentation. Production code, schemas,
dependencies, runtime data and service configuration remain unchanged. A native
test's cleanup must remove its registrations before deleting its temporary files;
worker deadlines limit execution if the test process itself is killed, but they
do not remove manager registrations.

## Verification and self-review

Verified source candidate: `ea38b23ccb0275b8f6873f8058d7d620519f20f5`.

10 October 2026: the final focused Mac run passes all 17 tests in 18.303 seconds:
three native probes and fourteen local helper tests. The profile is macOS
27.0.1 build 26A434 / Darwin 27.0.0 arm64, CPython 3.11.15, SQLite 3.53.1.
Each native invocation registered five unique jobs across the three cases. Both
native runs passed, before and after cleanup hardening. Cleanup confirmed each
exact registration absent and each started fixture's lock released before
removing its temporary files. The observation after owner failure lasts twelve
seconds; this supplies no claim about every future manager event or policy.

The helper tests exercise
default-off behavior, unavailable prerequisites, fixed private job configuration,
duplicate handles, failed/uncertain registration, unrecognized query results,
cleanup failure retention, delayed registration and real worker lock/exit
behavior. Mocked manager results are not native evidence. The final full Mac
suite passes 386 tests with 47 expected skips (433 total in 430.664 seconds):
44 Linux-only cases and the three separately executed native opt-in cases.
The final Linux helper-only run passes all fourteen tests in 0.568 seconds.
Self-review also renamed the helper's mock attribute to avoid shadowing
`unittest.TestCase.run`. Production code is unchanged throughout.

The initial full Linux run completed 432 tests in 719.272 seconds, with two
failures, two errors and three expected native opt-in skips. The three affected
existing scope methods are unchanged: deep-chain shutdown observed nine live
members rather than none; installed-CLI preparation returned wait-deadline exit
10 rather than 3, then its teardown found a nonempty directory; signal-denial
supervision exceeded its 60-second worker deadline. A Docker stats query also
exceeded ten seconds, a new image build waited without initial output, and one
test-log observation found no output for 73.7 seconds. These observations do not
establish the exact cause. A combined recheck passes all fourteen new helper
tests and the signal-denial case, but repeats the other two failures (17 tests
in 45.305 seconds). The three scope methods subsequently pass in both the
previous committed test image (13.576 seconds) and the final candidate image
(13.646 seconds), without the new helper tests in those invocations. Docker is
shared with other running development containers. These results establish
intermittency, not its root cause or timing reliability under every load.

The second full Linux attempt again passes all fourteen new tests, but reports
five failures and one teardown error in existing scope cases: expired leases,
graceful-root draining, installed-CLI preparation, inventory failure and Git
cleanup. It later stalls in `test_git_crash_boundaries`; one observation finds
the log unchanged for 80.3 seconds. That disposable container was explicitly
stopped (exit 143), after 129 test entries, and confirmed removed. This attempt
is incomplete, not a passing full run. Other development containers were not
stopped or reconfigured. Full Linux regression qualification remains unresolved
and needs a controlled runner and investigation; no existing assertion, fixture
or deadline was changed. No further full reruns were used to seek a green result.

Ruff, mypy (26 source/demo modules), dependency checks and the persistence demo
pass on both profiles. All 66 Python files parse with the Python 3.9 grammar. All 74
source/test/schema/config files match the Linux image; all 29 installed package
Python/schema files match its source. Production dependencies, installed package
contents, schemas, formats 2/8 and CI are unchanged. The image is
`maxcode-launchd-probe-tests:local`, ID
`sha256:f085445062b72b04f5406f79a3df46c1e49178832d4661d8628bf3bc25fac343`.

Solo self-review covers exact immutable job handles, no stored-PID control,
private temporary paths, environment clearing, bounded workers/manager calls,
unknown-effect retention, confirmed cleanup, opt-in scope and honest evidence.
This is self-review, not an independent audit. Only test helpers, tests and
documentation change. The probes qualify this fixed native launchd mechanism;
actual runtime integration, systemd lifecycle evidence and F5 completion remain
open.
