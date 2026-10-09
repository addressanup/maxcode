# Product foundation

Assessed 9 October 2026 against the six `l7-greenfield` completion criteria.
This is the single foundation status record. The product's delivery milestone
named **Foundation** is separate: finishing these planning and harness steps
does not establish a complete coding runtime or authorize model execution.

F1's process ownership is implemented in the
[fixed-counter](../artifacts/changes/fixed-counter-broker.md),
[Git preparation](../artifacts/changes/workspace-git-broker.md) and
[Linux descendant](../artifacts/changes/descendant-lease-fencing.md) slices.
The [fork ownership repair](../artifacts/changes/fork-lock-ownership.md) also
preserves live run/service locks across inherited child-context cleanup.
All six rows were reassessed complete at the commit below. Complete F1
owner-loss/recovery qualification remains in the
[ordered product backlog](../cli-coding-harness.md#remaining-foundation-backlog).
Complete means the
cited evidence satisfies the criterion, not that the product feature is built.

| Step | Status | Evidence for met criteria | Remaining gaps | Commit assessed complete |
|---|---|---|---|---|
| 1. Requirements | complete | [Problem and users](../cli-coding-harness.md#product-problem-and-users); [first-release scope and constraints](../cli-coding-harness.md#first-release-boundary); numbered functional/non-functional requirements A–Z and [release tests](../cli-coding-harness.md#release-acceptance-tests); [success measures](../cli-coding-harness.md#success-measures-and-evidence); [risks and decision deadlines](../cli-coding-harness.md#risks-and-decisions-by-dependency). | None for the defined scope. Pilot cohort/threshold and execution-profile qualification remain explicit delivery decisions, not observed success. | `bddaa2ef2390ed47268e1c9e0a0af71a3d459892` |
| 2. Feature backlog | complete | [Prioritized backlog](feature-backlog.md) records P0/P1/P2, dependencies, effort and acceptance for every feature group; preserves [delivery order](../cli-coding-harness.md#delivery-sequence-and-open-decisions) and F0–F6. | None; estimates are planning judgments, not deadlines. | `bddaa2ef2390ed47268e1c9e0a0af71a3d459892` |
| 3. Architecture | complete | [Three scored options, existing selection, rationale and failure modes](architecture.md); normative [shared/native boundary](../model-independent-session-architecture.md#linux-and-macos-execution-boundary) and [ownership/data flow](../model-independent-session-architecture.md#ownership-and-data-flow). | None for the selected diagnostic architecture; unbuilt enforcement mechanisms retain explicit decision points. | `bddaa2ef2390ed47268e1c9e0a0af71a3d459892` |
| 4. Technology selection | complete | [Scored runtime/storage candidates, stack, compatibility and pins](technology-selection.md); [package](../../pyproject.toml), [production constraints](../../constraints.txt), and [test-image digest](../../Dockerfile.tests). | None for diagnostic work. Release platform/toolchain qualification and future execution/provider choices remain scheduled delivery work. | `bddaa2ef2390ed47268e1c9e0a0af71a3d459892` |
| 5. Harness | complete | [Layout, logging, commands and measured verification](harness.md); [package/check configuration](../../pyproject.toml), [CI](../../.github/workflows/tests.yml), [README](../../README.md), [.env.example](../../.env.example). Constrained install, lint, typecheck, 215 tests and demo pass in Linux; 185 native Mac tests pass (including all 26 formerly blocked workspace tests) and 30 Linux-only cases skip. | No harness setup gap. Native Xcode execution, release qualification and hosted CI are not claimed. | `bddaa2ef2390ed47268e1c9e0a0af71a3d459892` |
| 6. Orchestration plan | complete | [Sequential waves, dependencies, shared-file ownership and parallelism limit](orchestration-plan.md). | None. Default one implementation writer; future parallel work requires explicit isolation and serialized integration. | `bddaa2ef2390ed47268e1c9e0a0af71a3d459892` |

The read-only Level 7 inspection passed using Command Line Tools Git. Its next
setup action is `l7 onboard --apply`, followed by provider probing and memory
setup, then brief, implementation, verification, review, integration, and release
boundaries. Onboarding has not been requested/applied. No repository team policy
exists; this work uses solo assurance and truthful self-review. Optional tool
setup is distinct from this repository's product foundation.
