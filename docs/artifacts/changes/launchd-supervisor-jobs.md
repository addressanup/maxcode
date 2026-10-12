# F5 macOS supervisor jobs

Tier 3, solo assurance, based on `e618c6de9c03dc47b710391b17236943863b6239`.
On 11 October 2026 the user approved the Mac version of the
[Linux supervisor units](systemd-supervisor-units.md). With
`harness service run --supervisor-units launchd`, the queue service starts each
run's supervisor as its own launchd job in the user's `gui/<uid>` domain, the
logged-in scope selected in the [service contract](native-service-preflight.md).
Installing the dispatcher itself and macOS resource limits remain separate
work.

## What is different on macOS

Probes on the diagnostic Mac (macOS 27.0.1) found:

- Stopping a launchd job (`launchctl bootout`) kills its process group, but a
  child started in a new session survives. maxcode's direct supervisors start
  in a new session, so they outlive a dispatcher job, but as unmanaged
  processes that launchd does not track. The service contract rejected relying
  on such escapes; each supervisor needs its own job.
- A job that imported maxcode from this checkout on the Desktop stalled, while
  the same interpreter with no Desktop access exited in 0.07 seconds. macOS
  privacy protection keeps background jobs out of folders such as Desktop,
  Documents and Downloads unless the user grants access. The launchd probes had
  already copied their worker out of the checkout for this reason.
- `launchctl list` prints one row per job in the caller's domain with the PID
  (or `-`), the last exit status (an exit code, or a negative signal number) and
  the label. Not-found queries exit 113; bootstrapping a loaded label fails.

## Scope and acceptance

Add `launchd` to `--supervisor-units` on macOS. It is refused with exit 8
before state is opened unless the `gui/<uid>` domain answers and the
interpreter, installed package and state directory are outside the folders
macOS protects from background jobs (`~/Desktop`, `~/Documents`, `~/Downloads`,
`~/Library/Mobile Documents` and `/Volumes`). The caller's own session type
does not matter: the probes ran from a `Background` session and still reached
jobs in `gui/<uid>`.

Acceptance matches the Linux slice: a run started through a job keeps running
and finishes once after its dispatcher job is stopped; a restarted dispatcher
never starts a second supervisor for a run whose job is loaded; a pre-claim
failure stops dispatch and keeps the failed job until the next start; the
dispatcher removes only exited jobs of its own state directory and runs; and an
unanswered manager query stops dispatch.

## Design

**Labels.** `org.maxcode.<16 hex>.<run_id>`, where the hex is the start of the
SHA-256 of the state directory, as for systemd units.

**Launch.** The dispatcher writes a private plist (mode 0600) to a `launchd/`
directory (mode 0700) in the state directory, then runs
`launchctl bootstrap gui/<uid> <plist>`. The job runs the same supervisor
command with the existing minimal environment, `RunAtLoad=true`,
`KeepAlive=false` (never restarted), default process-group cleanup, a 0077
umask, no output and `ProcessType=Interactive` (see the correction below). A failed bootstrap is followed by a query: a loaded label
is watched, not relaunched; an absent label means no job exists, and the plist
is removed.

**Crash windows.** As on Linux, the fixed label makes launchd's job table the
launch record, and launchd refuses a second job with a loaded label. A plist
with no loaded job, left by a crash before bootstrap, is removed at the next
dispatcher start. Logging out ends the GUI domain and its jobs, which the
selected scope allows.

**Observing and removal.** One `launchctl list` call per refresh, at most
every 0.5 seconds, reads every watched job. A job with a PID is running; a
loaded job without one has exited with its recorded status; a watched label
that disappears counts as an unknown exit. `launchctl list` reads the caller's
domain, so a label missing from it is confirmed with
`launchctl print gui/<uid>/<label>`; if that finds the job, the two views
disagree and dispatch stops rather than guessing. After an exit the dispatcher runs
`launchctl bootout` for that exact label and deletes its plist. Unlike a
systemd scope, launchd does not track processes outside the job's process
group, so there is no emptiness check; the job's own group was already ended
when its main process exited.

**Code reuse.** The queue service's unit launcher now takes either the systemd
or the launchd backend; both supply the same states, launch, removal, listing
and exit-status operations.

