# F5 queue service installation

Tier 3, solo assurance, based on `f5eaebd9767d5bd4fd76f34ddc9ac1aa8b8fdf45`.
On 11 October 2026 the user approved installing the queue service. This slice
adds `harness service install` and `harness service uninstall`, which register
the dispatcher as a per-user service that starts now and at each login, on
Linux as a systemd user service and on macOS as a launchd agent. The
dispatcher always uses the platform's supervisor units or jobs, so restarting
or removing it leaves running work alone. These commands are the first that
change the user's login configuration; uninstall reverses them.

## Interface

```sh
harness service install --max-active 2
harness service uninstall
```

Both act on the state directory selected by `--state-dir`, so each state
directory has its own service, named from the same 16-hex hash as its units
and jobs: `maxcode-<hash>-dispatcher.service` on Linux and
`org.maxcode.<hash>.dispatcher` on macOS. `harness service status` adds an
`installation` object with the manager, name, definition path and whether the
service is installed and active. The service preflight moves to report version
2: `installation_supported` is now true when the manager answers and, on macOS,
when the runtime is outside the folders macOS protects from background jobs.
The obsolete `resource_limits_supported` field is dropped; the doctor's
resource report covers limits. Version-1 reports remain valid in the schema.

## Design

**Linux.** The unit file goes in the user manager's configuration directory,
read from `systemctl --user show -p UnitPath` (normally
`~/.config/systemd/user`). It runs the current interpreter with the existing
minimal environment, `Type=exec`, `Restart=on-failure` after 5 seconds, at most
5 starts in 5 minutes, and `WantedBy=default.target`, so the user manager starts
it at login. Every command-line argument and environment value is quoted, with
`%` and `$` escaped, and arguments containing control characters are refused.
Install writes the file atomically (mode 0600), reloads the manager, then runs
`enable --now`, or `restart` if the service was already active.

**macOS.** The agent plist goes in `~/Library/LaunchAgents`, where launchd
loads it at each login. It uses `RunAtLoad`, restarts only after an
unsuccessful exit (`KeepAlive` with `SuccessfulExit=false`, at most every 5
seconds), a 0077 umask and no output. It keeps launchd's default light
resource limits, which only delay its dispatch polling; the supervisor jobs it
starts are `Interactive`. Install writes the plist atomically (mode 0600); if
the agent is loaded it is booted out first, then bootstrapped into `gui/<uid>`
and enabled. The same protected-folder refusal as for launchd jobs
applies to the interpreter, package and state directory.

**Safe install.** Install refuses with exit 11 while a foreground
`service run` holds this state directory's service lock; an already installed
dispatcher may hold it, because install then updates it. A definition that is
identical, with the dispatcher active and holding the lock, is left as is.
Otherwise install waits up to 15 seconds for the dispatcher to hold the lock
with the requested `--max-active`. If it does not, install removes what it
added and fails with `service_installation_failed`.

**Uninstall** stops the dispatcher, disables it and deletes the definition.
Supervisors and queued work stay as they are; uninstalling a service that is
not installed succeeds without changes. With no dispatcher left, units or jobs
of runs that finish afterwards stay registered, holding no processes, until
the next dispatcher start for that state directory removes them.

## Compatibility, risks and rollback

No database format change. New response fields are optional; the preflight
report gains version 2. Each install writes one file in the user's
configuration and registers it with the user's manager.

Risks: the service runs the interpreter that installed it, so moving or
deleting that environment breaks it until it is reinstalled. Starting at login
is the managers' documented behavior; the Linux evidence restarts the user
manager to stand in for a login, and the macOS tests use a temporary agents
directory, so neither covers a real login. Logout and reboot behave as the
selected logged-in scope allows.

Rollback: run `harness service uninstall` for each installed state directory
before removing the code.

## Verification and self-review

Verified source candidate: `dd340239c770ea510e696544e034bc95c4627c5c`. It is the
install commit `a18b325a700bb4d81230bdfbfeccb74ad877e915` plus the launchd
`ProcessType` fix described in the
[supervisor jobs brief](launchd-supervisor-jobs.md).

11 October 2026, on the same native Mac, Debian image and Ubuntu 24.04 and
26.04 systemd images as the earlier F5 slices. Other programs kept the Mac busy
throughout (load average about 3 to 10, with a Next.js server at full CPU), so
Mac runs took about twice as long as earlier ones.

| Check | Result |
|---|---|
| Systemd containers | Each release passes 151 tests in about 51 seconds, including the 3 native install tests, with 2 skips that apply only without a manager. After install, restarting the user manager as root (standing in for a login) brings the dispatcher back holding the lock; uninstall then leaves no unit file. |
| Native launchd | All 7 opt-in tests pass in 22.348 seconds, including install from a temporary agents directory, restart after `SIGKILL`, a changed limit and uninstall, after three earlier passing runs of the fix. No job or `LaunchAgents` entry was left. |
| Full native Mac suite | 580 total: 506 pass and 74 expected skips in 617.326 seconds. |
| Full Debian suite | 550 pass and 30 skip (580 total) in 250.386 seconds; Ruff, mypy and the demo pass in the image. |
| Static checks | Ruff and mypy (36 source/demo modules) pass. All 90 Python files parse as Python 3.9. |
| Packaging | The wheel contains `service_install.py`; it installs on the Mac's CPython 3.9.6 under the constraints, `pip check` passes, and the install, preflight and launchd tests pass against the installed package. |
| Image correspondence | All 222 source, test, schema, configuration and task files match in the Debian, Ubuntu 24.04 and Ubuntu 26.04 images; all 39 installed package files match source. Debian image ID `sha256:236e9219bcb8c1f710c5966d14454bf825acb2a731e876a7054c2f88516e5b09`. |
| Documentation | All Markdown links and anchors, code fences and diff whitespace pass; the 73 numbered requirements and 29 release-test rows are unchanged. |

Earlier results on the install commit, kept as evidence:

- The first full Mac run failed one existing test,
  `test_cleanup_and_dirty_retention_coexist_with_restarted_mixed_queue`: a
  waited cancellation of a terminal fixture returned exit 7 instead of 5. The
  run took 519.852 seconds under load. The test passed three times alone, and a
  second full run passed (506 pass, 74 skips, 620.665 seconds). The cause is
  not established; this change does not touch that path.
- Two native launchd tests failed: runs whose 50 ms sleeps took about three
  times longer missed their deadlines (`process_deadline_exceeded`). The cause
  was launchd's default light resource limits, fixed by
  `ProcessType=Interactive` for supervisor jobs.

Found during development: a test helper counted the installed agent as a
supervisor job, a native test's run finished before the uninstall it was meant
to outlive, and a native test left exited units for a later dispatcher; all
were fixed in the tests. 19 tests were added.

Solo self-review checked the quoting and refusal of unsafe unit arguments, the
foreground-lock refusal, the idempotent and updating paths, rollback after a
failed start, that uninstall leaves supervisors alone, the preflight version 2
schema, and the documentation. This is self-review, not an independent audit;
neither a real login nor macOS 26 is tested.
