# CLI Coding Harness Specification

The product is a local-first CLI coding harness. It combines a terminal interface, a built-in coding agent, and a persistent runtime for external agents. A user starts work through `harness`, disconnects, and later returns to the same task record while execution remains owned by the runtime.

Tasks belong to the runtime, not to an open client. Continued execution requires an operational host and supervisor. Host shutdown, suspension, and loss of execution ownership are separate conditions.

**Draft revision 0.10 · 11 October 2026.** This specification describes proposed behavior. Revision 0.10 records the first release's [platform targets, sandboxes, and resource-limit mechanisms](artifacts/changes/release-platform-decision.md). Revision 0.9 added [bring-your-own-key and subscription-plan sign-in rules](artifacts/changes/provider-sign-in.md) and selected Claude Code as the external-agent adapter. Revision 0.8 applied [external harness-design evidence](artifacts/changes/harness-design-evidence.md) to the built-in agent's context management, working plan, loop controls, and per-model harness configuration. Revision 0.7 recorded the user's logged-in scope for the first installed service. Revision 0.6 made Linux and macOS first-release runtime targets and added the greenfield readiness checkpoint. It supersedes the release scope in the [earlier workspace specification](persistent-agent-workspace.md). A [session persistence foundation](../README.md) is implemented separately. This document does not claim an implemented task lifecycle, passing release tests, adapter feasibility, or formal verification.

## Product problem and users

The initial user is an independent developer or small engineering team working
on existing Git projects. The product hypothesis is that moving among terminals,
agents, repositories, and review tools makes users reconstruct what a task was
doing, who owns its execution, and whether its result is ready to use. This
framing carries forward the earlier product concept; demand remains unvalidated.

Maxcode should let that user start a bounded coding task, leave the CLI, return
to the same owned work and recorded decisions, review a checked candidate, and
export the accepted result. The runtime owns continuity while the host remains
operational. Built-in model replacement preserves the task's recorded state and
resources under the architecture contract. The first-release journey below
defines the product scope; a diagnostic counter is an engineering milestone.

## Language and requirement rules

This document uses a project-specific controlled-English convention. It does not claim CTE certification or conformance to an external requirements-language standard.

- **Must** and **must not** identify required behavior and prohibitions.
- **Should** identifies recommended behavior.
- **May** identifies an optional feature.
- These meanings also apply to lowercase words within normative text. Possibility uses **can** or **could**, rather than **may**.
- Numbered requirements, definitions, paragraphs labeled **Contract (IDs)**, and the command/state/candidate/persistence/model-architecture/release-test contracts are normative for the first release. Contract prose and tables elaborate their named requirement IDs; they are binding even when an individual sentence has no requirement number.
- Examples, citations, rationale, implementation status, and proposed implementation mechanisms are informative. **Later** paragraphs describe roadmap scope and do not create first-release obligations.
- Unsupported capabilities are explicitly disclosed under H2, I1, V2, and Z1. Declaring a required first-release capability unsupported does not satisfy its requirement.

The contracts below identify the requirements they elaborate. The linked session architecture is part of the named model-architecture contract. Architectural mechanisms remain open where the required observable behavior does not select a stack. References to proposed or draft behavior distinguish requirements from implementation evidence; they do not make normative release gates optional.

## First release boundary

The first release provides one complete task lifecycle on both Linux and macOS:

1. Install and diagnose the harness.
2. Configure a Git project, agent, model connection, execution policy, and completion conditions.
3. Create a separate workspace and start an owned execution.
4. Follow output, disconnect, reconnect, supply instructions, and resolve approvals.
5. Inspect a diff and independent check results for an identified candidate.
6. Accept the result or request another execution attempt.
7. Export the result and retain or clean up the workspace.

The release includes the CLI, persistent local runtime, built-in agent, one tested external-agent adapter, controlled file and command operations, an enforceable declared network policy, task budgets, signed updates, and safe removal. The built-in harness also includes runtime-owned model-independent session state, explicit model switching, staged automatic context management with distillation, and a working plan under the [session architecture contract](model-independent-session-architecture.md).

Desktop applications, remote and mobile clients, dependency scheduling, agent teams, public extension distribution, hosted execution, and commercial package tiers are later work. A versioned runtime interface supports future clients without requiring those clients to ship now.

**Contract (H1, I1, Z1):** Linux and macOS are first-release runtime targets. The supported Linux distribution/kernel range, macOS versions, CPU architectures, execution/isolation mechanisms, and external adapter must be selected and tested before release. On 11 October 2026 the user selected macOS 26 and 27 on Apple silicon, Ubuntu 24.04 and 26.04 LTS on x86_64 and arm64, same-user OS sandboxes, and the [resource-limit mechanisms](artifacts/changes/release-platform-decision.md); each still requires native evidence. Each platform must satisfy the required task lifecycle with evidence for its declared profile. Platform implementations can differ, but declaring a required control unsupported does not satisfy the release contract. Linux process, filesystem, isolation, and durability evidence cannot substitute for macOS evidence, or vice versa. The user selected Claude Code as that adapter on 11 October 2026, because Anthropic permits Claude subscription sign-in only in its own applications; its version and launch mode remain to be pinned. The release commits to one tested adapter on both platforms.

**Contract (B2, H1, I1, Z1):** macOS execution must support installed native Mac
developer tools, including Xcode, without requiring Docker or a Linux VM. A
Linux guest on a Mac does not satisfy that native-tool requirement. The macOS
profile must enforce its declared controls while running those tools; missing
dependencies or mandatory controls must be diagnosed explicitly. Required Xcode
and SDK versions are part of the tested profile, not bundled or assumed available.

## Defined terms

| Term | Meaning |
|---|---|
| Task | A stable work record containing an objective, completion contract, workspace, runs, and results. |
| Run | One execution attempt by one agent for exactly one task. |
| Run session | Canonical state identified by `session_id` for exactly one run and task; run and run session are one-to-one. It survives client reconnection and in-run model replacement. |
| Client connection | One attachment of a client to the runtime. It does not own the run session. |
| Terminal session | A supervisor-owned PTY/process resource with its own ID, separate from `session_id`. |
| API session / native agent session | A protocol resource or external-agent continuation identity, respectively; neither is the canonical run session. |
| Workspace | The task's mutable project files and declared execution environment. |
| Runtime | The service that owns task records, control operations, and execution coordination. |
| Supervisor | The component that owns processes, PTYs, launch identity, and termination. |
| Client | An interface that connects to the runtime; the CLI is the first client. |
| Agent adapter | A versioned connection to an external agent's native execution cycle. |
| Model adapter | An inbound/outbound boundary translating canonical projections and responses for a model profile. |
| Checkpoint | Identified recoverable data with declared recovery limits. |
| Task artifact | An output manifest with producing task, applicable run/operation, creation time, and content references; unqualified artifact in O1/O2 means this output. |
| Content blob | Immutable bytes identified by ID, digest, media type, and length. The store's v1 `Artifact` API and `artifactRef` schema use this lower-level meaning. A blob alone is not an O1 output manifest. |
| Operation | An identified requested action. Tool operations belong to the execution ledger; control operations such as start, cancel, approval changes, and model switches have separate lifecycles. |
| Task-control event | An authoritative task change ordered by `(task_id, sequence)`, with a stable event ID. Conversation source sequences reference this stream. |
| Store event | A per-run-session snapshot mutation receipt, ordered by `(session_id, sequence)`. It is not a task-control event or a PTY output offset. |
| Candidate revision | An immutable source snapshot used for verification and review. |
| Completion contract | Versioned required checks, expected outcomes, and review conditions. |
| Policy | An externally enforced rule controlling an operation within its declared boundary. |
| Approval | Authorization bound to a particular operation, identity, scope, and expiry. |
| Acceptance | A recorded user decision about the exact candidate and verification evidence. |
| Session state manager | The runtime's single authoritative interface to local canonical run-session state. |
| Model profile | A versioned provider, model, message-format, tokenizer or counting-method, capability, and harness-configuration contract. |
| Execution profile | The enforced filesystem, process, credential, and network boundary of a run. It is distinct from its model profile. |
| Model epoch | An inference generation scoped to a run/session pair. A different run can reuse the number; responses bind run, session, invocation, and epoch together. |
| Model switch | A control operation replacing a built-in run's model profile. `swap`/`swap_id` and the command `swap-model` name the same operation. |
| Distilled context | A derived, source-linked working summary; it does not replace authoritative records or transfer hidden model reasoning. |
| Elision | Deterministic replacement of a completed tool-result body in a model projection with a source-linked stub; stored records are unchanged. |
| Working plan | A model-proposed list of task steps that the runtime stores and projects into each request; it carries no authority. |
| Harness configuration | A model profile's evaluated action interface, working-plan setting, and context-policy thresholds. |

## A Architecture and ownership

- **A1** — The product must separate client lifetime, runtime records, agent execution, and execution-environment ownership. Closing or crashing a client must not terminate owned execution by default. An explicit stop-on-disconnect option must bind its controlling client connection and selected run in the run's control record.
- **A2** — The runtime must own stable task and run IDs, state changes, operation IDs, approval records, and a versioned client interface. Components must report their versions and effective capabilities.
- **A3** — Local operation must work without a product-vendor cloud account. A configured model provider or external agent can have its own authentication requirements, which setup must disclose.
- **A4** — The built-in harness must treat every LLM invocation as an ephemeral inference operation whose required state is supplied by the runtime. A centralized local session state manager must own run-session continuity independently of models, provider-side conversation storage, caches, and client lifetime.

## B Bootstrap and onboarding

