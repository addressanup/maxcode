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
