# Model Independent Session Architecture

The runtime owns each run session, execution loop, tools, and durable state. Each LLM invocation receives an explicitly constructed request and returns proposed content or actions. Replacing the model changes the model profile and its adapters while preserving the task and its runtime-owned resources.

This is the normative architecture contract for A4, D4, D5, E4, H4, K1, K2, K3, K4, M3, M4, S2, and T4 under the language rules in the [CLI specification](cli-coding-harness.md). It specifies proposed behavior, not completed implementation. Examples, source explanations, and implementation-status statements are informative. The [snapshot schema](../src/harness_state/session-state.v1.schema.json) and [example](../schemas/examples/session-state.v1.json) define its serialization shape. A [local persistence foundation](../README.md) implements snapshot storage and a subset of validation. Supervisor-local brokers bind the [counter](artifacts/changes/fixed-counter-broker.md) and [Git preparation](artifacts/changes/workspace-git-broker.md) root processes to their live owner. Model-free [policy primitives](artifacts/changes/agent-policy-primitives.md) for staged context selection, working-plan validation, and repeated-proposal control are called by the session and gate paths. Provider adapters, the projector, the switch coordinator, the plan tool and record, elision, and validated distillation are implemented in the session-inference path; a general resource broker/recovery service and the swap coordinator's recovery actions remain unimplemented.

The example shows a committed switch from epoch 3 to epoch 4 while two earlier tool operations remain owned by their original workers. Its [content-blob fixture](../schemas/examples/session-state.v1.artifacts.json) supplies the exact referenced bytes for integrity checks. Its preparation manifest is explicitly not dispatch-ready: payload digest, final counting method, and usage reservation remain null while tool results are pending. Resource and provider identities are fictional; the example does not establish a live run session or a tested recovery codec.

## Identity and sequencing

The first [F2 slice](artifacts/changes/diagnostic-session-checkpoints.md) binds
new diagnostic submissions to canonical sessions. Its separate
[v2 diagnostic envelope](../src/harness_state/session-state.v2.schema.json)
records model absence explicitly: epoch zero, no instructions or conversation,
and a null model profile. The v1 model snapshot and synthetic switch example
above remain unchanged. Neither importing v1 nor storing v2 admits inference.

A run session (`session_id`) contains canonical state for exactly one run (`run_id`) and task (`task_id`). This store uses a one-to-one run/session mapping; a task can have sequential runs. Model epochs are scoped to the run/session pair and can start again for a new run. A PTY session, API session, or external agent's native session is a separate resource or adapter identity, never an alternative meaning for `session_id`.

A task-targeted switch request resolves and binds the expected active run ID, session ID, and epoch. Admission rejects a changed active run even if the new run happens to have the same numeric epoch. Only one active built-in run controls a task's workspace, and only one switch holds that run session's transition slot.

Task-control events use a per-task sequence. `conversation.event_sequence`, `conversation.through_sequence`, and summary source ranges reference that sequence; they are a sparse view of task history. The store's per-session event sequence is a separate mutation-receipt cursor (`stream=session_store`). It is not a task-event cursor and cannot drive R1 replay or K4 context deltas. New diagnostic runs now record the correspondence between every task-control event and its canonical snapshot version atomically. Linking actual conversation records and context deltas remains future work. Control events, store receipts, and PTY byte offsets have explicitly typed cursor namespaces at the runtime/client boundary.

Diagnostic status and task events expose `session={session_id,state_version}`.
The v2 checkpoint references that task event ID and typed cursor plus an immutable,
integrity-checked blob of the diagnostic state at that event. The runtime's task
row is its current control state; checkpoints are historical evidence written
only by that same control boundary, never a second independently mutable ledger.
Owner/generation fences still apply before supervisor writes. Public session
import/commit rejects these sessions and any competing session for their task or
run. The database transaction includes the task mutation, event, snapshot/blob,
foreign-key-backed correspondence, and any request receipt.

Output bytes and observed counts keep their independent stream; counts in a
checkpoint describe its event instant and may lag later output. V2 retains the
existing diagnostic resource evidence inside its state blob. The
[diagnostic execution projection](artifacts/changes/diagnostic-resource-projection.md)
now reads an exact checkpoint into stable root-operation/resource identities,
descendant membership, owner generations and source-blob pointers. It is a
derived historical view, with digest-only argument evidence and root-scoped
outcomes; it is neither a v1 model/tool snapshot nor a recovery codec.
Preexisting diagnostic runs stay explicitly unbound (`session=null`) until the
trusted runtime explicitly [binds their current version](artifacts/changes/legacy-session-binding.md).
That transaction appends `task.session_bound` and starts canonical history at the
next task version. Earlier events and receipts retain their original bytes and
have no canonical checkpoint. A binding cannot replace an existing session,
transfer execution ownership or change uncertain capacity. Projections preserve
`legacy_untracked` where older runs have no resource inventory. Sequential-run
support, schema conversion and diagnostic-to-model activation remain unsupported.
Database format 2/runtime format 7 require stopped runtime processes and a
consistent pre-upgrade backup for rollback past that format boundary; explicit
binding added no format change. Runtime format 7 extends format 6 with optional
terminal/input state, preserving counter histories. Diagnostic projections now
include that terminal descriptor, process-resource relationship and exact user
input bytes/outcomes at the checkpoint; the resource list remains process-only.

