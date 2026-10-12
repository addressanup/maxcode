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
and [guarded apply](../artifacts/changes/workspace-cleanup-apply.md), with
[integration qualification](../artifacts/changes/cleanup-integration-qualification.md)
completing the diagnostic workspace scope. F5's
[mandatory resource-admission contract](../artifacts/changes/resource-admission-contract.md)
now rejects unavailable CPU, memory, disk and process requirements before
submission. The [native limit probes](../artifacts/changes/native-resource-probes.md)
now measure CPU, memory, disk and process-scope mismatches on both diagnostic
profiles. The [per-user service contract and preflight](../artifacts/changes/native-service-preflight.md)
now record the user's logged-in scope and observe native manager prerequisites.
Native enforcement, release platform choices and installed-service integration
and qualification remain next.
Test-only [launchd lifecycle probes](../artifacts/changes/native-launchd-probes.md)
now qualify separate fixed jobs on the recorded native Mac profile with
explicit opt-in. Actual runtime integration and Linux user-manager qualification
remain pending.
On 11 October 2026 the planning-only
[harness-design evidence update](../artifacts/changes/harness-design-evidence.md)
refined built-in agent requirements and architecture from an external empirical
study. Steps 1 and 3 remain complete; no Foundation build, code, schema or
format changed, and F6 still precedes built-in agent work. The user then chose
to start the model-free [agent policy primitives](../artifacts/changes/agent-policy-primitives.md)
early. They add no execution, inference or authority path; integration waits
for F6. The planning-only [model evaluation plan](../artifacts/changes/model-evaluation-plan.md)
records the user's first two model profiles, GPT-6.1 Sol and Claude Haiku 5.5,
and the method and budget for choosing their harness settings. The
[provider sign-in decision](../artifacts/changes/provider-sign-in.md) requires
API keys and ChatGPT plan sign-in and selects Claude Code as the external
adapter for Claude plans. The F5
[platform decision](../artifacts/changes/release-platform-decision.md) selects
release targets, sandboxes and limit mechanisms; F5 remains open. The
[native Mac evaluation tasks](../artifacts/changes/macos-native-eval-tasks.md)
add the plan's 20 graded Swift and Xcode tasks; no agent runs them yet. The
planning-only [credential design](../artifacts/changes/credential-storage-design.md)
proposes how A1 stores keys and ChatGPT sign-in. The first F5 build lets the
Linux queue service start supervisors as
[systemd user units](../artifacts/changes/systemd-supervisor-units.md); the
second enforces [memory and process limits](../artifacts/changes/linux-resource-limits.md)
for the counter fixture on Linux, and the third adds a
[CPU-time budget](../artifacts/changes/linux-cpu-limit.md). On macOS, the
queue service can start supervisors as
[launchd jobs](../artifacts/changes/launchd-supervisor-jobs.md), and on both
platforms it [installs](../artifacts/changes/service-install.md) as a per-user
service. The [sandbox slice](../artifacts/changes/sandbox-backends.md) wraps a
command in Seatbelt on macOS or bubblewrap on Linux, and `run --sandbox`
fences diagnostic fixture execution with it; model-directed execution does
not use it yet. F5 remains open.
Complete means the
cited evidence satisfies the criterion, not that the product feature is built.

| Step | Status | Evidence for met criteria | Remaining gaps | Commit assessed complete |
|---|---|---|---|---|
| 1. Requirements | complete | [Problem and users](../cli-coding-harness.md#product-problem-and-users); [first-release scope and constraints](../cli-coding-harness.md#first-release-boundary); [selected first-service lifetime](../cli-coding-harness.md#j-jobs-and-scheduling); numbered functional/non-functional requirements A–Z and [release tests](../cli-coding-harness.md#release-acceptance-tests); [success measures](../cli-coding-harness.md#success-measures-and-evidence); [risks and decision deadlines](../cli-coding-harness.md#risks-and-decisions-by-dependency). | None for the defined scope. Pilot cohort/threshold and execution-profile qualification remain explicit delivery decisions, not observed success. | `dd340239c770ea510e696544e034bc95c4627c5c` |
| 2. Feature backlog | complete | [Prioritized backlog](feature-backlog.md) records P0/P1/P2, dependencies, effort and acceptance for every feature group; preserves [delivery order](../cli-coding-harness.md#delivery-sequence-and-open-decisions) and F0–F6. | None; estimates are planning judgments, not deadlines. | `dd340239c770ea510e696544e034bc95c4627c5c` |
| 3. Architecture | complete | [Three scored options, existing selection, rationale and failure modes](architecture.md); normative [shared/native boundary](../model-independent-session-architecture.md#linux-and-macos-execution-boundary) and [ownership/data flow](../model-independent-session-architecture.md#ownership-and-data-flow). | None for the selected diagnostic architecture; unbuilt enforcement mechanisms retain explicit decision points. | `dd340239c770ea510e696544e034bc95c4627c5c` |
| 4. Technology selection | complete | [Scored runtime/storage candidates, stack, compatibility and pins](technology-selection.md); [package](../../pyproject.toml), [production constraints](../../constraints.txt), and [test-image digest](../../Dockerfile.tests). | None for diagnostic work. Release platform/toolchain qualification and future execution/provider choices remain scheduled delivery work. | `dd340239c770ea510e696544e034bc95c4627c5c` |
| 5. Harness | complete | [Layout, logging, commands and measured verification](harness.md); [package/check configuration](../../pyproject.toml), [CI](../../.github/workflows/tests.yml), [README](../../README.md), [.env.example](../../.env.example). The [queue service installation verification](../artifacts/changes/service-install.md#verification-and-self-review) passes the final native Mac suite (506 pass, 74 expected skips), the 7 native launchd tests, the full Debian Linux suite (550 pass, 30 skips) and 151 systemd, limit, queue, install and launchd tests on Ubuntu 24.04 and 26.04 containers, plus lint, typecheck (36 modules) and the demo. All 222 source/test/schema/config/task files match each Linux image; all 39 installed package files match its source. Production formats remain 2/8. | No harness setup gap. Full Linux regression qualification is unresolved: earlier full runs failed in existing scope cases and one stalled in an owner-loss test. The two passing full runs for the agent primitives do not establish timing reliability. Native runtime integration, Linux user-manager evidence, resource enforcement, external writer isolation, unknown-effect recovery, native Xcode, release qualification and hosted CI remain open. | `dd340239c770ea510e696544e034bc95c4627c5c` |
| 6. Orchestration plan | complete | [Sequential waves, dependencies, shared-file ownership and parallelism limit](orchestration-plan.md). | None. Default one implementation writer; future parallel work requires explicit isolation and serialized integration. | `dd340239c770ea510e696544e034bc95c4627c5c` |

The read-only Level 7 inspection passed at this assessment. Its next
setup action is `l7 onboard --apply`, followed by provider probing and memory
setup, then brief, implementation, verification, review, integration, and release
boundaries. Onboarding has not been requested/applied. No repository team policy
exists; this work uses solo assurance and truthful self-review. Optional tool
setup is distinct from this repository's product foundation.
