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
- **Ubuntu 26.04, systemd 259.** In these runs the user manager had no
  controllers, and a unit that held a leftover process reported no task count.
  The removal rule treats an unmeasured count as not empty, so such units were
  kept. *Correction, found in the
  [limits slice](linux-resource-limits.md):* systemd 259 does enable the
  controllers. They were missing because a `docker exec` during boot left a
  process in the container's root control group, which blocks systemd from
  enabling them. Both releases behave the same after a clean boot.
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

## Verification and self-review

Verified source candidate: `77c0478e6bc133cd9bffc85813fa2801cb11098b`.

11 October 2026. The native Mac is macOS 27.0.1 on arm64 with CPython 3.11.15.
The existing Linux image is the digest-pinned Debian Bookworm base with CPython
3.11.17 and no systemd. The systemd images run systemd as their first process
in a privileged container with a private cgroup namespace on Docker Desktop's
Linux 7.0.12 kernel: Ubuntu 24.04 with systemd 255 and CPython 3.12.3, and
Ubuntu 26.04 with systemd 259 and CPython 3.14.4, each with a lingering
UID 10001 user manager.

| Check | Result |
|---|---|
| Native systemd tests | Ubuntu 24.04 and 26.04 each pass all 29 systemd tests (6 native, 23 with fakes; 1 skip that applies only without a manager) in about 13 seconds, and the 24 queue tests. The six native tests also passed five times in a row on 24.04 and three times on each release before the final run. |
| Full native Mac suite | 502 total: 448 pass and 54 expected skips (the six native systemd tests among them) in 294.341 seconds. |
| Full Linux suite | 492 pass and 10 skip (502 total) in 253.965 seconds; Ruff, mypy and the demo pass in the image. |
| Static checks | Ruff and mypy (32 source/demo modules) pass. All 79 Python files parse as Python 3.9. |
| Packaging | The wheel contains `systemd_units.py` and the updated schema; it installs on the Mac's CPython 3.9.6 under the constraints, `pip check` passes, and the 23 fake-manager tests pass against the installed package. |
| Image correspondence | All 211 source, test, schema, configuration and task files match in the Debian, Ubuntu 24.04 and Ubuntu 26.04 images; all 35 installed package files match source. Debian image ID `sha256:a2937bde167d74647cd358f517aa434a84fb7973f69ecd1a30e4ad476754731a`. |
| Documentation | All Markdown links and anchors, code fences and diff whitespace pass; the 73 numbered requirements and 29 release-test rows are unchanged. |

During development the first native run hung: a test helper read the service's
output while building an assertion message, which waits for the service to
exit. The helper was fixed before any evidence run. The direct-mode contrast
test first expected only `interrupted`; six runs showed `failed` five times,
so it now accepts either outcome, as the findings explain.

Solo self-review checked the fixed command and environment, name validation,
the crash-window table against the code paths, the removal rule's refusal to
stop units with unmeasured or nonzero task counts, the unchanged direct mode,
and the documentation. This is self-review, not an independent audit. The
evidence comes from containers on Docker Desktop's kernel; Ubuntu host and VM
qualification remain F6 work.
