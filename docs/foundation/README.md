# Product foundation

Assessed 10 October 2026 against the six `l7-greenfield` completion criteria.
This is the single foundation status record. The product's delivery milestone
named **Foundation** is separate: finishing these planning and harness steps
does not establish a complete coding runtime or authorize model execution.

F1's process ownership is implemented in the
[fixed-counter](../artifacts/changes/fixed-counter-broker.md),
[Git preparation](../artifacts/changes/workspace-git-broker.md) and
[Linux descendant](../artifacts/changes/descendant-lease-fencing.md) slices.
The [fork ownership repair](../artifacts/changes/fork-lock-ownership.md) also
preserves live run/service locks across inherited child-context cleanup.
The [supervisor interruption repair](../artifacts/changes/supervisor-interruption-fencing.md)
now fences post-claim shutdown and failure reporting by the original token and
generation, preserving separate owner-loss reconciliation after lock release.
The [owner-loss qualification](../artifacts/changes/owner-loss-qualification.md)
completes F1 for these diagnostic resources: retained-by-owner continuity,
nonrecoverable handles after owner loss, conservative reconciliation and retained
uncertain capacity. All six foundation rows were reassessed complete at the
commit below. F2 is complete for the single-run diagnostic scope: the
[diagnostic session checkpoint slice](../artifacts/changes/diagnostic-session-checkpoints.md)
binds new runs and task-control events atomically. The
[diagnostic projection slice](../artifacts/changes/diagnostic-resource-projection.md)
now provides read-only operation/resource evidence from those checkpoints.
The [explicit legacy-binding slice](../artifacts/changes/legacy-session-binding.md)
now starts checkpoints at a new binding event while preserving old history and
execution uncertainty. Their
[integration qualification](../artifacts/changes/session-integration-qualification.md)
covers CLI reconnect/replay, service restart and new/legacy owner-loss paths.
F3's [platform contract](../artifacts/changes/pty-platform-contract.md) and
[durable PTY slice](../artifacts/changes/durable-pty.md) now implement its fixed
terminal lifecycle, bounded user input and typed output replay on both diagnostic
profiles. Their [integration qualification](../artifacts/changes/pty-integration-qualification.md)
completes F3 for the fixed diagnostic fixture. The
[ordered product backlog](../cli-coding-harness.md#remaining-foundation-backlog)
now has F4's [read-only cleanup preview](../artifacts/changes/workspace-cleanup-preview.md)
and [guarded apply](../artifacts/changes/workspace-cleanup-apply.md); integration
qualification is next.
Complete means the
cited evidence satisfies the criterion, not that the product feature is built.

| Step | Status | Evidence for met criteria | Remaining gaps | Commit assessed complete |
|---|---|---|---|---|
| 1. Requirements | complete | [Problem and users](../cli-coding-harness.md#product-problem-and-users); [first-release scope and constraints](../cli-coding-harness.md#first-release-boundary); numbered functional/non-functional requirements A–Z and [release tests](../cli-coding-harness.md#release-acceptance-tests); [success measures](../cli-coding-harness.md#success-measures-and-evidence); [risks and decision deadlines](../cli-coding-harness.md#risks-and-decisions-by-dependency). | None for the defined scope. Pilot cohort/threshold and execution-profile qualification remain explicit delivery decisions, not observed success. | `4c77e478dc5691a86563a904d9af7197e5630461` |
| 2. Feature backlog | complete | [Prioritized backlog](feature-backlog.md) records P0/P1/P2, dependencies, effort and acceptance for every feature group; preserves [delivery order](../cli-coding-harness.md#delivery-sequence-and-open-decisions) and F0–F6. | None; estimates are planning judgments, not deadlines. | `4c77e478dc5691a86563a904d9af7197e5630461` |
| 3. Architecture | complete | [Three scored options, existing selection, rationale and failure modes](architecture.md); normative [shared/native boundary](../model-independent-session-architecture.md#linux-and-macos-execution-boundary) and [ownership/data flow](../model-independent-session-architecture.md#ownership-and-data-flow). | None for the selected diagnostic architecture; unbuilt enforcement mechanisms retain explicit decision points. | `4c77e478dc5691a86563a904d9af7197e5630461` |
| 4. Technology selection | complete | [Scored runtime/storage candidates, stack, compatibility and pins](technology-selection.md); [package](../../pyproject.toml), [production constraints](../../constraints.txt), and [test-image digest](../../Dockerfile.tests). | None for diagnostic work. Release platform/toolchain qualification and future execution/provider choices remain scheduled delivery work. | `4c77e478dc5691a86563a904d9af7197e5630461` |
| 5. Harness | complete | [Layout, logging, commands and measured verification](harness.md); [package/check configuration](../../pyproject.toml), [CI](../../.github/workflows/tests.yml), [README](../../README.md), [.env.example](../../.env.example). The [F4 cleanup preview verification](../artifacts/changes/workspace-cleanup-preview.md#verification) passes constrained installations, dependency checks, lint, typecheck (22 modules), all 345 Linux tests and the demo; 304 native Mac tests pass and 41 Linux-only cases skip. Twenty-four new cases cover retained data, hidden/ignored changes, identity and reference blockers, ownership uncertainty, read-only access and observation races. Canonical/runtime formats remain 2/7; all 59 source/test/schema/config files match the tested Linux image, and installed package bytes match its source. | No harness setup gap. Guarded cleanup apply, native Xcode execution, release qualification and hosted CI are not claimed. | `4c77e478dc5691a86563a904d9af7197e5630461` |
| 6. Orchestration plan | complete | [Sequential waves, dependencies, shared-file ownership and parallelism limit](orchestration-plan.md). | None. Default one implementation writer; future parallel work requires explicit isolation and serialized integration. | `4c77e478dc5691a86563a904d9af7197e5630461` |

The read-only Level 7 inspection passed at this assessment. Its next
setup action is `l7 onboard --apply`, followed by provider probing and memory
setup, then brief, implementation, verification, review, integration, and release
boundaries. Onboarding has not been requested/applied. No repository team policy
exists; this work uses solo assurance and truthful self-review. Optional tool
setup is distinct from this repository's product foundation.
