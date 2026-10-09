# Architecture comparison

This records the rationale for the already selected
[shared Python/SQLite core and native platform broker boundary](../model-independent-session-architecture.md#linux-and-macos-execution-boundary).
It does not reopen that decision or select an untested isolation backend.
The normative component/data-flow, state, projection, resource and switch
contracts remain in the [session architecture](../model-independent-session-architecture.md).

Scores are design judgments against the requirements, not benchmarks: 1 = poor,
3 = plausible with substantial work, 5 = strong fit. Weighted totals divide by
100. A violated mandatory constraint disqualifies an option regardless of score.

| Option | Local task continuity A1/D1/R3 (25%) | Native Mac + Linux B2/H1 (25%) | Runtime-owned state/model replacement A4/D4/E4 (20%) | Explicit execution authority I1/S1 (20%) | Reuse of current implementation (10%) | Total |
|---|---:|---:|---:|---:|---:|---:|
| A. Client-owned agent process and provider-owned continuation | 1 | 4 | 1 | 2 | 2 | 2.05 |
| B. One Linux guest/container runtime required on every host | 4 | 1 | 5 | 4 | 3 | 3.35 |
| C. Shared durable local core; independent supervisors; native platform brokers | 5 | 5 | 5 | 3 | 5 | 4.60 |

A fails the required separation between client lifetime, canonical task state
and resource ownership. B can share a runtime implementation, but a required
Linux guest cannot satisfy the selected native macOS/Xcode constraint. C keeps
the existing transactional state and diagnostic supervision while putting
OS-specific handles and enforcement behind a common authority contract. Its
lower enforcement score acknowledges that neither shared code nor a broker
interface proves native restrictions; those mechanisms still need feasibility
work and qualification before arbitrary tools.

Selected C is recorded in baseline commit
`689b8f8c94ec1e4df8b3885d601757a160821032`. This comparison supplies missing
foundation evidence for that decision, not a new user choice.

| Failure mode | Required response / evidence |
|---|---|
| Client or dispatcher exits | Keep independent run owners; replay durable typed output/events after reconnect. Existing fixture runtime/queue tests cover a bounded subset. |
| Supervisor loses ownership, crashes, or leaves an unknown launch effect | Fence further mutations/proposals; retain uncertainty and capacity. Do not control a process using stored PID alone or automatically replay the launch. F1's counter, Git preparation and Linux descendant slices supply a live-lease boundary; their [diagnostic owner-loss contract is qualified](../artifacts/changes/owner-loss-qualification.md). Future resource classes and recovery mechanisms need separate evidence. |
| Stale worker/model or concurrent state writer | Bind owner generation, run/session, state version and model epoch; reject stale changes. Existing store tests cover version/ownership subsets; inference admission is future work. |
| Child exits while descendants or pipes remain | Confirm only the declared execution scope. Linux subreaper evidence cannot establish macOS whole-scope cleanup; unconfirmed scope blocks safe cleanup/reuse. |
| State/output persistence fails | Preserve acknowledged transactional state; record interruption when possible. Best-effort process cleanup does not fabricate durable evidence. Disk/power-loss qualification remains pending. |
| Unsupported native permission/identity boundary | Reject the execution profile when a mandatory control is absent; do not silently broaden it. General shell/model/external-agent admission stays gated. |
| Cleanup/update races with active or retained resources | Bind current identity, ownership and retained references; reject stale plans; preserve backup/compatibility boundaries. No deletion is authorized by a parent PID exit. |
| Provider protocol or context cannot represent the next request | Block before dispatch/commit, or record post-commit failure; never truncate authority or replay unknown operations to manufacture continuity. |

The implemented brokers cover the fixed counter, diagnostic terminal, existing
Git preparation and their adopted Linux descendants in the trusted diagnostic profile. The
[F3 platform contract](../artifacts/changes/pty-platform-contract.md) selects
supervisor-owned native PTYs through a fresh helper, retaining foreground
dispatch for the pinned diagnostic profiles. Native probes establish mechanism
feasibility; the [durable PTY slice](../artifacts/changes/durable-pty.md) implements
runtime admission, terminal state, bounded input and output gaps. The
[integration qualification](../artifacts/changes/pty-integration-qualification.md)
completes F3 for this fixed fixture. Terminal EOF does not prove descendant termination. Native enforcement,
local identity, OS service installation,
supported OS/CPU versions, provider contracts and artifact capture have explicit
decision points in the [requirements risk table](../cli-coding-harness.md#risks-and-decisions-by-dependency)
and [backlog](feature-backlog.md).
