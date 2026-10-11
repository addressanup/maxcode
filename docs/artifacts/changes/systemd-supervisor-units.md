# F5 Linux supervisor units

Tier 3, solo assurance, based on `5bb789890223404277ad7eab7ce6873db15c1a6b`.
On 11 October 2026 the user approved building the Linux service work first.
This slice lets the queue service start each run's supervisor as its own
transient systemd user unit, so stopping or restarting the dispatcher, even
when it runs under systemd itself, no longer stops running work. It is the
first of the [platform decision](release-platform-decision.md)'s next F5
slices. Resource limits, the macOS backend and installing the dispatcher as a
service remain separate work.

## Scope and acceptance

Add `harness service run --supervisor-units systemd` on Linux. The default,
`direct`, keeps today's detached child supervisors. Direct `harness run` and
`attach` dispatch are unchanged.

Acceptance:

- A run started through a unit keeps running, and finishes once, after its
  dispatcher is stopped, including when the dispatcher itself is a systemd unit
  that is stopped.
- A restarted dispatcher never starts a second supervisor for a run whose unit
  exists, and starts a queued run again only after the manager reports that
  run's unit absent or exited.
- A supervisor that exits with an error before claiming its run stops dispatch,
  as in direct mode, and its failed unit is kept for diagnosis until the next
  dispatcher start.
- The dispatcher removes only units it can attribute to its own state
  directory and runs, only after their main process has exited, and only when
  no process remains in the unit.
- Without a reachable user manager, the request fails with exit 8 before any
  state is opened. An unanswered manager query stops dispatch rather than
  guessing.

Tests use fakes on every platform and real units, opt-in, in a systemd test
container. Run focused checks, both full diagnostic suites, lint, types, the
demo and packaging checks.

## Design

**Unit identity.** Each name is `maxcode-<16 hex>-<run_id>.service`. The hex
is the start of the SHA-256 of the resolved state directory, so dispatchers
for different state directories never touch each other's units. The run ID
comes from the database and is validated before use.

**Launch.** The dispatcher runs `/usr/bin/systemd-run --user` with the unit
name, `Type=exec`, `RemainAfterExit=yes`, discarded output, the state
directory as working directory and the existing minimal child environment,
then the same supervisor command as direct mode. No shell is involved. The
manager connection uses the private user-manager socket, as the
[preflight](native-service-preflight.md) does.

**Why no new database record.** Run IDs are durable, so the unit name for a
launch is fixed before the call. The manager refuses a second unit with the
same name, so a delayed or repeated registration cannot start a second
supervisor, and the run lock still blocks any second owner. With
`RemainAfterExit=yes`, an exited unit stays loaded, with its exit status, until
maxcode removes it; a failed unit stays until it is reset. While a supervisor
from a unit can be alive, that unit is listed. The manager's unit table is
therefore the launch record, and the runtime format stays at 8.

| Moment of a dispatcher crash | What the restarted dispatcher sees | Action |
|---|---|---|
| Before `systemd-run` | No unit; run queued | Launch normally. |
| During `systemd-run` | Unit present, or absent and possibly registered later | Present: watch it, never relaunch. Absent: launch; a late registration makes this launch fail as a duplicate, and the dispatcher then watches the existing unit. |
| After the supervisor claimed | Run active or finished; unit running or exited | Watch it; remove it once its process has exited and it is empty. |
| After a failed pre-claim exit | Failed unit; run queued | Remove the failed unit, then launch: restarting the dispatcher is the operator's retry, as in direct mode. |

**Observing units.** One `systemctl --user show` call per refresh reads the
watched units' load, active and sub states, result, main exit status and
current task count. Refreshes run at most every 0.5 seconds. An active or
activating unit is running; `active`/`exited` and `failed` units have exited
with their recorded status; a unit that disappears while watched counts as an
unknown exit.

**Removal.** After an exit, `systemctl --user stop` unloads an `active`/`exited`
unit and `reset-failed` unloads a failed one, but only when the unit's current
task count is 0. A unit that still holds processes, or reports no count, is
left alone, because stopping it would kill processes whose effects are unknown.

## Findings from the systemd containers

- **Ubuntu 24.04, systemd 255.** The user manager has the `cpu`, `memory` and
  `pids` controllers. An exited, empty unit reports no control group; a
  leftover background process keeps the group, with a task count of 1.
- **Ubuntu 26.04, systemd 259.** No controllers are enabled until a unit asks
  for one, so the user manager starts with none, and a unit that holds a
  leftover process reports no task count. The removal rule treats an
  unmeasured count as not empty, so such units are kept. The limits slice must
  check delegation through the manager, not by reading the user manager's
  controller list.
- **Both.** A second unit with a loaded name is refused. A program that does
  not exist creates no unit. With `Type=exec`, `systemd-run` reports a start
  that fails. In containers, `systemd-modules-load.service` fails because no
  kernel modules can load; the user manager is unaffected.
- **Why this slice is needed.** With `direct` supervisors, stopping a
  dispatcher unit signals the supervisor and fixture together. The run ends
  `failed` or `interrupted`, depending on which process records the loss first.

## Compatibility, risks and rollback

No database format, dependency or default behavior changes. The `service run`
response gains a `supervisor_units` field, and two error codes appear:
`supervisor_units_unavailable` (exit 8) and `supervisor_unit_state_unknown`
(exit 7). Units belong to the logged-in user's manager, so logging out stops
them and their runs, as the selected service scope allows.

Risks: the evidence comes from a privileged container on Docker Desktop's
Linux kernel, not from Ubuntu hosts, so it is development evidence, not
qualification. Each watched unit costs one batched manager query per refresh.
Escaped processes keep their unit loaded until a later slice decides how to
end them.

Rollback removes the option, the module, its tests and the test image; units
left behind can be listed with `systemctl --user list-units 'maxcode-*'` and
removed by name.
