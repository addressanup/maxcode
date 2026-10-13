# Prioritized feature backlog

This supplements the existing [ordered Foundation backlog](../cli-coding-harness.md#remaining-foundation-backlog)
and [delivery stages](../cli-coding-harness.md#delivery-sequence-and-open-decisions).
It retains their scope and dependencies. Requirement IDs and AT tests in the
[specification](../cli-coding-harness.md) remain authoritative.

P0 is the blocking deterministic runtime work; P1 is subsequent required
first-release work and the pilot; P2 is explicitly deferred product scope.
P1 does not waive a first-release requirement. Effort is a planning estimate for
one developer with agent assistance, not a deadline: S = 1–3 days, M = 4–10 days,
L = 2–4 weeks, XL = more than 4 weeks and must be split before implementation.
Platform feasibility can change these estimates.

| ID / priority | Feature and status | Dependencies | Effort | Acceptance criteria |
|---|---|---|---|---|
| F0 / P0 | Planning and development harness; existing dual-platform decision retained. | Requirements and existing diagnostic implementation. | M | All six foundation steps have current evidence; Linux and native macOS remain required; no unsupported execution claim. |
| F1 / P0 | Complete for the declared diagnostic scope: [fixed-counter slice](../artifacts/changes/fixed-counter-broker.md), [Git preparation ownership](../artifacts/changes/workspace-git-broker.md), [Linux descendant lease fencing](../artifacts/changes/descendant-lease-fencing.md), and [owner-loss qualification](../artifacts/changes/owner-loss-qualification.md). | F0 and existing process records/queue admission. | L; first slice M | Bind stable resource/operation identity, owner generation, and a real process handle; reject stale ownership; retain uncertainty after owner loss; release capacity only on sufficient declared-scope evidence. Test relevant AT-09/10/26 cases; no arbitrary commands. |
| F2 / P0 | Complete for the single-run diagnostic scope: [new diagnostic session checkpoints](../artifacts/changes/diagnostic-session-checkpoints.md) bind new runs and task events atomically; [execution projections](../artifacts/changes/diagnostic-resource-projection.md) expose their recorded operation/resource evidence. [Explicit legacy binding](../artifacts/changes/legacy-session-binding.md) starts checkpoints at a new event without rewriting history. [Integration qualification](../artifacts/changes/session-integration-qualification.md) covers reconnect, service restart and new/legacy owner-loss boundaries. | F1 ownership contract. | L | One run/session pair and active authoritative writer; consistent task-event/version references; duplicate and crash tests reject split identity. Cover Foundation portions of AT-02/03/23. |
| F3 / P0 | Complete for the fixed diagnostic fixture: [platform contract](../artifacts/changes/pty-platform-contract.md), [durable PTY/input/replay](../artifacts/changes/durable-pty.md), and [integration qualification](../artifacts/changes/pty-integration-qualification.md). | F1, F2; retain independent run owners and foreground dispatch on the selected diagnostic profiles. | L | Detach preserves terminal ownership; input provenance and output gaps are explicit; cancellation confirms the declared scope or records uncertainty. Cover AT-01/02/10/19. |
| F4 / P0 | Complete for diagnostic workspaces: [read-only cleanup preview](../artifacts/changes/workspace-cleanup-preview.md), [guarded apply](../artifacts/changes/workspace-cleanup-apply.md) and [integration qualification](../artifacts/changes/cleanup-integration-qualification.md). | Existing worktrees; F1 resource evidence before apply. | L; preview S | Preview deletes nothing; apply rejects stale plans, dirty/untracked changes, retained references, and active/uncertain owners; retries preserve one outcome. Cover AT-29 without damaging the originating checkout. |
| F5 / P0 | Native Linux/macOS service lifecycle and enforceable resource admission. [Mandatory resource requests](../artifacts/changes/resource-admission-contract.md) now reject unavailable controls before submission. [Native limit probes](../artifacts/changes/native-resource-probes.md) now establish why inherited POSIX controls cannot supply those whole-run guarantees. The [per-user service contract and preflight](../artifacts/changes/native-service-preflight.md) record the selected logged-in scope and observe manager prerequisites. The [platform decision](../artifacts/changes/release-platform-decision.md) selects release targets, sandboxes and limit mechanisms. The queue service can start supervisors as [systemd user units](../artifacts/changes/systemd-supervisor-units.md) on Linux and [launchd jobs](../artifacts/changes/launchd-supervisor-jobs.md) on macOS. On Linux, the counter fixture runs inside verified [memory and process limits](../artifacts/changes/linux-resource-limits.md) and a [CPU-time budget](../artifacts/changes/linux-cpu-limit.md) that survives owner loss. The dispatcher [installs](../artifacts/changes/service-install.md) as a per-user service on both, and [same-user sandboxes](../artifacts/changes/sandbox-backends.md) fence in a command on both kernels and `run --sandbox` now wires them into diagnostic fixture execution, and [disk limits](../artifacts/changes/linux-disk-limit.md) cap a workless run's writable filesystem on Linux. macOS resource limits, workspace-covering disk bounds, sandbox wiring into agent execution and qualification remain open. | F0 architecture and the platform decision; the [systemd test image](../../Dockerfile.systemd-tests) supplies development evidence, not Ubuntu host qualification. | XL | Queues survive service restart; intended live owners survive; unknown owners are not replaced; unavailable mandatory controls reject admission. Platform evidence covers AT-03/04/09/11. |
| F6 / P0 | Complete deterministic Foundation qualification. | F1–F5 and the six selected platform profiles. | L | Run disconnect/replay, concurrency, launch/commit fault, retry, owner-loss, descendant cancellation, and cleanup matrix on both targets. All Foundation exit obligations pass before built-in agents. |
| A1 / P1 | Provider adapters, canonical projections, inference admission, API-key and ChatGPT plan credentials, and profiles with evaluated harness configurations. | F6; the [model evaluation plan](../artifacts/changes/model-evaluation-plan.md) selects GPT-6.1 Sol and Claude Haiku 5.5, their APIs, counting methods and evaluation task set; the [sign-in rules](../artifacts/changes/provider-sign-in.md) cover keys and ChatGPT plan sign-in, and the [credential design](../artifacts/changes/credential-storage-design.md) defines their storage, with user-confirmed defaults, and [credential stores](../artifacts/changes/credential-stores.md) now implement profiles, all three stores and `auth status|add-key|logout`, and [provider adapters](../artifacts/changes/provider-adapters.md) pin the two model profiles with request rendering, normalized results and a doctor probe. [ChatGPT plan sign-in](../artifacts/changes/chatgpt-plan-sign-in.md) adds `auth login chatgpt`, token validation, locked refresh and revocation-aware logout. [Inference admission](../artifacts/changes/inference-admission.md) counts with the profile's counting endpoint and refuses over-window before any billed call, then binds each result to a runtime invocation ID and epoch; `harness infer` exercises it. [Session-owned inference](../artifacts/changes/session-inference.md) rebuilds each request from canonical state, commits turns under the version/epoch fence, records proposals and binds provider continuations to `provider_extensions`, and its `drive`/`record_tool_result` pair is the resumable turn loop with pause/limit outcomes and legal result commits. [Agent runs](../artifacts/changes/agent-runs.md) wire all of it into owned execution: `harness run --fixture agent` submits a session-driven run whose supervisor creates the session, drives admitted turns, mirrors output and settles an honest verdict. | XL | Reconstruct requests from local state; test priority mapping, malformed/stale proposals, tool pairing and prompt budgets. Each profile pins its evaluated action interface, plan setting and context thresholds; out-of-interface or invalid proposals return recoverable errors. Keys and plan tokens stay in the OS credential store or the documented protected file store. Cover AT-08/16/23/24/28. |
| A2 / P1 | Policy-controlled tools, approvals/revocation and budgets. The model-free [repeated-proposal primitive](../artifacts/changes/agent-policy-primitives.md) started early; the gate slices land in [agent runs](../artifacts/changes/agent-runs.md): `policy` pinned as a session resource, fail-closed denials as observations, `requires_approval` parking with a bounded wait, durable `approve`/`deny`/`revoke` decisions the waiting run consumes (revocation legal only on unconsumed grants), `read_file` dispatch, the repeated-failure stop and `harness resume` — a settled run whose reason is resumable requeues onto its committed session so late decisions are consumed by a new attempt — plus durable `resource-budget` records whose operation and byte limits deny over-limit proposals before authorization, and a `write_file` executor landing atomic writes inside `write_root`, plus a `run_command` executor that runs declared argv prefixes only inside the OS sandbox (never unsandboxed) with a minimal environment, hidden credentials, write confinement, default network denial, timeouts and bounded output, and `approval_expiry_seconds` so a stale grant denies before authorizing, plus `budget.max_tokens` stopping the drive loop before the next billed call. Scope/identity binding, process/PTY executors, workspace binding and sandbox attachment for file tools remain. | F6, A1, enforcing identity/profile decisions. | XL | Every controlled operation crosses the runtime gate; missing/revoked authority, unsafe paths, network/credential exposure and exhausted budgets fail closed. Tool failures and denials return as observations; repeated identical failing proposals stop with a distinct reason before the step limit. Plan usage limits pause or fail without metered fallback. Cover AT-05/06/08/11/12/16/19. |
| A3 / P1 | Atomic model switching, staged context management (elision, then validated distillation) and the working plan. Model-free [context-selection and plan primitives](../artifacts/changes/agent-policy-primitives.md) started early. | A1, A2, F1/F2 resource/session continuity. | XL | Stable run/session identity; exactly one admitted epoch; phase failures resolve without replaying unknown effects; summaries cannot change authority and actual requests fit budgets. Elision precedes distillation and never touches protected records; the working plan survives switches without authority. Cover AT-25–28. |
| A4 / P1 | Candidate-bound checks, acceptance, artifacts and export. | A2 and candidate-capture/retention decisions. | XL | Missing/stale checks cannot complete a task; accepted exports bind the checked candidate; races invalidate acceptance; retained outputs survive cleanup. Cover AT-07/15/17/20/21/29. |
| E1 / P1 | [Claude Code](../artifacts/changes/provider-sign-in.md) external-agent adapter on both platforms, using the user's own Claude sign-in. | F6 and applicable policy/lifecycle controls; pin Claude Code's version and launch mode; accept Anthropic's Commercial Terms before distributing it. | XL | Effective capability report and all applicable lifecycle/compatibility tests pass on Linux/macOS; external credentials/licenses are disclosed; maxcode never reads Claude Code's credentials. Cover AT-01–14/16/19/22 as applicable. |
| D1 / P1 | Installation, diagnostics, signed updates, migrations and removal. | F6, A1–A4, E1; decide signing, package architectures, backup and retention. | XL | Integrity/signature checks, migration rollback and ownership-preserving updates pass; removal preserves user work. Native Xcode diagnostic fixture passes. Cover AT-13/18/21/22. |
| V1 / P1 | Pilot and measured product validation. | Required lifecycle implemented; select cohort, comparison, observation period and pass threshold before recruitment. | L plus observation period | Record matched-workflow resume time, reconstruction steps, restarts, accepted outcomes, repeat use, setup burden and failures. Assess against the preselected threshold; publish no invented benefit. |
| R1 / P2 | Remote/mobile/desktop clients and hosted execution. | Stable local interface, release evidence, separate authentication/threat-model/product decision. | XL | Future brief defines authorized remote reconnect and ownership behavior, then tests it; no first-release dependency. |
| R2 / P2 | Dependency scheduling, teams and cross-agent handoff. | Stable local lifecycle; explicit coordination/ownership design. | XL | Future brief tests conflict prevention, resource limits and provenance-preserving handoff against the proposed coordination benefit. |
| R3 / P2 | Public extensions and commercial distribution tiers. | Stable adapter contracts; explicit security, packaging and product decisions. | XL | Future brief defines extension trust/compatibility and distribution obligations before code or public promises. |

F2's [integration qualification](../artifacts/changes/session-integration-qualification.md)
closes the declared single-run diagnostic boundary across new-run, projection
and legacy-binding paths. F3's
[platform/service contract](../artifacts/changes/pty-platform-contract.md) now
has native mechanism evidence. The
[durable PTY slice](../artifacts/changes/durable-pty.md) implements terminal
ownership, bounded user input and replay. Its
[integration qualification](../artifacts/changes/pty-integration-qualification.md)
closes F3 for the fixed diagnostic fixture; F4's [read-only cleanup preview](../artifacts/changes/workspace-cleanup-preview.md)
and [guarded apply](../artifacts/changes/workspace-cleanup-apply.md) are
[integration-qualified for diagnostic workspaces](../artifacts/changes/cleanup-integration-qualification.md).
F5's [mandatory resource-admission contract](../artifacts/changes/resource-admission-contract.md)
now rejects unavailable controls before task creation or dispatch. The
[native limit probes](../artifacts/changes/native-resource-probes.md) add measured
platform differences and scope mismatches. The
[per-user service contract and preflight](../artifacts/changes/native-service-preflight.md)
now record the selected logged-in scope and observe manager prerequisites.
Native enforcement, release platform choices and installed-service integration
and qualification remain next. Test-only [launchd lifecycle probes](../artifacts/changes/native-launchd-probes.md)
qualify separate fixed jobs on the recorded Mac profile; Linux user-manager
evidence and actual runtime integration remain pending. The
[legacy binding](../artifacts/changes/legacy-session-binding.md) preserves old
events and receipts, starts canonical history at its binding event, and retains
owner/resource uncertainty. The read-only
[diagnostic projection](../artifacts/changes/diagnostic-resource-projection.md)
preserves original operation/resource evidence without reconstructing full
arguments or live handles. The first
[session checkpoint slice](../artifacts/changes/diagnostic-session-checkpoints.md)
binds new runs and task events while reserving runtime write authority. These
qualified diagnostic capabilities do not add model execution. Sequential diagnostic runs remain
unsupported. F1's
[qualification matrix](../artifacts/changes/owner-loss-qualification.md) closes
the ownership contract for the fixed counter, Git roots and adopted Linux
descendants. The [fork](../artifacts/changes/fork-lock-ownership.md) and
[supervisor interruption](../artifacts/changes/supervisor-interruption-fencing.md)
repairs preserve live authority and reject stale writes. All declared handles
remain nonrecoverable after owner loss; uncertain runs retain capacity.
This completion does not supply a force-release protocol, general
file/API resources, native enforcement, or the complete Foundation gate.

The [harness-design evidence](../artifacts/changes/harness-design-evidence.md)
refines A1–A3 acceptance from an external empirical study. It adds no
Foundation work and does not move the F6 gate ahead of built-in agent stages.
On 11 October 2026 the user chose to start the model-free A2/A3
[policy primitives](../artifacts/changes/agent-policy-primitives.md) early. They
admit no inference or tool execution; their integration still waits for F6.

Refine one bounded slice at a time; later rows need their own briefs and decision evidence. Existing
persistence, diagnostic supervision, Git workspaces, process records, Linux
subreaper support and queue admission are baseline capabilities, not unfinished
features being rescheduled here.