An operation is an identified requested action. A tool operation belongs to the execution ledger. A model switch is a control operation with a separate lifecycle; `swap` and `swap_id` are v1 wire names for that same model-switch concept. An unqualified profile in the switch protocol means a model profile, not an execution or permission profile.

## Ownership and data flow

```mermaid
flowchart LR
    CLI[CLI] --> Loop[Runtime execution loop]
    Loop <--> State[Session state manager]
    State <--> DB[(Local database and content-blob store)]
    State --> Distill[Context distillation]
    State --> Project[Authorized context projection]
    Distill --> Project
    Project --> Out[Outbound request adapter]
    Out --> Model[Ephemeral LLM invocation]
    Model --> In[Inbound response adapter]
    In --> Loop
    Loop --> Gate[Policy and approval gate]
    Gate --> Broker[Tool executor and resource broker]
    Broker --> State
```

Centralized means one authoritative state-management boundary per runtime host. It does not require a cloud database, global service, or distributed deployment. Transactional records and referenced immutable blobs can occupy separate physical stores, provided committed snapshots cannot silently reference missing data.

The model is stateless from the harness's perspective. Inference can be nondeterministic and a provider may maintain caches internally; neither behavior gives the provider ownership of the task record. The next request must be constructible from authorized local state without relying on an unrecoverable remote conversation ID.

| Component | Responsibility |
|---|---|
| Session state manager | Versioned snapshots, atomic mutations, ordered events, operation identity, and model epochs. |
| Content-blob store | Immutable message bodies, tool arguments and results, checkpoint descriptors, and summary bodies with integrity digests. The v1 API calls these `Artifact` objects. |
| Context projector | Select permitted material and construct a bounded model view; exclude control secrets and private structural metadata. Elide eligible completed tool-result bodies before requesting distillation, and project the current working plan. |
| Distillation middleware | Produce and validate a derived working summary with source coverage and exact required-fact references. |
| Outbound adapter | Render the target model's request format, tool definitions, message roles, and token budget. |
| Inbound adapter | Assemble and validate responses, correlate tool proposals, reject obsolete output, and report usage. |
| Resource broker | Own live file, process, PTY, and external-session resources independently of inference calls. |
| Execution loop | Admit proposals through policy, perform state transitions, and decide whether another inference call is allowed. Return tool failures and rejected proposals to the model as observations; stop streaks of identical failing proposals. |

## Linux and macOS execution boundary

The first release targets Linux and macOS. The user selected native macOS tools,
including Xcode, with no required Docker or Linux VM on 8 October 2026. Native
macOS execution is therefore part of the product contract. The following is a
planning decision for the next diagnostic build, not an implemented backend or
an assertion that either platform's full execution profile has been validated.

Keep the existing Python/SQLite control and session core shared. Put OS-specific
launch, process/PTY handles, termination, service integration, and execution
restrictions behind platform implementations of the resource-broker boundary.
The shared core owns task/run/session identity, operation admission, events,
resource generations, cancellation intent, and result acceptance. Platform
implementations return observed outcomes and effective capabilities; they cannot
grant approvals, rewrite policy, or decide that a task is accepted.

A broker-owned resource needs a stable resource/operation identity, an owner
generation, a declared execution scope, and live control handles. Only durable
descriptors and observed state enter snapshots. A stop request is distinct from
confirmed scope termination; unavailable proof retains an explicit uncertain
state and capacity reservation. Process groups, saved PIDs, and parent exit
alone cannot establish arbitrary-descendant termination. Each supported native
profile must establish its own evidence for the promised scope.

Service integration must preserve the existing separation between dispatch and
run ownership: stopping dispatch does not silently terminate or relaunch tasks.
Restart can reconcile surviving owners and pending work; it cannot replay an
unknown effect. The user selected client closure while logged in as the first
installed-service scope on 10 October 2026. Full OS logout survival is outside
that scope. The [per-user service contract](artifacts/changes/native-service-preflight.md)
targets separate dispatcher and run jobs; launch/crash behavior still needs
native qualification before installation support. Read-only manager reachability
does not qualify that lifecycle or resource enforcement. Apple's
[launchd guidance](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html)
distinguishes per-user agents from system daemons and constrains daemonization;
the existing detached supervisor cannot simply be assumed compatible with either.

