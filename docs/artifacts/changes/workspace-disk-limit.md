# F5 workspace disk bound for agent runs

Tier 3, solo assurance. F5's open disk item is a bound that covers the
workspace an agent run actually writes. This slice adds
`policy.budget.max_disk_bytes`: a measured bound over the run's declared
`write_root`, enforced on both platforms.

## Why a measured bound, not a filesystem cap

The fixture `disk_bytes` control mounts a size-capped tmpfs over the run's
only writable path — a hard ceiling, but only for a run with no workspace.
A workspace must persist: capping it with tmpfs would discard the work, and
project quotas need filesystem support the release does not select. The
measured bound trades hardness for coverage: the runtime walks the write
root, sums `st_blocks` (du semantics), and stops the run once usage passes
the cap. A write can overshoot until the next check; the overshoot bound is
one dispatch's output plus the check's own walk latency.

## Design

**Where it binds.** `max_disk_bytes` joins `policy.budget` — the record is
pinned on the session like the other budgets, so the bound is part of the
task's authority, not a supervisor guess. It measures `write_root`; with a
bound workspace that resolves inside the prepared worktree, so repository
work is the bounded surface. A bound with no writable root (no `write_root`
and no `--repository`) is refused at submission — a cap must name a
surface.

**Where it checks.** Two places, same measurement:

- `gate_and_dispatch` measures before deciding each queued operation.
  A breach sets the gate's `stopped` reason to `disk_limit_exceeded`;
  undecided proposals stay proposed and the run settles `failed`. This
  catches bytes the byte-accounting budgets cannot see — subprocess
  writes from `run_command` and `start_process`, Git objects created by
  commands, anything that lands on disk without passing through a file
  tool.
- The run loop measures at each turn boundary, before the next billed
  call — the same settle. This catches usage that grew while the run
  waited (an approval wait, a usage-limit pause, a resumed attempt).

**Honest limits.** The bound is reactive, not a wall: nothing stops a
single dispatch mid-flight, so a run can exceed the cap by what one tool
execution writes. It counts allocation, not logical bytes (sparse files
measure their real blocks). It measures only the declared write root —
transient command scratch (`run_tmp`, the attempt's process directory) is
removed by the runtime rather than counted, and the bound does not cover
the state directory itself. On macOS this is the disk bound the platform
decision leaves open for capacity: there is still no size-capped
filesystem there, but the measured bound applies to every host.

## Verification

- A `max_disk_bytes` budget without `write_root` or a workspace refuses at
  config validation; with either, it validates.
- A two-write turn where the first write crosses the cap stops the gate
  mid-queue: the second proposal stays `proposed`, the run settles
  `failed`/`disk_limit_exceeded`, and the first write remains on disk as
  evidence.
- Pre-existing usage over the cap settles the run at the turn boundary
  before the first billed call — zero invocation records commit.
- Ruff, mypy and the Python 3.9 parse are clean; the CLI schema accepts
  the new budget key.
