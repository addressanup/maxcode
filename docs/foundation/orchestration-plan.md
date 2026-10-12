# Ordered development waves

Use one active implementation at a time, on a local change branch. The default
parallelism limit is **1**; no agents or shared-worktree concurrent writers are
required. Read-only checks may run concurrently when independent. Tests that
launch processes use their own temporary state. Never use the user's live
runtime database as a fixture. No automatic publication, service installation,
protected-branch integration or release is part of this plan.

| Wave | Work / dependency | Shared files and ownership | Exit evidence |
|---|---|---|---|
| 0 | Complete the six-step product foundation, retaining existing decisions. | One writer owns `docs/foundation/`, package/constraints, README, CI and static-check repairs. | Six current complete rows; passing install/lint/typecheck/tests; honest platform gaps. |
| 1 | F1 complete for the diagnostic counter, Git roots and Linux descendants; [owner-loss qualification](../artifacts/changes/owner-loss-qualification.md) closes this wave after Wave 0. | Single writer owns `broker.py`, `linux_scope.py`, `processes.py`, `supervisor.py`, `control.py`, `git_workspace.py`, runtime store/schema if needed, broker/process/workspace/scope/queue tests and one change brief per slice. | Real live handle and stable owner/resource identity; stale-owner rejection, cancellation and failure tests; uncertain owner loss retains capacity. No arbitrary command/model admission. |
| 2 | F2 complete for the single-run diagnostic scope: [new-run session/event checkpoints](../artifacts/changes/diagnostic-session-checkpoints.md), [diagnostic operation/resource projections](../artifacts/changes/diagnostic-resource-projection.md) and [explicit legacy binding](../artifacts/changes/legacy-session-binding.md) implemented and [integration-qualified](../artifacts/changes/session-integration-qualification.md). | Serialize changes to both stores, canonical/CLI schemas, supervisor and state/runtime tests. | Atomic identity/event linkage and one active writer, including duplicate/crash races. Met for the declared diagnostic scope. |
| 3 | F3 fixed diagnostic PTY [integration-qualified](../artifacts/changes/pty-integration-qualification.md). F4 [cleanup preview](../artifacts/changes/workspace-cleanup-preview.md) and [guarded apply](../artifacts/changes/workspace-cleanup-apply.md) are [integration-qualified for diagnostic workspaces](../artifacts/changes/cleanup-integration-qualification.md). F5's [mandatory resource requests](../artifacts/changes/resource-admission-contract.md) now reject unavailable controls before submission. The [native limit probes](../artifacts/changes/native-resource-probes.md) now measure the limitations of inherited POSIX controls. The [per-user service contract and preflight](../artifacts/changes/native-service-preflight.md) record the selected logged-in scope and observe manager prerequisites. The [platform decision](../artifacts/changes/release-platform-decision.md) selects release targets, sandboxes and limit mechanisms. macOS [launchd jobs](../artifacts/changes/launchd-supervisor-jobs.md), Linux [supervisor units](../artifacts/changes/systemd-supervisor-units.md), [memory and process limits](../artifacts/changes/linux-resource-limits.md) and a [CPU-time budget](../artifacts/changes/linux-cpu-limit.md) exist, and the dispatcher [installs](../artifacts/changes/service-install.md) as a per-user service; disk limits and qualification remain next. Resolve each remaining platform/data/security decision before its affected implementation. | Process/control/store/schema are shared with all three items: sequence them. Workspace module/tests belong to F4; `resource_limits.py`, `native_service.py`, CLI/schema, native feasibility probes and service/queue tests belong to F5. | Bounded PTY lifecycle; guarded cleanup; declared platform controls and service behavior have evidence. |
| 4 | F6 deterministic Foundation qualification after F1–F5. | One integrator owns CI, pinned target profiles, fault fixtures, packaging and qualification claims. | Complete platform-specific fault matrix on Linux/macOS, including the selected native toolchain and execution profile. |
| 5 | Required P1 stages: built-in agent, external adapter, distribution, then pilot. Each stage depends on the prior gates specified in the backlog. By user decision, the model-free A2/A3 [policy primitives](../artifacts/changes/agent-policy-primitives.md) started early in `harness_agent`; their integration still waits for F6. | Keep canonical schemas/stores, policy and CLI contracts serialized; split bounded briefs before implementation. | All applicable release tests, candidate acceptance/export, signed update/removal and selected pilot evidence. |
| Deferred | P2 remote clients, teams, public extensions/commercial scope. | No files assigned until a separate product decision and scoped brief exist. | No implementation or release promise inferred from inclusion in the roadmap. |

See [priorities, effort and acceptance criteria](feature-backlog.md) for every
feature group. Waves 1 and 2 are complete for their declared diagnostic scope.
Wave 3 has resolved the F3 diagnostic PTY/service mechanism, pinned its test
profiles and implemented terminal persistence, bounded input and replay.
F3 integration qualification completes that fixed-fixture scope. F4's
[read-only cleanup preview](../artifacts/changes/workspace-cleanup-preview.md) and
[guarded apply](../artifacts/changes/workspace-cleanup-apply.md) are now
[integration-qualified for diagnostic workspaces](../artifacts/changes/cleanup-integration-qualification.md).
F5's [resource-admission contract](../artifacts/changes/resource-admission-contract.md)
now rejects mandatory unavailable controls. The
[native limit probes](../artifacts/changes/native-resource-probes.md) rule out a
direct mapping to inherited POSIX limits on the measured profiles. Native
enforcing backends, release platform choices and installed-service integration
and qualification remain next. The
[service contract and preflight](../artifacts/changes/native-service-preflight.md)
now record the selected logged-in scope and observe manager prerequisites.
F1–F4 qualification does not complete later resource classes, model execution
or the F6 gate.

If parallel implementation is explicitly chosen later, use isolated branches or
worktrees with disjoint file ownership, declare the cap before starting, and
serialize integration through one owner. Never run concurrent writers against
the shared stores/schema/CI/docs files above. Rebase and rerun affected checks
after integration; separate branch results do not prove the combined result.

Each Tier 2/3 build has one brief and actual-risk checks. Solo self-review is
the current assurance mode. A real external, destructive or release boundary
needs the relevant authority; ordinary local implementation and verification
continue without a new approval transition.