The [counter](artifacts/changes/fixed-counter-broker.md) and
[Git preparation](artifacts/changes/workspace-git-broker.md) broker slices bind
existing diagnostic root processes to this contract through a live run-lock
lease and the original claimed owner generation. They use the current trusted
diagnostic boundary and add no general command or model admission.
The [Linux descendant broker](artifacts/changes/descendant-lease-fencing.md) and
[owner-loss qualification](artifacts/changes/owner-loss-qualification.md) complete
F1 for the declared diagnostic resources. All of those handles explicitly reject
owner-loss recovery. F2 now binds new diagnostic sessions and event checkpoints
and projects their recorded operation/resource evidence. Explicit legacy binding
is also implemented. Their [integration qualification](artifacts/changes/session-integration-qualification.md)
completes F2 for the single-run diagnostic scope. F3's
[diagnostic PTY platform/service contract](artifacts/changes/pty-platform-contract.md)
now selects and probes native launch on explicit Mac/Linux test profiles while
retaining foreground dispatch. The Mac probe confirms that terminal EOF can
precede descendant completion; scope evidence stays separate. The
[durable PTY slice](artifacts/changes/durable-pty.md) now binds the live master to
the original run lease and owner generation, records bounded user input before
one write, and replays output with explicit gaps. Owner loss never recovers a
terminal or repeats unknown input. Its
[integration qualification](artifacts/changes/pty-integration-qualification.md)
completes F3 for the fixed diagnostic fixture, including repository-backed
concurrency and input/replay failure boundaries. General file/API resources and
any positive recovery codec require their own
implementation and qualification before being admitted.
Before broadening execution, select and
test native filesystem/network restrictions, credential and control-state
separation, descendant termination, and mandatory resource limits. Include a
native Xcode build/check fixture in macOS qualification. Required unavailable
controls reject the profile; passing direct-child tests cannot waive them.