- **B1** — Installation must provide `harness`. `harness init` must configure the project without replacing existing files or silently changing shell configuration. A conflicting configuration must produce an actionable conflict.
- **B2** — `harness doctor` must report dependency, runtime, permission, credential-availability, platform, and isolation checks without revealing secret values. Model availability probes must identify any network use or billable inference before making such a request.
- **B3** — Setup must explain requested permissions and select an agent and its available model controls. It must provide a test task that verifies operation without modifying project files.

## C Command interface

- **C1** — The CLI must implement the first-release command contract below, with interactive and non-interactive modes, help, examples, and documented exit codes.
- **C2** — Machine output must use a versioned JSON schema. Human progress and diagnostics must not corrupt JSON output. Streaming JSON must use a documented record format.
- **C3** — Non-interactive commands must never wait for terminal input. Waiting for task progress must have a finite client deadline; pending decisions and timeouts must have distinct results that do not silently cancel the task.

## D Durable task records

- **D1** — A task must record its objective, workspace, run history, agent and available model identity, effective configuration, policy, completion contract, approvals, and result history independently of the client.
- **D2** — Authoritative state changes and their control events must commit before a successful durable acknowledgment. The release must declare and test the supported crash-durability class and detect incomplete operations after restart.
- **D3** — Checkpoints must identify their contents, producing agent and version, and supported recovery. They must not imply reversal of external effects, transfer of hidden reasoning, or guaranteed agent resume.
- **D4** — Canonical run-session snapshots must use a versioned schema that separates instructions, conversation records, and structural application metadata. Updates must use transactional state versions and preserve record identity, provenance, and authority boundaries.
- **D5** — Tool-state serialization must preserve all declared durable operation fields and referenced bytes losslessly under versioned codecs. Live handles and API sessions must remain owned by a runtime resource broker and be represented by stable references with explicit recovery contracts; serializing a descriptor must not be reported as serializing the live resource itself.

