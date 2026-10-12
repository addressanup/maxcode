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
umask and no output. A failed bootstrap is followed by a query: a loaded label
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