Mechanism feasibility remains implementation work. Linux's
[cgroup v2 interface](https://docs.kernel.org/admin-guide/cgroup-v2.html)
provides process-subtree population reporting and termination controls to
evaluate alongside the existing subreaper. Apple's
[sandboxed helper guidance](https://developer.apple.com/documentation/xcode/embedding-a-helper-tool-in-a-sandboxed-app)
describes signed helper inheritance; it does not establish arbitrary-tool or
Xcode compatibility for this harness. Those are research inputs, not selected
or proven enforcement backends. Supported OS versions, CPU architectures, and
service/permission mechanisms must be pinned before their respective platform
builds and release qualification; none can be inferred from a moving CI runner.
The [platform decision](artifacts/changes/release-platform-decision.md) pins
them: macOS 26 and 27 on Apple silicon, Ubuntu 24.04 and 26.04 LTS on x86_64
and arm64, Seatbelt or bubblewrap/Landlock sandboxes under the same OS user,
and Linux limits through per-run systemd user units, with macOS limits
unsupported. Each mechanism still needs native evidence before admission.

## Canonical state contract

The envelope identifies `schema_version`, `session_id`, `task_id`, `run_id`, `state_version`, and `model_epoch`. Three separate sections carry the state.

The table below describes the v1 model-bearing contract. The diagnostic v2
envelope uses the same identity fields and three sections, with empty instruction
and conversation sections and the diagnostic event/state references described
above. It deliberately has no invented policy, workspace, budget, completion,
tool-registry or model-profile records. Its state blob records the actual
diagnostic profile, fixture configuration, workspace and ownership evidence.

| Section | Contents | Authority |
|---|---|---|
| `instructions` | Ordered, versioned `system` and `developer` instruction references with their source and authority. | Protected runtime/application configuration; a dedicated authenticated configuration operation changes them. |
| `conversation` | Ordered user, assistant, and tool records, source references, operation correlations, and an optional validated summary descriptor. | Evidence and conversational context; a record is not authorization. |
| `metadata` | Workspace, policy, contract, budget and model-profile references; operation ledger; resource registry; invocation references; swap state. | Runtime control state. Model output cannot directly overwrite it. |

The schema is the harness's internal standard, not a claim of an industry-wide interchange format. Model-specific formats exist only at boundary adapters and in explicitly scoped extension blobs. A canonical snapshot is an internal checkpoint; it is not the object blindly sent to an inference endpoint.

Bodies use content-blob references: immutable ID, SHA-256 digest, media type, and byte length. The v1 names `Artifact`, `artifactRef`, and the `artifacts` table refer to this storage primitive. An O1 task artifact is a separate output manifest with producing task/run/operation, creation time, and blob references. Retention of task outputs cannot directly delete blobs still referenced by snapshots, summaries, or recovery records. Snapshot rows have their own integrity digest and lifecycle. Missing or corrupted referenced bytes produce an explicit error.

The schema uses JSON Schema Draft 2020-12. The state manager validates more than JSON shape: record uniqueness, task and run ownership, sequence ordering, instruction provenance, source availability, operation-to-resource references, tool-call/result pairing, authorized transitions, and summary coverage. A shape-valid payload alone does not establish these cross-record or security properties. [JSON Schema specification](https://json-schema.org/draft/2020-12).

Mutations compare the expected state version. A model response additionally binds its invocation ID and model epoch. The adapter labels a response with those runtime-assigned values; it never trusts a model-generated epoch or task ID. Unknown schema versions and fields are rejected rather than dropped during migration.

Snapshot timestamps use a UTC wire format: `YYYY-MM-DDTHH:MM:SS[.fraction]Z`, with no fraction or 1–9 digits. This permits multiple textual representations of an instant; it does not claim one canonical timestamp spelling. Digests preserve the exact stored text. Calendar validation is independent of Python's ISO parser and checks date/time components without rounding fractional digits. Schema consumers must enable that validation as well as the lexical pattern; treating `format` only as an annotation is insufficient.

Raw credentials, bearer tokens, OS descriptor numbers, and serialized executable objects do not belong in the envelope. Credential access uses protected references. Provider-native opaque data remains an integrity-protected blob scoped to its originating model profile; it cannot become a portable instruction or approval.

## Instruction authority

The `system` tier comes from protected operator/runtime configuration. The `developer` tier comes from protected application configuration. Neither tier is populated automatically from a workspace file. Ordinary snapshot commits cannot add, remove, reorder, edit, or change the authority of these records. The future configuration boundary authenticates the user, records old/new content digests and instruction versions, audits the change, and invalidates in-flight projections before further inference.

Repository guidance, including an `AGENTS.md`, starts as untrusted source content. A user can explicitly adopt a particular file revision as task guidance through onboarding or instruction input. That action creates a provenance/authorization record binding the user's identity, task scope, path, and exact content digest. The selected text enters the conversation as `role=user, trust=user_instruction`, with that record as its source. It does not enter `instructions`, acquire system/developer priority, or grant execution permissions. Reading a file or approving a tool call is not authorization to adopt its contents as instructions. Changed file content needs a new adoption decision; otherwise it remains `untrusted_source`.

Direct user instructions also enter the conversation. Unadopted repository text, tool output, and generated summaries retain their source classification in the outbound projection. Classification labels such as `tool_output` are provenance, not authority to change policy. The current store validates shapes and freezes protected instructions, but does not implement adoption, configuration authorization, or a provider's priority mapping.

## Boundary adapters

Outbound means runtime to provider. Inbound means provider to runtime. Both boundaries operate on every invocation, and the swap coordinator also invokes them to validate a handover.

An outbound adapter consumes a canonical projection and a pinned model profile. Its profile records provider API and model versions, instruction-role mapping, prompt-template revision, tool argument and result mapping, supported content types, stop behavior, context and output limits, counting method, and any provider-scoped continuation requirements.

The profile also pins an evaluated harness configuration for its model: the
action interface (structured workspace tools, a shell tool, or both), the
working-plan setting, and the context-policy thresholds. Each choice cites a
recorded evaluation for that model on matched tasks of the intended class. A
controlled study found that these choices depend on the model and task type:
structured tools raised a weaker model's success, while a shell-capable model
worked effectively with a shell only at substantially lower cost, most clearly
on shell-centric tasks
([evidence brief](artifacts/changes/harness-design-evidence.md)). A
configuration evaluated for one model is therefore not inherited by another.
Any interface with a general shell tool is subject to the managed-edit limit in
the CLI specification's Contract (F2, H2, I1); a shell-only interface has no
managed edit path.

Model access uses one of three credential modes, recorded per run without
secret values: the user's API key, ChatGPT plan sign-in through OpenAI's
official flow, or an external agent's own sign-in. Keys and plan tokens stay in
the OS credential store or a documented protected file and reach only the
outbound adapter at dispatch; they never enter projections, snapshots, logs, or
exports ([credential design](artifacts/changes/credential-storage-design.md)).
The ChatGPT plan route constrains its profiles: Responses API only,
`store: false`, `stream: true`, full history in each request (which stateless
projections already supply), no `max_output_tokens`, an account-specific model
catalog, a persistent opaque host identifier, and usage-limit errors that pause
the run instead of switching to a metered key. maxcode never handles Claude account credentials; Claude
plans run only inside the user's unmodified Claude Code under the
external-agent adapter ([sign-in brief](artifacts/changes/provider-sign-in.md)).

The adapter cannot promote repository content, tool output, or generated summaries into system or developer instructions. Explicitly adopted project guidance remains at user priority. If the target cannot represent the required distinction, capability negotiation rejects that model profile. A compatibility mapping can use an explicitly tested encoding, but it cannot claim identical behavior merely because the target accepts the request.

Message formatting is model-specific. Hugging Face documents different chat control tokens and templates even for related models. Claude's Messages API uses a separate top-level system field, rather than a system role inside its messages list. These are examples of the differences the adapters handle. [Hugging Face chat templates](https://huggingface.co/docs/transformers/chat_templating), [Claude Messages API](https://platform.claude.com/docs/en/api/messages/create).

Prompt sensitivities are addressed through versioned templates and compatibility fixtures, not an assertion that every preference or behavioral difference is knowable. For local models, pin the tokenizer and template revisions. For hosted models, use an authoritative counting endpoint when available; otherwise declare the estimate and safety margin. Count the rendered request, tool schemas, wrappers, multimodal inputs, and reserved output. Reject or safely reduce optional context when the budget does not fit; never truncate policy or unresolved operations silently. Context selection can use local estimates of item sizes, but the final rendered request is counted with the profile's method before dispatch; if it does not fit, selection repeats with a smaller budget. When a provider reprices a whole request above an input size, the profile's usable window stays below that threshold unless its evaluation records a reason to exceed it ([evaluation plan](artifacts/changes/model-evaluation-plan.md)).

The inbound adapter buffers partial tool arguments until the response unit is complete and schema-valid. It normalizes content and stop reasons, stores native tool-ID mappings scoped to the invocation, and proposes canonical operations. The runtime assigns operation identity and rechecks policy before dispatch. Incomplete, malformed, unauthorized, or obsolete model output cannot execute a tool. A complete current-epoch proposal that names a tool outside the profile's interface, or whose arguments fail validation, is recorded as rejected and answered with a recoverable error result: the available tools for an unknown name, or the validation failure for invalid arguments. It does not end the run by itself; obsolete output stays fenced.

Some provider protocols require opaque or signed continuation blocks to be returned unchanged. Preserve such blocks for their declared native continuation path; do not translate or relabel them as another provider's reasoning. If an unfinished protocol turn cannot be represented safely for the target, finish it at the original boundary or block the switch. [Claude continuation block contract](https://platform.claude.com/docs/en/api/messages/create).

## Tool state and live resources

Lossless serialization applies to declared durable fields and referenced bytes: operation ID, tool and codec version, arguments, dispatch record, execution status, result or error, approval reference, owner generation, and resource references. It does not mean that a JSON document contains a running process, kernel open-file description, live socket, or remote transaction.

A model swap normally leaves the resource broker and workers running. The incoming inference sees an authorized view of the same operation and resource IDs. It can inspect an existing operation rather than requesting that operation to start again.

| Resource | During model replacement | After owner loss |
|---|---|---|
| Open file | Keep the live handle in its broker owner; preserve logical resource identity and descriptor. | Reopen only under a declared codec after validating object identity, content version, access mode, and offset. A replaced file is not silently treated as the old resource. |
| Process or PTY | Keep the supervisor's process/terminal-session identity and ownership generation. | Reconcile the actual execution scope. A PID or transcript alone is insufficient. |
| API session | Retain the runtime-owned client or service session; keep credential references out of prompts. | Reconnect or resume only if the protocol and remote state support it. Expired sessions and unknown requests require explicit handling. |
| Database transaction or lock | Preserve it only while its actual owner remains live and policy permits. | Treat as nonportable unless the service provides a tested recovery protocol. Do not recreate a lock from its name alone. |

On Linux, a file descriptor indexes a process's descriptor table and refers to an open-file description with its own offset and flags. The stored integer is therefore not a portable reconstruction of the live object. This motivates broker ownership and validated recovery descriptors. [Linux open documentation](https://man7.org/linux/man-pages/man2/open.2.html).

Each resource declares one recovery class: `retained_by_owner`, `reopen_with_validation`, `protocol_resume`, or `not_recoverable`. Recovery codecs are versioned, bounded, and do not execute arbitrary deserialized code. Protected protocol-session details remain in the credential or resource store, not a model-visible summary.

Existing tool completions are accepted using operation identity and worker ownership, even when their originating model epoch is old. They are different from late inference proposals, which are fenced. New proposals cannot acquire an already-owned conflicting resource or reuse an already consumed approval. Unknown external effects still require reconciliation. Stable IDs deduplicate a known operation; they do not solve semantic deduplication of every newly worded shell command.

## Staged context management

Context management keeps a run going when its history outgrows the target
window. In a controlled study of four models, runs without it lost an average
of 78.7% of SWE-Bench Verified tasks to window overflow at a 32k budget; every
managed policy lost none. Applying rule-based elision before LLM
summarization matched the other policies' success at the lowest mean cost for
every window size tested
([evidence brief](artifacts/changes/harness-design-evidence.md)). The built-in
agent therefore reduces each projection in two stages. Neither stage changes or
deletes stored records.

1. **Elision.** When the rendered request reaches the profile's soft
   threshold, the projector replaces eligible tool-result bodies in the middle
   region with deterministic stubs.
2. **Distillation.** If the request still reaches the hard threshold, the
   oldest middle-region records are covered by a validated summary as
   described in the next section.

The protected regions are the protected instructions, the task request,
adopted guidance, the current facts the projector must include (policy,
contract, approvals, and pending or uncertain operations and resources), and a
recent window of at least the last two complete model turns. Neither stage
removes them. The middle region is everything else.

Elision applies only to a bulky result body of a `succeeded` or `failed`
operation in the middle region; the profile pins the size that counts as
bulky. A stub keeps the operation ID, tool name, outcome, removed size, and a
reference to the retained source, and tells the model to re-read or re-run if
it needs the content again. A failed result's stub also keeps a bounded
excerpt of its error, so an unresolved failure stays visible (K2). The stub
text belongs to the profile's pinned prompt-template revision. Elision writes
no prose and so needs no summary validation; the projection manifest records
each elided record, so the request stays reconstructible (A4).

The source bytes stay in the content-blob store under the retention contract.
The first release gives the model no tool for retrieving elided content. In
the same study, such a recall tool was never called in 36 of 64 settings that
offered it and did not improve success over elision alone. Re-reading a file
or re-running a command remains the recovery path.

Thresholds and the recent-window size belong to each model profile's evaluated
harness configuration. The study used soft and hard thresholds of 0.60 and
0.85 of the usable window, budgeted the recent window at 0.30 with at least two
turns, and truncated single results at 24k characters. These are starting
values for evaluation, not normative constants. A single oversized result is
truncated in the projection with an explicit marker before either stage; its
full bytes stay retained. Runs record elision and distillation counts, peak
projected size relative to the window, and any dispatch blocked because no
compliant request fits. If no compliant projection fits after both stages,
dispatch is blocked with an explicit reason; silently truncating policy or
unresolved operations is never a fallback. A model switch uses the outcomes in
the switch protocol.

## Automatic context distillation

Distillation is the second context stage. It triggers when a projection still reaches the hard threshold after elision, or during preparation for a smaller target window. It uses the same provider, data-exposure, deadline, and budget controls as any other inference operation. It is not allowed to bypass limits in order to summarize.

A distillation output includes the task objective, applicable constraints, recorded decisions and supporting evidence, relevant artifacts and revisions, unresolved failures, pending work, and pointers to active operations. It summarizes observable records and explicitly recorded rationales; it does not reconstruct a model's hidden reasoning.

The summary descriptor records its covered task-event range, exact message source references, distiller profile, validation record, and content digest. `summary.required_fact_refs` is the historical evidence used at summary creation, not a cache of current authorization. The summary record is immutable under its ID. New source coverage, prose, or evidence requires a new summary ID and a validation record bound to that new record. Updating current policy, contract, or approval versions alone does not rewrite the stored summary or its validation reference.

Before inference, the projector reads one consistent current snapshot, resolves exact current policy/contract/approval records and operation/resource state, and includes the task-control delta after the summary's coverage through that snapshot's task cursor. The projection manifest records these current fact versions independently of the summary's historical references. Current protected facts override stale summary claims; if a contradiction cannot be safely represented, rebuild or omit the summary. Missing source/delta records or unavailable required facts block projection. Dispatch compares the projected state version and facts with current control state; relevant changes require rebuilding the projection. A prose summary never marks an operation complete or removes a pending approval.

Summary validation checks its creation-time sources, coverage, fact references, trust labels, and configured quality fixtures. Projection validation separately checks present authority, full delta coverage, contradictions, and token limits. Neither proves perfect semantic fidelity. If validation fails, retry within budget or fall back to selected original records plus current facts. If neither fits the target, use `blocked` before switch commit or `failed_after_commit` after commit, with reason `context_not_representable`; ordinary inference failure after an already completed switch belongs to the run.

Source history is retained according to the configured retention policy and pinned while required for a live recovery or summary validation. Distillation alone does not delete source records. Explicit deletion or privacy-driven retention removal invalidates any dependent summary or recovery claim as appropriate; a summary cannot be presented as recoverable evidence for deleted sources.

Refresh from source records rather than repeatedly compressing only the previous prose summary. A dispatch-ready manifest records summary coverage, selected message IDs, elided records and their stubs, deliberate source excerpts, task-event delta range, current exact fact references, target model profile, rendered-payload digest, counting method and outcome, and usage reservation. It prevents accidental double inclusion while permitting explicitly selected supporting excerpts. A preparation manifest can record an intentional tool/approval wait with null dispatch-only fields and `dispatchable=false`. It cannot authorize inference; rendering, counting, reservation, and revalidation are required before dispatch. The example is such a preparation manifest.

## Working plan

When a model profile enables planning, the built-in agent keeps a working
plan: an ordered list of steps, each `pending`, `in_progress`, or `completed`,
with at most one step in progress. The model replaces the whole list through a
runtime plan tool, which crosses the same admission and policy gate as any
other operation. The runtime stores each accepted list as an immutable plan
version linked to its operation, model epoch, and content digest. It projects
the current version fresh into each request instead of accumulating copies in
conversation history; superseded plan-tool results are eligible for elision.
Until a plan exists, the first request reminds the model to create one; the
model can skip planning for a single trivial step.

The plan is model-proposed working context with `model_output` trust. It has
no authority. Marking a step completed does not complete an operation, satisfy
a check, resolve an approval, or advance task state, and a plan cannot change
policy or instructions. Because the next request must be reconstructible from
local records (A4), the plan is runtime-owned state. It survives reconnection,
distillation, and model switches; an incoming model sees the same plan,
labeled with the epoch that produced it. Distillation can cite the plan as
pending work but does not rewrite it. The v1 schema's `metadata.plan` record
is described in [session inference](artifacts/changes/session-inference.md).

In the same study, planning raised the weakest model's SWE-Bench Verified
success by 11.6 points by keeping runs going long enough to attempt an edit. It
cut the two strongest models' cost by about 30% with small accuracy changes,
mostly by removing repeated post-edit verification; its value for the
intermediate model depended on the task type. The plan is therefore enabled by
default and recorded in each profile's harness configuration; a profile
disables it only with evaluation evidence.

## Model switch protocol

A switch is an idempotent control operation carrying the task, expected active run/session, target model profile, expected model epoch, and bounded wait policy. Its states are `requested`, `draining`, `preparing`, `committed`, `completed`, `blocked`, `aborted`, and `failed_after_commit`. The slot is scoped to the run session. `requested`, `draining`, `preparing`, and `committed` hold it; the other four states are terminal and release it atomically with their status/event. Terminal means this switch attempt has ended, not that the task or model work succeeded.

| From | Trigger and guard | To | Binding and slot |
|---|---|---|---|
| No active switch | Authorized request matches active run/session/epoch; compare-and-set claims the slot. | `requested` | Source binding; slot held. |
| `requested` | Admission fence is durably installed. | `draining` | Source binding; slot held. |
| `draining` | Admitted outgoing response is ingested or invalidated at a bounded boundary; undispatched proposals are fenced. | `preparing` | Source binding; slot held. |
| `preparing` | Target capabilities, projection or explicit tool-wait preparation, policy, budget admission, and cancellation guard validate against current state. | `committed` | Atomically target binding and epoch +1; slot held. |
| `requested`, `draining`, `preparing` | Capability/context/recovery precondition fails, or a phase deadline expires. | `blocked` | Source binding unchanged; slot released; inference fence remains until a recorded recovery decision. |
| `requested`, `draining`, `preparing` | Authorized abort or task cancellation wins. | `aborted` | Source binding unchanged; slot released; cancellation/fence remains. |
| `committed` | Revalidation and runtime re-entry succeed, including entry into a recorded tool/approval wait. | `completed` | Target binding retained; slot released; normal run gates apply. |
| `committed` | Re-entry or projection refresh fails, a bounded deadline expires, or cancellation wins before re-entry. | `failed_after_commit` | Target binding retained; slot released; no new inference until a recorded recovery decision. |
| Any terminal state | A further attempt is authorized. | New `requested` record | New switch ID, current expected run/session/epoch; never reopen the old record. |

Every failure records a reason and next actions. Before commit, `blocked`/`aborted` bind the source epoch/profile; `failed_after_commit` binds the target epoch/profile and retains the committed projection reference. It never means rollback. `completed`, `blocked`, `aborted`, and `failed_after_commit` cannot transition within the same switch ID. A switch-back therefore creates a new operation using the current target binding as its source. A failed switch's inference fence does not prohibit claiming a new switch slot; task cancellation or unresolved execution ownership still prohibits inference and can block another switch.

Slot ownership, phase deadlines, and terminal release are durable control facts of the future coordinator. Restart either resumes a known safe phase or ends it in the appropriate pre/post-commit failure state; it cannot leave an expired owner holding the slot indefinitely. Unknown commit outcome is resolved from the authoritative database before classifying failure. The current store can validate these snapshot states but cannot execute transitions or acquire/release slots.

1. **Validate admission.** Check identity, expected active run/session/epoch, target capability and data-exposure policy, budget, and unresolved recovery conditions. Persist the request and slot ownership atomically.
2. **Fence new outgoing work.** Stop admitting new inference and tool proposals from the outgoing model. Finish and ingest an already admitted response at the declared boundary, or invalidate its invocation after a bounded drain. Tool suggestions that had not been admitted before the barrier are marked `superseded` and preserved as history; they do not become new executable operations. Never dispatch a partially streamed tool call.
3. **Capture authoritative state.** Normalize any complete departing response through the inbound adapter and snapshot the state manager's records. Correctness does not depend on asking the departing model to serialize itself or produce a final summary. Persist active operation and resource descriptors without terminating their owners merely for a model switch.
4. **Prepare the target.** Build or reuse validated distilled context, include the uncovered task-event delta and exact current facts, and preserve tool-call/result protocol requirements. Render/count a ready request, or explicitly prepare a non-dispatchable wait for admitted tools/approvals under a compatible target profile. Revalidate when relevant state changes. An open tool turn can delay inference; it cannot be fabricated as completed. Undispatched suggestions remain not executed.
5. **Commit atomically.** Compare the expected epoch and relevant state versions, recheck cancellation and policy, and commit the target profile, incremented model epoch, checkpoint/projection references, and `model.changed` event together. The old profile is no longer eligible to propose actions.
6. **Re-enter the loop.** Revalidate the prepared state, refresh changed context, and register the target's next inference or explicit wait. Complete the switch and release its slot atomically with that decision. A fresh target invocation still needs the normal version, policy, cancellation, prompt, and reservation gates before dispatch. If re-entry cannot be established, record `failed_after_commit` and release the slot without admitting inference.

`committed` means the model binding changed. `completed` means handover preparation and runtime re-entry succeeded; it does not mean the coding task completed or that the target answered successfully. The first target invocation can separately fail, and that failure is recorded without pretending the switch never committed.

Before commit, a failed preparation leaves the source profile binding intact and reports the barrier state. Resuming source inference requires an authorized, recorded `resume` decision; it does not replay a cancelled request. After commit, `resume` revalidates the target, and changing back is a new recorded switch. Recovery reads durable state rather than guessing whether a provider accepted a request.

Cancellation and switch commit serialize on the task's control state. If cancellation wins, no target work is admitted. If the switch wins first, cancellation still prevents later dispatch and stops owned execution under the normal policy. Late outgoing inference output can contribute usage/audit evidence but cannot mutate active conversation or dispatch tools.

## Guarantees and release evidence

| Required guarantee | Explicit limit |
|---|---|
| Stable task, run-session, and live built-in run identity across model replacement. | A bounded planning pause or an unresolved tool wait can occur. |
| Exact preservation of declared durable records and integrity-checked referenced bytes. | Live resources need retained owners or tested recovery protocols. |
| Reconstructible context with protected facts, recorded elision stubs, and source-linked summaries. | Compression is semantically lossy; elided content can require a re-read or re-run, and different models can make different decisions. |
| One active model epoch per run session whose proposals can be admitted. | A remote obsolete request can continue computing or accrue usage after local cancellation. |
| No automatic replay of known uncertain operations. | No universal exactly-once guarantee for arbitrary external effects. |
| Measured reductions in unnecessary prompt duplication. | Incoming models can require fresh context and new tokens; cross-provider caches are not assumed portable. |

AT-23 through AT-28 in the CLI specification cover these contracts. Evidence includes schema and codec round trips, invalid payloads, authority preservation, prompt fixtures for two model profiles, lost and late responses, crash points around swap commit, active resource continuity, expired sessions, summary corruption, smaller context windows, elision under window pressure, working-plan continuity, and budget exhaustion.

Model swapping inside the built-in execution loop is part of the first release. An opaque external-agent session is not automatically an implementation of this contract. External session transfer requires explicit canonical import/export or an equivalent tested boundary; without it, the operation is reported unsupported. The normal external-agent run can still use its declared native capabilities without claiming portable internal state.