The storage choice alone does not establish durability. For example, SQLite documents different durability behavior for application crashes and power loss under different journal and synchronization settings. The selected configuration needs evidence for its declared failure class. [SQLite synchronization documentation](https://sqlite.org/pragma.html#pragma_synchronous).

## E Execution mechanics

- **E1** — The built-in agent must execute a bounded instruction, action-selection, policy-check, execution, observation, and state-update cycle. Each controlled tool call must have a stable operation ID, validated inputs, timeout, and recorded outcome.
- **E2** — The runtime must support cancellation of controlled tool execution, documented bounded retries, and step, tool-call, and execution-time limits. It must not automatically repeat an action whose external outcome is uncertain.
- **E3** — Mutation requests must use idempotency keys bound to identity, operation, scope, and request content. Duplicate submissions must return the same operation; different content must conflict. Durable launch identity and supervisor reconciliation must prevent duplicate executions across a lost launch response.
- **E4** — Model switching must use a durable handover operation, stop admission of outgoing-model actions, checkpoint authoritative state, validate the incoming projection, and atomically advance the model epoch. Obsolete inference responses must not dispatch tools; already admitted tool operations must retain their identity and reconciliation path.

**Contract (E1, E2, L3, U2):** A tool failure, policy denial, invalid
argument set, or proposal for a tool outside the active interface is recorded
and returns to the model as an observation; it does not end the run by itself.
Unknown outcomes still follow R3, and exhausted budgets follow U2. The loop
should detect streaks of identical proposals, meaning the same tool and
canonical argument digest. At profile-pinned thresholds, it should add one
corrective notice per streak. It should end a continuing streak of identical
failing proposals with its own stop reason, distinct from budget exhaustion,
instead of consuming the remaining step budget. Denials do not count as
failures for that rule.

In a controlled study, 66% of a weak model's shell-only Terminal-Bench runs
ended after calls to tools outside its interface. The study's repeated-call
control added a notice at five identical calls and stopped at eight identical
failing calls; it was held fixed, so its effect was not measured
([evidence brief](artifacts/changes/harness-design-evidence.md)).

External agents retain their native execution cycle. Their internal tools are subject only to controls that the adapter and execution environment actually enforce.

## F Files and repository access

- **F1** — Managed file operations must authorize resolved resources, including symlinks and paths outside the workspace, and preserve that authorization binding through the operation. Resolving a path once must not allow a later path substitution to bypass access rules.
- **F2** — The built-in agent must support reading, search, patch creation, and patch application. Edits must bind to the content version read and reject stale content without losing the intervening edit. The implementation must enforce the check and mutation within its declared concurrency boundary.
- **F3** — File tools must enforce exclusions, sensitive-file rules, deletion policy, and defined handling for large and binary files. Unsupported file operations must fail explicitly.

**Contract (F2, H2, I1):** A shell or external agent that writes files directly does not automatically receive managed patch-conflict protection. Its capabilities must disclose that limit; an execution profile requiring that protection must reject an agent that can bypass it.

**Contract (F2, Q2):** A managed edit may append fast, read-only syntax or
lint findings for the changed file to its tool result. The check is a
controlled execution under the run's execution profile and policy. Its
findings are hints for the model, not check evidence, and cannot satisfy or
waive a completion condition.

Linux provides restrictions on path traversal and symlink handling at file-open time. These are candidate building blocks for access enforcement; they do not themselves supply content-version checking for edits. [Linux openat2 documentation](https://man7.org/linux/man-pages/man2/openat2.2.html).

## G Git and change management

- **G1** — The release must support existing Git repositories and assign separate worktrees and task-specific branches or references to parallel coding tasks. It must record the starting commit and the originating checkout's dirty-state metadata.
- **G2** — Existing user changes must remain distinguishable from agent changes. They must not be silently imported, overwritten, stashed, committed, or discarded. Importing dirty source requires an explicit, recorded snapshot selection.
- **G3** — Users must be able to inspect the candidate diff before acceptance. Commit creation, publication, and integration must use separate permissions. Conflicts must preserve both inputs, and worktrees must not be described as a security boundary.

**Contract (G3, Q2):** The first release can export an accepted patch for user-managed integration. Automated commit, publication, and merge commands are optional; if provided, they must check the expected target revision and require new verification when the resulting source tree changes.

Git documents shared references and configuration across linked worktrees. Execution isolation therefore needs controls beyond assigning separate working directories. [Git worktree documentation](https://git-scm.com/docs/git-worktree).

## H Harness and agent adapters

- **H1** — The release must provide a built-in agent and one versioned external-agent adapter tested with a named agent version and launch mode. Updates must not silently inherit previous compatibility evidence.
- **H2** — Adapters must declare effective start, attach, input, native cancellation, approval, resume, event, checkpoint, and usage capabilities, including conditional or unsupported behavior. Missing native cancellation must not remove the supervisor's explicit stop control.
- **H3** — The runtime must distinguish native resume from checkpoint recovery and must not infer successful task completion from terminal text or an agent's success statement. A new agent execution attempt must receive a new run ID.
- **H4** — Model access must pass through explicit outbound request and inbound response adapters. These adapters must validate role mapping, content, tool correlation, capabilities, and versions without granting model output authority over application metadata. External-agent session transfer must not be advertised unless that adapter exposes a tested equivalent boundary.

**Later:** A second external-agent adapter, such as Codex through Codex app-server, which OpenAI documents for ChatGPT plan usage.

## I Isolation and permissions

- **I1** — Each execution profile must state its filesystem, process, credential, and network boundaries. Requested controls that cannot be enforced must fail explicitly; the runtime must not silently fall back to a broader profile.
- **I2** — Permissions must be enforced outside agent prompts. Read, write, execute, network, and external-service rules must use deny-overrides semantics, with unknown permission decisions denied. Approval must not override a hard deny.
- **I3** — Agents must not change their permission policy, grant their own approvals, or write authoritative verification and completion records. Enforcement must protect those authorities from the agent's execution identity.

Host execution, containers, and virtual machines are candidate mechanisms.

**Contract (I1, I2):** The first release needs a tested execution profile on each runtime platform satisfying its claimed controls. An approved shell command's whole execution scope must be described; approval does not imply interception of every child command.

## J Jobs and scheduling

- **J1** — The runtime must persist queued work and enforce admission, concurrency, and declared resource limits. It must admit at most one execution instance per run and one runtime-controlled writer per task workspace.
- **J2** — Background work and resource reservations must have explicit ownership. A new owner must not replace an uncertain existing execution solely because a timeout expired; the old execution must be fenced or confirmed stopped.

**Contract (A1, J1, J2, P3):** The first installed service operates per user while
the OS account remains logged in. Client/terminal closure and dispatcher restart
must preserve active run owners. Full OS account logout survival is outside this
first scope, selected by the user on 10 October 2026. Logout or manager loss must
retain durable records and reconcile uncertain execution without automatic
replay. Native installation and actual lifecycle behavior still require
platform evidence; the [read-only preflight](artifacts/changes/native-service-preflight.md)
does not establish either.

**Later:** Task priorities, dependencies and downstream-failure states, repository and time triggers, and deduplication of repeated triggers. The initial queue does not claim dependency scheduling.

## K Knowledge and context

- **K1** — Context assembly must include the task request, explicitly adopted project guidance, selected files, and authorized records within the model's input limit. Project-guidance adoption must bind the user, task scope, source path, and exact content digest and retain that provenance at user instruction priority. Unadopted project content must remain untrusted. Project content must not acquire system/developer authority or grant execution permissions.
- **K2** — Context compression must preserve unresolved errors, decisions, pending approvals, and references to retained evidence. It must not invent missing history.
- **K3** — Automatic distillation must produce a versioned, source-linked summary of observable work, decisions, constraints, and unresolved issues. It must preserve creation-time fact references and trust labels, retain corresponding sources under the retention contract, and reject or bypass summaries that fail coverage checks. Replacing a summary must create a new summary identity and its own validation record.
- **K4** — Summaries must remain derived data rather than approval, policy, completion, or tool-state authority. Distillation must not claim lossless semantic compression or access to hidden reasoning. A projection using a stale summary must supply the missing task-control-event delta and current exact protected facts from one consistent view, or rebuild/omit the summary before use. Later policy or approval changes must not rewrite historical summary evidence; missing current facts or an unsafe contradiction must block dispatch.

**Contract (K1–K4, M3, M4):** The built-in agent must manage context before
the target window overflows. It must not end a run merely because raw history
exceeds that window while a compliant reduced projection fits. The default
policy applies deterministic elision before distillation, following
[staged context management](model-independent-session-architecture.md#staged-context-management).
Protected instructions, the task request, adopted guidance, required current
facts, pending approvals, active or uncertain operations, and a recent window
of at least two complete model turns are never elided or distilled. Each stub
keeps its operation ID, outcome, and retained-source reference; a failed
result's stub keeps a bounded error excerpt. The projection manifest records
every elided record. A model profile can pin a different tested policy only
with recorded evaluation evidence. If no compliant projection fits, dispatch
is blocked with an explicit reason.

**Later:** Persistent project memory, indexing, and incremental index updates. If memory is introduced, it must remain separate from task history and support user inspection, correction, and deletion. Task history does not silently become cross-task memory. A model-facing tool that retrieves elided records is also later scope; including it needs evaluation evidence that it improves outcomes.

## L Logs and observability

- **L1** — The runtime must produce ordered structured control events and allow users to follow current and retained output. Events must identify task, applicable run or operation, timestamp, sequence, and schema version.
- **L2** — Configured secret values must be redacted from display and default export according to a documented redaction contract, including matches split across output chunks. Access to retained raw output, if any, must be separately controlled. Claims must distinguish known-value filtering from detection of arbitrary or transformed secrets.
- **L3** — Diagnostics must distinguish model, tool, adapter, verification, and runtime failures. Telemetry collection must be documented and disableable without disabling local operation.

**Contract (L2):** The redaction test suite must define the literal values and supported encodings it covers; it cannot establish detection of every possible secret transformation. Excluding or protecting access tokens, passwords, and other secrets follows [OWASP logging guidance](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html#data-to-exclude).

## M Models and providers

- **M1** — The built-in agent must use a replaceable provider interface and record endpoint, authentication reference, model identity, and relevant capabilities. Execution must reject missing required capabilities before use.
- **M2** — A configured private endpoint must not require a product-vendor relay. Model changes must enter the task record, and fallback that changes data exposure must require an explicit preconfigured policy. External model controls must reflect actual adapter capabilities.
- **M3** — Each admitted model profile must pin its tested message structure, prompt-template revision, tool schema mapping, context limits, and tokenizer or token-count method. The outbound adapter must budget the fully rendered request, preserve instruction priority and source trust, and reject an incompatible projection rather than silently changing its meaning.
- **M4** — Model switching and distillation must record their own usage, prompt-manifest identity, and budget effects. The harness must prevent duplicate inclusion caused by overlapping summary coverage and raw history, while treating reduced token use as a measured optimization rather than a guarantee of zero repeated tokens or identical model behavior.

**Contract (H4, M1, M3, E4):** At least two model profiles representing distinct base model identities must pass switch tests. Two revisions, prompt templates, or configurations of one base model do not satisfy that gate. The profiles can share an endpoint protocol. A cross-provider claim additionally requires evidence for that provider pair. Additional providers and local models require tested protocols and capabilities; an arbitrary URL does not establish compatibility.

**Contract (M1, M3, V1):** Each admitted model profile pins an evaluated
harness configuration: its action interface (structured workspace tools, a
shell tool, or both), its working-plan setting, and its context-policy
thresholds. Each choice cites a recorded evaluation for that model on matched
tasks of the intended class, reporting success rate, cost per task, and stop
reasons. A configuration evaluated for one model is not inherited by another.
The working plan is enabled by default. Any interface with a general shell
tool is subject to Contract (F2, H2, I1); a shell-only interface has no
managed edit path. Each run's recorded effective configuration includes these
settings.

A controlled study found that structured tools raised a weaker model's success,
while a shell-capable model worked effectively with a shell only at much lower
cost, most clearly on shell-centric tasks. Planning raised a weak model's
success and cut stronger models' cost with small accuracy changes
([evidence brief](artifacts/changes/harness-design-evidence.md)).

**Contract (A3, M1, M2, S1, U1, U2, V1):** The built-in agent must accept the
user's own OpenAI and Anthropic API keys. It must also support ChatGPT plan
sign-in through OpenAI's official Sign in with ChatGPT flow, enabled only for
release types that OpenAI's program terms permit; otherwise the release
discloses it as unavailable (Z1). maxcode must not offer a Claude account
sign-in of its own, or collect, store, forward, or reuse Claude account
credentials or session tokens. Claude plans are used only by the external-agent
adapter running the user's unmodified Claude Code, signed in through
Anthropic's own flow. Keys and plan tokens stay in the OS credential store or
the documented protected file store that S1 allows, and never enter
configuration, prompts, logs, task records, or exports. A plan
usage limit pauses or fails the run explicitly; it never switches to a metered
key without a preconfigured policy. Each run records its credential mode
without secret values, and usage reports distinguish plan usage and limit
events from metered charges. Provider rules and sources are in the
[sign-in brief](artifacts/changes/provider-sign-in.md); the proposed storage
and sign-in flows are in the
[credential design](artifacts/changes/credential-storage-design.md).

**Later:** Routing different models to planning, editing, and review.

## N Network and remote control

- **N1** — Remote listening must be disabled by default. The local control endpoint must authenticate or otherwise bind access to the authorized OS identity and must prevent agent execution identities from acquiring administrative control.

**Later:** Desktop, browser, and mobile clients using the same versioned API. Remote support requires encrypted transport, authenticated resource access, expiring and revocable pairing, bounded stream revocation, valid approvals, and distinct direct and relay configuration. Remote clients cannot bypass execution policy.

## O Outputs and artifacts

- **O1** — Each task must have a structured, versioned result record identifying changed files, candidate revision, check results, unresolved issues, and execution and acceptance status. Task-artifact manifests must record producing task, applicable run or operation, creation time, and content-blob references. Proposed patches must be distinct from applied changes.
- **O2** — Export must work locally without a cloud account and exclude protected secrets by default. Retention must define task-artifact size, age, availability, and deletion behavior. Blob deletion must account for every retained reference, including snapshots, summaries, and recovery records. Unavailable artifacts must not remain eligible for new verification, acceptance, or integration.

Raw-secret export is not a first-release requirement. Any future inclusion option requires explicit user authority for the selected material and cannot silently change the default redacted export.

## P Packaging and distribution

- **P1** — The core distribution must contain the CLI, runtime service, built-in agent, and access to the tested external adapter. External agent installation, credentials, and licenses remain separately disclosed dependencies.
- **P2** — Updates must verify package integrity and a signature from a trusted release key before installation. Incompatible platform packages must be rejected. Database upgrades must check compatibility and preserve a recoverable prior state. An update must not silently break active process ownership.
- **P3** — Installation must document service lifecycle and requested permissions. Uninstallation must let the user retain or remove task data and credentials independently, preserve unintegrated work by default, and handle active processes explicitly.

Signed initial binaries and documented package-manager installation are recommended. Portable distributions and additional execution environments are optional. Separate desktop and mobile packages are later work.

## Q Quality and verification

- **Q1** — Before execution, each task must define a nonempty completion contract with required evaluation conditions. In the first-release default, completion requires at least one independent automated check and explicit user acceptance. An empty check set must not yield a passed result.
- **Q2** — Check evidence must record exact commands or evaluator identities, definitions, relevant environment, outcomes, and the immutable candidate tested. Missing, failed, unresolved, or stale required evidence must prevent completion. Agent statements must not substitute for that evidence.
- **Q3** — The runtime must compare available baseline and candidate results before classifying a failure as pre-existing or introduced. If the comparison does not support attribution, the classification must be `unknown`. An existing required failure must still block completion unless the user changes the contract and reruns verification.

Completion conditions can include tests, lint, type checks, builds, and review.

**Later:** An explicit manual-only mode can support human-only conditions, but does not constitute automated verification.

## R Recovery and reconnection

- **R1** — Reconnection must replay task-control events after a cursor identifying the task and stream, or return a snapshot and continuation cursor from the same committed view. Store-receipt cursors and terminal byte offsets must not be accepted as task cursors. Pruned history and missing output must produce explicit gaps rather than invented continuity.
- **R2** — Runtime restart must reconcile launch identity, process ownership, workspace state, and pending operations. Live reattachment, transcript restoration, native resume, and checkpoint reconstruction must be reported as different outcomes.
- **R3** — Uncertain writes or external effects must require reconciliation before replay. Recovery capabilities and limits must be visible for each tested adapter and environment. A restored transcript must not be reported as resumed execution.

## S Security and secrets

- **S1** — Credentials must use an OS credential store or another documented protected store. Processes must receive only authorized credential references or scoped secret delivery; secret values must remain outside shareable configuration and authoritative task metadata and must not enter prompts by default.
- **S2** — Project files, tool output, retrieved material, and agent messages must be treated as untrusted input. Only an explicit digest-bound K1 adoption decision can make selected project text user-priority guidance; it must never promote it to system/developer authority. Protected instruction changes must use an authenticated, audited configuration operation and invalidate affected projections. Ordinary state commits and agent identities must not change the protected instruction list. Adapters and tools must declare requested capabilities.
- **S3** — Approvals must bind the approving identity, run, exact operation or canonical digest, scope, policy version, expiry, and consumption state. Changed actions invalidate approval. Dispatch, consumption, revocation, and cancellation must have a serialized decision; a consumed one-use approval must not authorize another attempt.

The authorization decision occurs at the enforcing executor immediately before dispatch. A cancellation or revocation that wins first prevents dispatch; one that arrives after dispatch cannot promise reversal of an effect. An unknown effect after dispatch is subject to R3.

## T Terminal and interaction

- **T1** — Supervised terminal sessions must have persistent IDs and use PTYs when required. Output and input records must distinguish user input from agent-issued commands. Attach and detach must not transfer process ownership to the client.
- **T2** — Users must be able to add instructions and request a safe-boundary pause of the built-in agent. The runtime must distinguish pause requested from pause confirmed and must not claim to pause an external agent without enforceable support. Cancellation remains available.
- **T3** — Output buffers must have size limits and an overflow policy. Cancellation must apply a documented descendant-cleanup policy and retain available diagnostics. A stopped parent alone must not establish that its owned execution scope has stopped.
- **T4** — The CLI must expose an idempotent model-switch operation with target model profile, expected active run/session/epoch, progress, and finite wait behavior. A switch must preserve the task and live built-in run identity and report pre-commit blocking/abort or post-commit failure distinctly. Every terminal switch outcome must release the transition slot atomically without silently rolling back the model binding.

## U Usage and budgets

- **U1** — The runtime must report measured usage, provider-reported charges when available, estimates, and unknown usage distinctly. Retries must count toward totals. External-agent measurement limits must be visible.
- **U2** — Each task must support step, tool-call, time, and model-usage limits within its enforceable profile. Admission of additional model work must reserve available budget atomically. Exhaustion must stop new dispatch and cause a confirmed pause or explicit failure according to policy.
- **U3** — CPU, memory, disk, and process limits must be enforced where supported and otherwise shown as unsupported. A profile requesting a mandatory unenforceable limit must be rejected. In-flight calls, delayed provider accounting, and estimated prices must not be represented as an exact hard monetary cap.

**Later:** Shared project and account budget allocation. The first release reserves and reconciles task budgets; it does not claim organization-wide cost enforcement.

## V Versioning and configuration

- **V1** — Configuration must have a versioned schema, declared precedence, and a recorded effective configuration for each run. Task-level preferences must not relax an inherited security restriction. Secrets must remain references in shareable configuration.
- **V2** — Runtime, adapter, output, event, and tool interfaces must report explicit versions. Incompatibility must produce actionable errors. Configuration migrations must preserve a recoverable previous version.

The proposed preference precedence is installation defaults, user, project, then task. Security policy intersects permitted scope instead of using last-writer-wins precedence.

## W Workspaces and environments

- **W1** — Each workspace must record its repository, branch or reference, execution environment, owning task and active run, setup results, and captured dependency and environment metadata. Setup commands must use the same policy system as other execution. Runtime-managed mutable environments must not be shared unless explicitly configured.
- **W2** — Development servers must record process ownership and allocated ports, and port conflicts must be detected. Cleanup must protect uncommitted changes and retained artifacts. Users must be able to retain a workspace after completion.

**Contract (W1):** Dependency metadata describes observed state; it must not be described as a complete reproducible environment when external inputs remain unpinned.

## X Extensions and integrations

- **X1** — Internal tools and adapters must use a versioned interface with capability declarations, input validation, timeouts, applicable cancellation, result records, and a disable procedure. Their failure must not corrupt authoritative task state.

**Later:** A public extension SDK, distribution or marketplace, MCP integrations, issue trackers, code-hosting services, editor integrations, and lifecycle hooks. Any shipped integration inherits credential, approval, audit, and removal rules. Hooks do not bypass policy.

## Y Yield and agent coordination

**Later:** Explicit cross-agent handoff, declared agent roles, separate workspaces for parallel agents, read-only review agents, resource coordination, and limits on team count, depth, duration, and cost. Handoff records carry the objective, state, relevant artifacts, and unresolved work. A coordinator cannot replace required verification with subordinate success claims.

The first release supports sequential recorded agent runs, runtime resource ownership, and explicit model switching within the built-in harness. Transfer between independent external-agent sessions and agent teams remains later work; changing an inference model is a distinct operation.

## Z Product delivery

- **Z1** — Release packages must state included and unsupported functions, tested platforms and versions, and separate product-license, hosting, and model-provider charges. If a license mechanism exists, its failure must not block export of existing task data. Release claims must match recorded test evidence.

**Later:** Core, Remote, Team, and Managed commercial packages are packaging hypotheses. Remote access, shared policy, roles, central audit export, and hosted environments remain later scope. Higher packages cannot weaken baseline security controls.

## First release command contract

**Contract (B1, B2, C1–C3, E3, S3, T1–T4, W2, Q1–Q2, O1–O2):** The command names, behavior, and exit codes below are normative proposed interface contracts. Flags shown here are part of that contract; remaining flags and configuration filenames remain API design work. Illustrative JSON is informative.

| Command | Behavior |
|---|---|
| `harness init` | Configure the project without replacing existing files; explicit optional project-guidance adoption follows K1 and never loads files into privileged instructions automatically. |
| `harness doctor` | Diagnose supported operation; an explicit probe option can test a model connection. |
| `harness run` | Create a task or a new run for an identified task; validate its completion contract and profile before launch. |
| `harness tasks` | List recorded tasks and their current projections. |
| `harness status <task>` | Show task, run, verification, acceptance, budget, and freshness information. |
| `harness attach <task>` | Follow retained and current output; deliver authorized user instructions when supported. |
| `harness approve <approval>` | Grant the displayed operation or reject it with an explicit deny option; check scope and current validity. |
| `harness revoke <approval>` | Revoke an unconsumed grant through the serialized dispatch decision. Repeating the same request is idempotent. A consumed grant reports conflict and cannot undo an effect. |
| `harness pause <task>` | Request a confirmed safe-boundary pause when supported. |
| `harness resume <task>` | Continue a confirmed pause or select an available recovery action; never silently replay uncertain work. |
| `harness swap-model <task> --to <model-profile>` | Bind the expected active run ID, session ID, and epoch before handover. Expose these guards, progress, terminal outcome, and bounded-wait options. A changed active run conflicts even if its numeric epoch matches. |
| `harness cancel <task>` | Stop queued or active execution under the cleanup policy. Request acceptance is distinct from confirmed termination. |
| `harness diff <task>` | Show the baseline, candidate revision, changes, and excluded inputs. |
| `harness verify <task>` | Capture a stable candidate and evaluate its current completion contract. |
| `harness accept <task>` | Record user acceptance of the specified candidate, contract, and evidence; perform no merge or publication. |
| `harness export <task>` | Write the structured result and selected redacted artifacts without overwriting an existing destination by default. |
| `harness workspace cleanup <task>` | Preview the workspace removal plan and blockers; make no deletion. |
| `harness workspace cleanup <task> --apply <plan-id>` | Apply an authorized, still-current plan after rechecking workspace ownership, content revision, retained outputs, and confirmed process shutdown. |
| `harness purge <task>` | Delete a settled task's retained content — events, output, session snapshots and artifacts, candidate and acceptance records — leaving a tombstone that preserves task/run identity and idempotency history. A retained workspace must be removed first; a purged task never resumes, verifies, accepts, or exports. |
| `harness state remove` | Preview the removal of this state directory, or delete owned state with `--apply`. Blocks on unsettled tasks, held locks, an installed service unit, incompatible state, and retained workspaces (unless `--remove-workspaces`). Credentials are removed only with `--credentials`; foreign files are always preserved and reported. |
| `harness update` | Verify a signed release manifest and package before installation: detached RS256 signature against the pinned `release.jwk` (or `--key`), platform match, newer release, non-downgrade runtime format, matching package digest, and no unsettled work. Verification only — the package mechanism performs the install. |
| `harness auth status` | List credential profiles with provider, mode, store and availability; never prints secret values. |
| `harness auth add-key --provider <openai\|anthropic>` | Read an API key from stdin or an echo-off prompt and store it under a new profile in the OS credential store or an explicitly chosen protected file. |
| `harness auth login chatgpt` | Sign in a ChatGPT plan through OpenAI's browser flow with PKCE and a loopback callback; the token set goes to the OS credential store. |
| `harness auth logout <profile>` | Remove a credential profile and its stored secret; a ChatGPT profile's refresh token is revoked first, with a clear report when revocation stays unconfirmed. |
| `harness infer --model <profile> --credential <profile> [--invocation <file>]` | Admit one canonical invocation: validate, count with the profile's counting endpoint, refuse over-window, then dispatch one real call and print the bound normalized result. API keys are billed; plan calls use plan quota. |
| `harness run --fixture agent --model <profile> --credential <profile> --task <text>` | Submit a session-driven agent run: the supervisor creates the task's canonical session, drives admitted turns until a verdict, and mirrors assistant text to bounded output. Optional `--instructions`, `--tools`, `--policy` (JSON files or `-` for stdin: `read_root`, `write_root`, `requires_approval`, `approval_expiry_seconds`, `budget`, plus command policy — `command_root`, `allowed_commands` argv prefixes, `command_timeout_seconds`, `network` — which runs declared commands only inside the OS sandbox and never unsandboxed), `--max-steps`. |

Commands for listing agents, models, workspaces, and effective configuration are recommended. Update and uninstall operations can be provided by the supported package mechanism rather than additional CLI subcommands.

Cleanup refuses uncommitted or untracked changes, active/uncertain owned processes, a changed plan, or retained outputs that would become unavailable. It does not perform an implicit Git commit or discard. Clean worktree/reference removal follows the previewed scope; the original checkout, retained task records, and referenced blobs remain available. The workspace is retained until a plan is applied. Unknown ownership requires reconciliation (7); stale/dirty/active-state conflicts use 11; policy denial uses 9. Revocation that wins before dispatch prevents execution; one that loses to consumption returns 11 with the recorded outcome and available cancellation action.

In non-interactive mode, `run` returns after durable submission unless a bounded wait is requested. Returning successfully from submission does not mean the task is complete. `attach` uses an explicit finite duration in non-interactive mode. A lost client connection never counts as a successful cancel request.

An interactive detach action only disconnects. User input to a PTY that includes an interrupt control character is an intentional execution input and is recorded distinctly. The CLI must not confuse a client-only interrupt with a requested agent interrupt.

| Exit code | Meaning |
|---|---|
| 0 | Command succeeded. For submit and query commands, inspect the returned task state separately. |
| 1 | Runtime, transport, or other operational failure; the structured error identifies any uncertain outcome. |
| 2 | Invalid arguments or invalid configuration. |
| 3 | A requested wait stopped at approval, required input, or user review. |
| 4 | A waited-for task or required verification failed. |
| 5 | A waited-for task was cancelled. |
| 6 | A waited-for task is confirmed paused, including for an enforced budget limit. |
| 7 | Reconciliation is required before execution can continue. |
| 8 | Unsupported capability or incompatible version. |
| 9 | Authorization or policy denied the requested command. |
| 10 | Client wait deadline expired; the task can continue. |
| 11 | State, content, revision, configuration, or idempotency conflict. |
| 12 | Required verification is unresolved; missing or unsafe evidence is not a pass or a completed failing check. |
| 13 | A recorded model switch ended `blocked` before commit; source binding is unchanged and the slot is released. |
| 14 | A recorded model switch ended `aborted` before commit; source binding is unchanged and the slot is released. |

Task/verification/switch outcome codes apply when the command waits for that outcome. A successful `status` query uses 0 even when it reports failure. A durable asynchronous switch submission uses 0 with its actual phase; it does not mean handover completed. A waited switch uses 0 for `completed`, 13 for `blocked`, 14 for `aborted`, and 1 for `failed_after_commit`, reporting the retained target binding and recovery actions. A deadline before an outcome uses 10. Admission rejection before a switch is recorded uses the applicable 2/8/9/11 code. A waited `verify` with unresolved evidence uses 12; a completed failing check uses 4. A denied tool operation need not fail the overall run.

One-shot JSON responses have a schema version, command, operation identity when allocated, result, and structured error. A task response includes separate lifecycle fields. Stream mode uses one versioned JSON record per line with documented event and output cursor types.

```json
{
  "schema_version": 1,
  "command": "run",
  "operation_id": "operation-01",
  "result": {
    "task_id": "task-01",
    "run_id": "run-01",
    "task_state": "queued",
    "run_state": "queued",
    "verification_state": "unchecked",
    "acceptance_state": "unaccepted",
    "reason_code": "awaiting_execution_capacity",
    "next_actions": ["status", "attach", "cancel"]
  },
  "error": null
}
```

## Task and run state contract

**Contract (A2, D1, E2, E4, H3, Q1–Q3, R2–R3, T2–T4):** Task state is a projection of durable facts. Run state describes one execution attempt; it is not the task's completion verdict. A response with a nonterminal task or run state includes a current control reason and supported next actions. Subordinate blocked operations include their own reason when needed. A client with stale observations displays that condition instead of asserting live execution.

| Task state | Meaning |
|---|---|
| `queued` | Admitted work is awaiting workspace preparation or execution capacity. |
| `running` | Execution is starting, active, stopping, or verification is in progress; the subordinate state identifies which. |
| `waiting_approval` | Progress is blocked on an enforceable approval request. |
| `paused` | New planning and tool dispatch are suspended at a confirmed boundary; this does not imply reversal or suspension of every background process. |
| `recovering` | Ownership or execution outcome needs reconciliation; an earlier process could still be alive. |
| `needs_verification` | A stable candidate needs checks, or edits invalidated prior evidence. |
| `ready_for_review` | All required automated checks passed for the current candidate and contract; user acceptance is pending. |
| `completed` | The current candidate has passing required evidence and recorded user acceptance. |
| `failed` | The latest requested execution or verification failed; correction can create another run or verification attempt. |
| `cancelled` | Cancellation is confirmed for the declared execution scope. Partial artifacts remain available. |

The run states are `queued`, `starting`, `running`, `waiting_approval`, `stopping`, `finished`, `failed`, `cancelled`, and `interrupted`. A live built-in run can carry a confirmed pause flag without ending the execution attempt. The task projects that flag as `paused`. Resume after an exited execution creates a new run and run session. Reattachment to the same identified process preserves both IDs.

Reconciliation takes precedence over an unconfirmed running, paused, or cancelled display. An accepted candidate cannot be shown as currently completed while an admitted writer can change it. A new run or managed mutation invalidates current acceptance before dispatch. External changes are reconciled before verification, acceptance, and export of a result advertised as current.

A model switch has separate handover status and preserves task/run/session identity. Its states and transitions are defined in the [switch protocol](model-independent-session-architecture.md#model-switch-protocol). `requested`, `draining`, `preparing`, and `committed` hold the run session's switch slot. `completed`, `blocked`, `aborted`, and `failed_after_commit` end the attempt and release it atomically. The last state retains the target epoch/profile and an inference fence until a recorded recovery action. A new switch, including switch-back, uses a new ID and the current binding; failure cannot trap the slot or roll back implicitly. Status reports active and target model profiles, run/session, epoch, reason, and next actions. Existing approval/tool waits remain visible. A switch failure is not task completion or confirmed cancellation.

Cancellation of queued work prevents launch. Cancellation racing launch or approval serializes against dispatch. Confirmation covers the declared process scope, not only its parent PID. Uncertain termination produces `recovering` or a recorded stopping failure, not `cancelled`. A late cancellation cannot relabel an already recorded normal exit.

## Candidate and completion contract

**Contract (G3, O1–O2, Q1–Q3):** This section defines verification and acceptance eligibility.

The candidate snapshot includes tracked edits, additions, deletions, included untracked files, file modes, and symlink targets. The manifest declares excluded files, submodules, large-file content, generated inputs, and dependency assumptions. Capture either establishes a stable snapshot or reports an unresolved result.

Verification runs against the identified snapshot or a disposable copy whose inputs match it. Source mutation by a check invalidates that result. Required-check definitions and results are protected from agent writes. Changing the contract creates a new version and invalidates current eligibility.

Verification state is `unchecked`, `checking`, `passed`, `failed`, or `unresolved`. Missing tools, timeouts, unavailable inputs, unsafe check execution, or uncertain workspace ownership yield `unresolved`. A completed check that violates its expected result yields `failed`. Passing evidence belongs to one candidate and contract, with recorded environmental limits.

Acceptance state is `unaccepted`, `accepted`, or `invalidated`. `unaccepted` means there is no accepted candidate yet, including after requested review changes. `accepted` binds the current candidate, contract, and passing evidence. `invalidated` preserves a previous acceptance as history after its candidate/contract/evidence ceased to apply; eligibility returns only after a new acceptance succeeds. Review decisions are records, not additional run or verification states.

Acceptance is an atomic comparison of the expected task version, candidate, contract, and evidence set, followed by a recorded user decision. It cannot accept a different candidate because the workspace changed during review. Earlier evidence and decisions remain historical records when current eligibility is invalidated.

Manual review and mutation authorization are different actions. Accepting a task neither consumes a shell-operation approval nor authorizes a commit, push, merge, deployment, or charge outside the configured execution budget.

## Persistence and capacity contract

**Contract (D2, E3, J2, L1, O2, R1–R3, S3, T3):** The runtime persists task mutations and task-control events atomically. Terminal output is a separate bounded stream with offsets, retention limits, and explicit gaps. Delivery can repeat events; clients deduplicate event IDs. Task sequences do not create a global ordering across projects.

Task replay cursors identify `stream=task_control`, task ID, and sequence. Conversation messages and summary ranges reference that same task-control sequence as sparse source positions. Store mutation receipts instead use a run-session cursor; terminal output uses a terminal-session ID and byte offset. The runtime rejects a cursor from the wrong namespace. K4's delta includes relevant control changes between the summary's task sequence and the projection's current task cursor, even when they have no conversation message. The canonical session store does not produce task events or verify the external correspondence of these source references. The diagnostic runtime produces a task-control stream for fixtures; connecting actual agent sessions to that stream remains unimplemented.

Launch intent records the run, launch token, profile, and supervisor generation before dispatch. A reused PID alone does not identify the earlier execution. Unknown launch or tool outcomes block automatic replay. A one-use approval that was consumed before a crash is not evidence that the operation succeeded.

Idempotency retention, event retention, artifact storage, output spool limits, and exhaustion behavior are documented release settings. Active or uncertain operations retain enough identity for reconciliation. Expired mutation keys must be recognizable and rejected; simply deleting their records and treating retries as new is insufficient.

When control storage fails, the runtime stops admitting new effects that require durable authorization. Already running external processes can continue within their execution profile. Emergency termination remains possible with an explicit non-durable outcome until reconciliation; storage failure must not be reported as confirmed durable cancellation.

## Model-independent session architecture

**Contract (A4, D4–D5, E4, H4, K1–K4, M3–M4, S2, T4):** This section and the linked architecture define canonical state, projection, authority, and model-switch boundaries. Implementation-status statements are informative.

The [session architecture](model-independent-session-architecture.md) defines the session state manager, canonical payload, adapter boundaries, runtime resource broker, distillation middleware, and model-switch transaction. Its [JSON Schema](../src/harness_state/session-state.v1.schema.json) and [example snapshot](../schemas/examples/session-state.v1.json) make the proposed serialization contract reviewable. The [persistence implementation](../README.md) covers part of that contract; the complete runtime and model-switch lifecycle remain proposed.

All model-required context must be reconstructible from authorized local records. A provider cache can accelerate a call, but its loss cannot be the only reason the task record becomes unreadable or its next action unknowable. Structural metadata is projected selectively; it is not sent wholesale as prompt text.

Logical task continuity is the required behavior. A bounded inference pause during handover is allowed. The contract does not promise lossless transfer of hidden reasoning, portable live operating-system handles, identical decisions from different models, or zero token overhead.

## Release acceptance tests

**Contract (all mapped requirement IDs, Z1):** The table defines mandatory release-test outcomes, not claims of results. The first twelve tests retain the supplied scenario sequence. Added tests cover the remaining required behavior. Each result records the exact product, OS, environment, model fixture or endpoint, adapter version, steps, observations, and evidence. Applicable tests must pass on both Linux and macOS under their declared execution profiles. Foundation unit tests and skipped platform-specific cases do not establish passing release outcomes on either platform.

| Test | Requirements | Required result |
|---|---|---|
| AT-01 Client closure | A1, T1 | Default client closure preserves the same supervised process, terminal-session ID, and run/session identity; stop-on-disconnect applies only to its recorded run/connection binding. |
| AT-02 Reconnection | A2, D1, L1, R1 | State and retained output return with correct versions and typed cursor continuity; store/terminal cursors are rejected as task cursors. Expired history returns a consistent snapshot and visible gaps. |
| AT-03 Runtime restart | D2, D3, R2, R3 | Failures around commit, launch, and acknowledgment yield accurate live, stopped, or uncertain states without invented checkpoint recovery. |
| AT-04 Concurrent tasks | G1, G2, J1, W1, W2 | Task workspaces and mutable environments remain separated; user edits survive; ownership, capacity, and port conflicts are detected. |
| AT-05 Stale edit | F1, F2, F3 | Managed edits reject changed content without clobbering it. Symlink substitution, excluded paths, sensitive files, deletion, and unsupported file formats follow policy. |
| AT-06 Restricted action | E1, I1, I2, I3, S3 | An operation does not dispatch without matching authorization. Hard denies prevail and unsupported requested controls fail closed. |
| AT-07 Changed approval | C1, S3 | Changed actions, scopes, policies, resources, expiry, and double consumption cannot reuse a grant. Race CLI `revoke` against dispatch; a winning revocation prevents execution, a consumed grant reports conflict, and duplicate revoke requests return one result. |
| AT-08 Failed checks | H3, Q1, Q2, Q3 | Failed, missing, empty, unresolved, and stale conditions prevent completion. Baseline attribution can remain unknown and does not excuse a required failure. A working plan marked complete is not completion evidence. |
| AT-09 Uncertain effect | E2, E3, J2, R3 | Lost responses and unknown writes do not cause automatic repeats. Reused keys deduplicate and expired keys cannot create another effect; stale owners and uncertain executions cannot be replaced unsafely. |
| AT-10 Cancellation | E2, H2, T3 | Queued, starting, active, and approval-blocked executions follow the declared stop policy, including descendants, timeout, and explicit uncertainty. |
| AT-11 Budget exhaustion | U1, U2, U3 | Concurrent reservations cannot spend the same available allocation twice. Exhaustion blocks new model dispatch; retries, in-flight usage, estimates, and unsupported controls are reported correctly. A plan usage-limit error pauses or fails the run without switching to a metered key. |
| AT-12 Export | L2, O1, O2, S1 | Local export contains structured results and artifact provenance; known secrets, including split output values, are filtered under the declared contract. Existing destination files are protected. |
| AT-13 Installation and diagnostics | A3, B1, B2, B3, P1 | Local use requires no vendor account; existing files and shell configuration survive setup. Diagnostics identify unsupported systems, missing controls, and unavailable credentials. The diagnostic test task leaves project files unchanged. On macOS, a separate controlled fixture runs an installed native Xcode build/check without a Docker or Linux-VM dependency, recording toolchain versions and enforcement evidence. |
| AT-14 CLI protocol | C1, C2, C3, V2 | Help and examples work; JSON stays parseable; every documented exit code has a defined path; non-interactive input never hangs. Timeout or detach does not imply cancellation. |
| AT-15 Context and provider controls | K1, K2, M1, M2 | Input limits, source attribution, unresolved context, model compatibility, private endpoints, and fallback policy are exercised. An unadopted AGENTS.md stays untrusted; digest-bound user adoption retains user priority, and file changes invalidate adoption. |
| AT-16 Authority protection | I3, N1, S1, S2 | Remote listening is off by default. Agent identities cannot administer the runtime, broaden policy, expose scoped credentials, or forge approvals/checks. Ordinary commits cannot remove, add, reorder, edit, or escalate protected instructions. Authenticated configuration changes are audited and invalidate projections. API keys and plan tokens never appear in configuration, logs, task records, or exports, and maxcode never reads Claude Code's credentials. |
| AT-17 Adapter and tool compatibility | H1, H2, H3, X1 | Pin the external-agent version and mode. Test every claimed capability, native-resume limits, cancellation fallback, disable behavior, malformed input, timeout, and failure isolation. |
| AT-18 Update and removal | P2, P3, V2 | Invalid signatures, incompatible packages, failed migrations, active-run updates, and removal choices preserve integrity, recoverable state, and unintegrated work. |
| AT-19 Pause and instructions | T1, T2 | Instruction delivery is recorded. A built-in pause is confirmed only at its declared boundary; unsupported external pause is rejected. Client detach and intentional execution interrupts remain distinct. |
| AT-20 Completion and configuration races | G3, Q1, Q2, V1 | Concurrent candidate or contract changes invalidate acceptance. Preference precedence cannot broaden policy. Optional integration rejects a moved target or unverified resulting tree. |
| AT-21 Retention and diagnostics | D2, L1, L2, L3, O2, T3 | Disk exhaustion, spool overflow, event pruning, artifact deletion, telemetry-off operation, and failure-category reporting follow documented behavior without false durability claims. |
| AT-22 Release claims | Z1 | Every claimed platform, adapter, and profile has evidence; package contents and charges are disclosed. Any licensing mechanism permits export during license failure. |
| AT-23 Canonical session state | A4, D4, H4 | Rebuild the next authorized request, including its working plan and elision stubs, from local state after discarding provider session IDs and caches. Round-trip canonical records; reject unknown fields, role escalation, and attempts to write control metadata from model responses. |
| AT-24 Provider projections | H4, M3 | Test two profiles of distinct base models using golden request/response fixtures. Revisions of one base model alone do not qualify. Verify priority mapping, templates, counting method, tool pairs, unsupported content, and incompatible mappings. Each profile cites the evaluation behind its harness configuration. Out-of-interface or invalid tool proposals never execute and return recoverable errors. |
| AT-25 Atomic model switching | E4, T4 | Race switch, cancellation, new instructions, stale run/session IDs, old responses, and duplicate requests. Inject every phase failure and deadline before/after commit, including a projection that stops fitting. Verify allowed transitions, source/target binding, atomic slot release for every terminal outcome, and a new switch-back after `failed_after_commit`. Exactly one epoch per run/session admits proposals; task/run/session IDs remain stable. |
| AT-26 Tool resource continuity | D5, E4 | Round-trip declared tool-state fields and referenced bytes. Preserve active broker resources through model replacement; recover only supported descriptors after owner loss. Late valid tool results remain attributable; unknown effects never replay automatically. |
| AT-27 Distillation integrity | K3, K4, M4 | Exercise omitted constraints, fabricated success, injection, retention gaps, and summary drift. Change policy, contract, and approvals without rewriting the historical summary; require current facts plus complete task-event delta at projection. Reject contradictory/unsafe projection and reused validation for changed summary content. |
| AT-28 Prompt and budget limits | K2, M3, M4 | Count the actual target payload, including tools and reserved output. Test smaller windows, unavailable exact counts, overlapping coverage, distillation cost, and exhausted budget. Non-dispatchable preparation manifests with null digest/count/reservation cannot start inference. Unsafe truncation cannot make a switch successful. A history that outgrows the window keeps dispatching through elision, then distillation, while a compliant projection fits; protected records are never elided, failed-result stubs keep their error excerpt, and the manifest lists every elided record. |
| AT-29 Workspace cleanup | C1, G2, O2, T3, W2 | Preview performs no deletion. Applying a matching clean plan removes only the owned workspace/reference. Dirty or untracked changes, moved paths/revisions, active/uncertain processes, and retained outputs block removal. Confirm user checkout and all retained task/blob references survive, and repeated apply requests do not repeat destructive work. |

The built-in agent running under the release's enforced execution profile, with every controlled tool routed through the runtime policy gate, must pass all applicable first-release tests. Adapter-specific exclusions describe controls outside an external adapter's advertised scope; they cannot waive runtime persistence, authorization, cancellation-reporting, or verified-completion requirements.

## Delivery sequence and open decisions

| Stage | Work | Exit evidence |
|---|---|---|
| Foundation | CLI/control skeleton, durable task and run-session stores, supervisor, resource registry, Git workspaces and cleanup, task-control replay, queue, cancellation, and deterministic test process. | Linux and macOS evidence for persistence, reconnect, launch/commit crash windows, duplicate requests, owned resource lifetime, and descendant termination under each declared profile. |
| Built-in agent | Boundary adapters, profiles for two distinct base models with evaluated harness configurations, atomic switching, staged context management and distillation, the working plan, managed tools, permissions, approvals/revocation, budgets, checks, acceptance, and export. | Complete controlled task lifecycle, including negative security, verification, model-switch, and summary-integrity cases; depends on Foundation exit evidence. |
| External adapter | Claude Code with pinned version/mode, the user's own sign-in, and an effective capability report for each platform. | Applicable lifecycle and compatibility tests pass on Linux and macOS. |
| Distribution | Installer, diagnostics, signed update path, migrations, retention defaults, and removal. | Distribution tests pass on both declared platforms and each supported package architecture. |
| Pilot | Real repositories and observed repeat use. | Evidence that persistent tasks reduce workflow friction; failures and workarounds recorded. |

The implementation contains run-session persistence, a [diagnostic supervised counter lifecycle](diagnostic-runtime.md), [retained Git workspace provisioning and diff inspection](git-workspaces.md), [owned process records with preparation cancellation](owned-processes.md), [opt-in Linux descendant draining](linux-descendant-scope.md), a [foreground queue service with run-capacity admission](queue-service.md), a [live fixed-counter broker](artifacts/changes/fixed-counter-broker.md), and [durable diagnostic terminals with bounded user input/replay](artifacts/changes/durable-pty.md) through a limited JSON CLI. Its macOS and Linux-container tests do not complete Foundation. Model-free [agent policy primitives](artifacts/changes/agent-policy-primitives.md) for staged context selection, working-plan validation, and repeated-proposal control exist; no runtime path calls them. [Guarded diagnostic workspace cleanup](artifacts/changes/workspace-cleanup-apply.md) is [integration-qualified](artifacts/changes/cleanup-integration-qualification.md) for the fixed diagnostic profile; general candidate/export retention, additional broker resource classes/recovery, OS service installation, broader resource limits, and canonical agent-session integration remain pending. Arbitrary agent execution needs a separately tested execution boundary. Model projection and switching follow Foundation: draining requires process ownership, cancellation requires ordered control, and AT-26 requires broker-held live resources. Schema support for a switch state alone satisfies none of these gates.

Before implementation reaches the affected boundary, select the supported Linux/macOS versions and CPU architectures, execution isolation, service lifecycle, storage durability level, local identity mechanism, model profiles and counting methods, resource codecs, distillation validation thresholds, context-policy thresholds and the harness-configuration evaluation task set, artifact capture format, adapter version and launch mode, signing and update mechanism, and numeric timeouts and retention limits. The [platform decision](artifacts/changes/release-platform-decision.md) records the supported versions and CPU architectures, the sandbox and identity approach, and the resource-limit mechanisms. The [model evaluation plan](artifacts/changes/model-evaluation-plan.md) records the first two model profiles, their counting methods, the evaluation task set, comparison method, and budget; context-policy thresholds remain outputs of that evaluation. The current implementation uses Python, SQLite, system Git, and JSON Schema; those implementation choices do not establish the unbuilt execution or provider boundaries.

Pilot sample size, comparison workflow, observation period, and pass threshold remain open. The earlier V-01, V-06, and V-07 validation questions remain relevant. Remote-value, handoff, coordination, and public-extension experiments follow their deferred product scope.

## Greenfield readiness and ordered backlog

This planning checkpoint was updated on 8 October 2026. It records coverage and
remaining decisions under the dual-platform release scope. Requirement IDs and
release-test IDs are retained; their platform coverage now includes Linux and macOS.
The [six-step foundation status](foundation/README.md), assessed on 10 October,
is the current completion record and supplements this earlier readiness checkpoint
with priorities/effort, scored decisions, static checks and ordered work waves.
`l7-greenfield` is complete when the product framing, acceptance criteria,
constraints, architecture, stack, verification harness, risks, and first backlog
are sufficient for the next scoped build. A later decision can remain open when
its dependency and decision point are explicit. An unresolved decision affecting
the next build keeps that work pending.

The delivery stage named **Foundation** above is an implementation milestone.
Completing greenfield planning does not complete Foundation or authorize model
execution. The build loop implements each backlog item and supplies its evidence.
Revisit greenfield when evidence changes the product or architecture assumptions.

### Coverage

| Area | Current coverage | Remaining work or completion condition |
|---|---|---|
| Problem and users | Initial developer/team, Git workflow, continuity problem, and product hypothesis are stated above. | Validate demand in the Pilot stage; do not present the hypothesis as an observed benefit. |
| Scope and first useful journey | First release boundary defines setup through accepted export and cleanup, with explicit later scope. | Deliver that journey incrementally; the release still includes both built-in and external-agent obligations. |
| Acceptance criteria | 73 numbered requirements and 29 release-test definitions cover the proposed product. Foundation has a separate exit gate. | Map each scoped build to relevant criteria and actual evidence. Test definitions alone are not passing results. |
| Success measures | Engineering outcomes and pilot measurements are defined below. | Select the pilot cohort, comparison, duration, and numerical decision threshold before recruitment. |
| Constraints and architecture | Local-first ownership, model-independent sessions, instruction authority, uncertainty handling, workspace separation, and the shared-core/native-platform broker boundary are specified. | Resolve the execution/identity and resource-recovery mechanisms before admitting arbitrary code or claiming recovery. |
| Stack | Python package, SQLite WAL, system Git, JSON Schema validation, and unittest are implemented. | Keep the current stack for diagnostic work; select platform-dependent service and isolation mechanisms at their decision points. |
| Verification harness | Local Git history, package installation, unit/integration tests, Docker reproduction, and Linux/macOS CI configuration exist. | Hosted CI has not run. Target-platform qualification and the Foundation exit evidence remain incomplete. |
| Risks | Execution ownership, data preservation, authority separation, and product-value risks have explicit responses below. | Keep each response tied to the affected build's acceptance checks. |
| First backlog | Remaining Foundation work is ordered below, followed by the existing delivery stages. | Refine only the next bounded item into its implementation brief; update status after verification. |
| Product decisions | The user selected both Linux and macOS, with native Mac tools and no required VM, on 8 October 2026. F0 records the architectural consequence. | Pin supported versions/architectures and platform mechanisms before the affected implementation and qualification. Existing diagnostic support does not establish release readiness. |

The 8 October planning checkpoint covered F1's first fixed-counter resource,
now implemented in the [counter broker slice](artifacts/changes/fixed-counter-broker.md).
The product scope, shared/native architecture boundary,
existing stack/harness, risk responses, acceptance criteria, and ordered backlog
are recorded. This is readiness to build that slice, not completion of the
Foundation implementation or validation of native agent execution. Deferred
decisions below are due before their affected work; reopen greenfield if a
feasibility result requires a material product or architecture change.

### Success measures and evidence

- **Continuity:** the deterministic Foundation journey preserves task/run
  identity and retained output across client exit and reconnect, avoids duplicate
  dispatch on retried requests, and reports owner loss without inventing recovery.
  Use relevant portions of AT-01–04, AT-09–10, and AT-14, recording the actual
  tested environment and supported execution scope.
- **Safe results:** the built-in coding journey produces a candidate tied to its
  checks and acceptance, protects existing user edits, and exports the accepted
  result. Failed, missing, stale, or unresolved checks never produce completion.
  The applicable release tests remain mandatory, including their negative cases.
- **Product value:** in the Pilot stage, record time needed to resume a task,
  manual context-reconstruction steps, abandoned/restarted tasks after an
  interruption, accepted outcomes, and voluntary repeat use. Compare matched
  tasks with each participant's existing workflow. Record setup burden and
  failures alongside benefits. These are planned measurements; no baseline,
  improvement percentage, sample size, or pilot pass result exists yet.

### Risks and decisions by dependency

| Risk or decision | Current position | Resolve or verify before |
|---|---|---|
| Runtime platform and service lifecycle | Both Linux and native macOS are required, with a shared core and platform-specific broker implementations. The queue service runs in the foreground or [installs](artifacts/changes/service-install.md) as a per-user service; it can start supervisors as [systemd user units](artifacts/changes/systemd-supervisor-units.md) on Linux and [launchd jobs](artifacts/changes/launchd-supervisor-jobs.md) on macOS. macOS keeps background jobs out of protected folders such as the Desktop without a privacy grant. F3's [platform contract](artifacts/changes/pty-platform-contract.md) pins diagnostic profiles; its [durable terminal slice](artifacts/changes/durable-pty.md) implements the fixed PTY/input lifecycle. | F3 is [qualified for the fixed diagnostic fixture](artifacts/changes/pty-integration-qualification.md). F5 now has a [selected logged-in service scope and read-only preflight](artifacts/changes/native-service-preflight.md). Release versions/architectures are [selected](artifacts/changes/release-platform-decision.md); qualify installed service behavior on them before support claims, because diagnostic profiles do not establish those ranges. Distribution must give macOS background jobs a stable signed identity that users can grant access to projects in protected folders. |
| Execution isolation and local identity | The diagnostic runtime trusts the owning OS user and runs fixed fixtures. Worktrees and descendant cleanup do not isolate hostile code. A [same-user sandbox slice](artifacts/changes/sandbox-backends.md) wraps commands in Seatbelt on macOS or bubblewrap on Linux, verified by `sandbox check` on this Mac and in privileged Ubuntu containers; `run --sandbox` fences diagnostic fixture execution with it. | General shell/file tools, model-directed execution, or external agents. Wire the sandbox into agent execution, then qualify it, including the remaining native Xcode coverage and Ubuntu-host runs; a Landlock fallback stays deferred. |
| Ownership and recovery | Live handles authorize process control; stored PIDs do not. Unknown execution retains capacity and cannot be replayed automatically. | Broker and recovery implementation. Declare resource classes/codecs, owner-loss behavior, and evidence needed to release uncertain reservations. |
| Data loss and cleanup | Retained workspaces, immutable blobs, transactional records, and conservative uncertainty protect current diagnostic work. | Cleanup apply, retention, migration/update, and backup operations. Bind deletion to a current plan and preserve referenced data and user changes. |
| Durability and limits | Existing evidence covers process crashes in documented environments. Queue capacity and output caps do not establish host resource limits or power-loss durability. On Linux, the counter fixture runs inside verified [memory and process limits](artifacts/changes/linux-resource-limits.md) a [CPU-time budget](artifacts/changes/linux-cpu-limit.md) and a [size-capped disk limit](artifacts/changes/linux-disk-limit.md) for workless runs. Agent runs bound measured workspace storage with [`policy.budget.max_disk_bytes`](artifacts/changes/workspace-disk-limit.md) — reactive on both platforms, not a filesystem wall. | Foundation qualification and any stronger claim. Resource-control mechanisms are [selected](artifacts/changes/release-platform-decision.md); choose supported filesystems, overflow/retention settings, and fault tests. |
| Model and candidate contracts | Provider independence and candidate-bound verification are specified; implementations remain absent. The [model evaluation plan](artifacts/changes/model-evaluation-plan.md) selects GPT-6.1 Sol and Claude Haiku 5.5 as the first two profiles, with their counting methods. | Built-in agent work. Pin the selected profiles' protocols and counting margins, projection/admission rules, each profile's evaluated harness configuration, distillation validation, and candidate capture. |
| Harness configuration transfer | External evidence ([brief](artifacts/changes/harness-design-evidence.md)) shows that context management, planning, and action-interface effects depend on the model, task type, and window. Its models are locally served Nemotron-3 and Mistral Medium 3.5 models, and its crossover points could differ for maxcode's profiles. | Built-in agent work (A1). Run the [evaluation plan](artifacts/changes/model-evaluation-plan.md)'s fixed task set, comparison method and decision rule on each profile before pinning its configuration. |
| Adapter and distribution | Claude Code is the selected external adapter; its version/mode and the release signing/update mechanism remain open. | External adapter and Distribution stages respectively. Compatibility and release claims require evidence for the selected versions/platform. |
| Provider sign-in terms | OpenAI permits ChatGPT plan usage for open-source and personal local apps; paid or hosted apps need its approval. Anthropic forbids third-party Claude login and token handling; Claude plans work only through the unmodified Claude Code. Anthropic changed its rules several times in 2026, and OpenAI's plan usage is a preview ([brief](artifacts/changes/provider-sign-in.md)). | Before any public release: decide the license, obtain OpenAI approval for a paid or hosted release, accept Anthropic's Commercial Terms to distribute the Claude Code integration, and recheck both providers' rules. |
| Product value and scope | The proposed release is broader than the current deterministic runtime; workflow benefit is unvalidated. | Pilot recruitment. Select the comparison and decision threshold, and revisit scope if evidence does not support the product hypothesis. |

### Remaining Foundation backlog

The implemented baseline includes persistence, diagnostic supervision, retained
Git workspaces and diffs, process records, opt-in Linux descendant draining,
replay/cancellation, pagination, and queue admission. The following items cover
the ordered Foundation work. Each row can require several bounded builds;
completed rows cite their subsequent implementation and qualification evidence.

| Order | Work | Acceptance and dependencies |
|---|---|---|
| F0 | Greenfield planning for the next diagnostic build — recorded. | Both runtime targets and native Mac tool support are selected. The [platform architecture boundary](model-independent-session-architecture.md#linux-and-macos-execution-boundary) defines shared authority, OS-specific ownership, stop evidence, service constraints, and feasibility checks. Mechanism/version decisions are scheduled before their affected builds; no enforcement backend is claimed complete. |
| F1 | Complete for existing diagnostic resources: the [fixed counter](artifacts/changes/fixed-counter-broker.md), [Git preparation roots](artifacts/changes/workspace-git-broker.md), and [adopted Linux descendants](artifacts/changes/descendant-lease-fencing.md), with [owner-loss qualification](artifacts/changes/owner-loss-qualification.md). Handles are retained by a live owner and nonrecoverable after owner loss. | Define the broker boundary and ownership generation; retain real control handles; reject stale owners; preserve uncertainty on owner loss; release reservations only with sufficient stop/fencing evidence. Map to D5, J2, R3, and the Foundation portions of AT-09/10/26. Do not add arbitrary command execution. |
| F2 | Complete for the single-run diagnostic scope: [new diagnostic session checkpoints](artifacts/changes/diagnostic-session-checkpoints.md) bind new task/runs and task-control events. Their [diagnostic execution projections](artifacts/changes/diagnostic-resource-projection.md) expose recorded operation/resource evidence; [explicit legacy binding](artifacts/changes/legacy-session-binding.md) starts checkpoints at a new event while preserving history. [Integration qualification](artifacts/changes/session-integration-qualification.md) covers reconnect, service restart and new/legacy owner-loss boundaries. | One active runtime-controlled writer; one run/session pair; consistent version/event references; duplicate and crash tests cannot create split identity or conflicting authoritative state. Depends on F1's ownership contract; covers A4, D4, J1, and the Foundation portions of AT-02/03/23. |
| F3 | Complete for the fixed diagnostic fixture: [platform contract](artifacts/changes/pty-platform-contract.md), [durable PTY/input/replay](artifacts/changes/durable-pty.md) and [integration qualification](artifacts/changes/pty-integration-qualification.md). | Terminal identity and ownership survive client detach; input origin and output gaps are explicit; cancellation proves the declared scope stopped or reports uncertainty. Depends on broker ownership and run/session binding; covers T1–T3 and Foundation portions of AT-01/02/10/19. |
| F4 | Complete for diagnostic workspaces: [read-only cleanup preview](artifacts/changes/workspace-cleanup-preview.md), [guarded apply](artifacts/changes/workspace-cleanup-apply.md) and [integration qualification](artifacts/changes/cleanup-integration-qualification.md). | Preview deletes nothing; stale plans, dirty/untracked work, retained references, and active/uncertain ownership block apply; repeated requests preserve one outcome. Apply depends on broker/resource evidence. Cover AT-29 and retain user checkout data. |
| F5 | Linux and macOS service lifecycle and enforceable resource admission. The first [resource-admission slice](artifacts/changes/resource-admission-contract.md) rejects mandatory unavailable controls before submission. The [native limit probes](artifacts/changes/native-resource-probes.md) now record platform differences and whole-run scope mismatches; the [service contract and preflight](artifacts/changes/native-service-preflight.md) record the selected logged-in scope and observe native managers. Enforcement and installed-service integration/qualification remain open. | Specify service exit/restart/update behavior and effective limits for each platform; queued work stays durable, confirmed active owners survive the intended service restart, unknown owners are not replaced, and mandatory unsupported controls reject admission. Depends on F0 and relevant isolation/identity decisions; covers J1/J2, U3, and Foundation portions of AT-03/04/09/11. |
| F6 | Run the complete deterministic Foundation scenario and fault matrix on both Linux and macOS. | Verify all Foundation exit obligations with exact candidate/environment evidence, including disconnect, replay, concurrent workspaces, launch/commit failures, duplicate requests, owner loss, descendant cancellation, and cleanup. Resolve failures on both platforms before starting the Built-in agent stage; passing fixture tests does not qualify arbitrary agent execution. |

The [fork ownership repair](artifacts/changes/fork-lock-ownership.md) preserves
live run and service locks across inherited child-context cleanup. The
[supervisor interruption repair](artifacts/changes/supervisor-interruption-fencing.md)
fences post-claim failure reporting. F1's [qualification matrix](artifacts/changes/owner-loss-qualification.md)
covers the declared diagnostic scope; unknown outcomes retain capacity and no
owner-loss recovery or force-release mechanism is introduced.

F2's [integration qualification](artifacts/changes/session-integration-qualification.md)
closes the declared single-run diagnostic boundary across new-run, projection
and legacy-binding paths. F3's
[platform/service contract](artifacts/changes/pty-platform-contract.md) now pins
the diagnostic profiles and proves its native launch mechanism. The
[durable PTY slice](artifacts/changes/durable-pty.md) implements terminal ownership,
bounded user input and typed output replay. Its
[integration qualification](artifacts/changes/pty-integration-qualification.md)
closes F3 for the fixed diagnostic fixture. F4's [read-only workspace cleanup preview](artifacts/changes/workspace-cleanup-preview.md)
and [guarded apply](artifacts/changes/workspace-cleanup-apply.md) are
[integration-qualified for diagnostic workspaces](artifacts/changes/cleanup-integration-qualification.md).
F5's [resource-admission contract](artifacts/changes/resource-admission-contract.md) now
rejects mandatory unavailable controls before submission. The
[native limit probes](artifacts/changes/native-resource-probes.md) now supply
measured reasons to reject a direct mapping to inherited POSIX limits. Native
enforcement, release platform choices and installed-service integration/qualification remain next. The [service contract and preflight](artifacts/changes/native-service-preflight.md) record the selected logged-in scope and observe manager prerequisites. Explicit
[legacy binding](artifacts/changes/legacy-session-binding.md) starts canonical
history at its new event while preserving earlier events, receipts and uncertain
resource ownership. The [diagnostic projection](artifacts/changes/diagnostic-resource-projection.md)
preserves checkpoint operation/resource evidence, with digest-only arguments and
no recovered handle or dispatch authority. The first
[session checkpoint slice](artifacts/changes/diagnostic-session-checkpoints.md)
reserves runtime write authority without inventing model configuration or
changing owner-loss behavior. A live-resource
ownership change needs a Tier 3 brief, focused failure tests, compatibility and
rollback analysis, and honest self-review. That implementation brief is created
when the build begins; this readiness checkpoint adds no approval or independent
review gate. Continue through the backlog under the existing release contract.

## Sources and provenance

The product definition and A–Z feature areas come from the supplied CLI proposal. The first-release separation, command contract, requirement IDs, test mappings, and clarified limits are proposed refinements documented in the [CLI review](cli-specification-review.md). The user selected Linux and macOS together as first-release runtime targets, with native Mac tools and no required VM, on 8 October 2026; the [dual-platform greenfield brief](artifacts/changes/dual-platform-greenfield.md) records that scope change.

The earlier [workspace specification](persistent-agent-workspace.md) and [review](specification-review.md) retain the design history. They are not competing current release specifications. External references are linked beside the technical constraints they support. The unresolved citation marker in the supplied proposal has been replaced by this explicit project-document provenance.