*Correction, found in the [service install slice](service-install.md):* the
first version set no `ProcessType`. launchd then applies light resource limits,
which on a busy Mac stretched a fixture's 50 ms sleeps about threefold: a
40-step run took 6.98 seconds and missed its deadline, against 2.25 seconds with
`ProcessType=Interactive`, the class macOS uses for apps. Supervisor jobs now
use it because runs are work the user requested and waits on. The earlier
native runs passed while the Mac was less loaded.

## Compatibility, risks and rollback

No database format change. The `service run` response's `supervisor_units`
gains the value `launchd`.

Risks: user projects often live in protected folders. A supervisor started by
launchd cannot prepare a Git workspace there without a privacy grant, which
needs a stable signed program identity; that belongs to distribution work
(D1). Until then, launchd mode suits state and repositories outside those
folders, and this checkout's own tests run a copy of the runtime from a
temporary directory. The `Aqua` and `launchctl list` behavior is observed on
macOS 27.0.1, not yet on macOS 26.

Rollback removes the option, module and tests; leftover jobs can be listed with
`launchctl list | grep org.maxcode.` and removed by label.

## Verification and self-review

Verified source candidate: `90bf898ab0439c0045b2130676d44124e14f9bdd`.

11 October 2026. The native Mac is macOS 27.0.1 on arm64; the checkout's
interpreter is CPython 3.11.15 managed by uv outside the Desktop. The Linux
evidence uses the same Debian image and Ubuntu 24.04 and 26.04 systemd images
as the earlier F5 slices.

| Check | Result |
|---|---|
| Native launchd jobs | All 6 opt-in tests pass in about 24 seconds, using a copy of the runtime in a temporary directory, and passed three more times before the final run. Each run left no `org.maxcode.` job and no temporary directory behind. |
| Full native Mac suite | 561 total: 491 pass and 70 expected skips in 286.952 seconds. |
| Full Debian suite | 535 pass and 26 skip (561 total) in 263.151 seconds; Ruff, mypy and the demo pass in the image. |
| Systemd containers | Because the unit launcher is now shared, Ubuntu 24.04 and 26.04 each rerun 119 systemd, limit, watcher, queue and launchd-fake tests: all pass, with 1 skip that applies only without a manager. |
| Static checks | Ruff and mypy (35 source/demo modules) pass. All 87 Python files parse as Python 3.9. |
| Packaging | The wheel contains `launchd_jobs.py`; it installs on the Mac's CPython 3.9.6 under the constraints, `pip check` passes, and the launchd and systemd fake-manager tests pass against the installed package. From that installation outside the Desktop, launchd mode is available. |
| Image correspondence | All 219 source, test, schema, configuration and task files match in the Debian, Ubuntu 24.04 and Ubuntu 26.04 images; all 38 installed package files match source. Debian image ID `sha256:f58ae95e33ec8c0bca0e1f7c2dc04904cb831e2d75e57f1d49f164ba43163066`. |
| Documentation | All Markdown links and anchors, code fences and diff whitespace pass; the 73 numbered requirements and 29 release-test rows are unchanged. |

What the native tests show: a launchd-mode dispatcher runs a supervisor job
once and removes it with its plist; when the dispatcher itself runs as a
launchd job and is booted out, the supervisor job keeps the run alive under
the same owner until it finishes, and a restarted dispatcher removes the job;
in direct mode the supervisor also survives a booted-out dispatcher job, but
no launchd job tracks it; an existing job blocks a relaunch until it exits; a
failing pre-claim job stops dispatch until the next start, which removes it
and runs the task once; and a plist without a job is removed at start.

Found during development: one probe job that imported maxcode from the
Desktop checkout stalled until it was booted out, and may have caused a macOS
privacy prompt; later probes and tests never touch the Desktop from a job. An
older systemd test used `launchd` as its example of an invalid mode and
started a real service once the mode became valid; it registered no jobs and
now uses `upstart`. 21 tests were added.

Solo self-review checked the protected-folder refusal, the fixed label and
plist, the bootstrap-refusal and two-view absence checks, that only exited jobs
of this state directory are booted out, the shared launcher refactor, and the
documentation. This is self-review, not an independent audit. macOS 26 is not
yet tested.
