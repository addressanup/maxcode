# Persistent Agent Workspace

**Historical draft.** The [CLI Coding Harness Specification](cli-coding-harness.md) now defines the current product and release scope. This document retains the earlier architecture and review history; its desktop-first scope and two-adapter commitment are superseded.

A local-first development workspace that combines a terminal, a built-in coding agent, and a persistent runtime for external coding agents. Tasks belong to the runtime. Closing a client does not discard a task or stop its execution while the runtime host and supervisor remain operational.

## Specification status

**Draft revision 0.2 · 7 October 2026.** This specification describes a proposed product. It claims no implemented behavior, passing tests, validated market demand, or completed formal verification.

Uppercase MUST, MUST NOT, SHOULD, and MAY carry the meanings defined by BCP 14. Lowercase uses have their ordinary English meanings. Each mandatory requirement below contains an explicit MUST or MUST NOT. [RFC 2119](https://www.rfc-editor.org/info/rfc2119/), [RFC 8174](https://www.rfc-editor.org/info/rfc8174/).

Requirements use EARS-style conditions, triggers, actors, and responses, with MUST as the imperative. This is an adaptation of the notation, not a claim of strict syntax conformance. The writing does not claim ASD-STE100 compliance. [EARS guidance](https://alistairmavin.com/ears/).

The requirements, their referenced contracts, and their acceptance criteria define the proposed release obligations. Assumptions, architectural choices, validation hypotheses, and performance targets remain provisional. Original requirement identifiers R-01 through R-15 are retained. R-16 through R-24 make previously implicit behavior explicit. The accompanying [review](specification-review.md) identifies substantive changes.

## Product concept

The initial user is an independent developer or small engineering team running several coding tasks across Git projects. The user wants terminal access and agent assistance while controlling execution, inference, credentials, and project files.

The product hypothesis is that terminals, agents, repositories, and review tools leave users to reconstruct task ownership and progress. A persistent task record connects the objective, workspace, runs, decisions, permissions, artifacts, and verification evidence. Pilot research must establish whether this reduces enough friction to justify another development tool.

### Core experience

1. The user creates a task with an objective, agent, permission profile, and acceptance contract.
2. The runtime prepares a separate workspace at an identified base revision.
3. The user starts a run. The supervisor owns its process and terminal session.
4. Clients show durable task state, terminal output, changes, and pending approvals.
5. After execution, the runtime captures a candidate artifact and evaluates its required checks.
6. The user reviews that exact candidate and its evidence, then accepts or requests changes.
7. The user separately requests integration into an identified target branch.

A user can reconnect from another device. A disconnected client displays its last observed state and observation time; it does not assert that a remote process is still running. A finished run, passing checks, user acceptance, and integration are distinct facts.

## Scope

### First release

- One persistent runtime on a user-controlled host.
- A desktop terminal workspace and a responsive browser client for monitoring, review, approvals, and cancellation.
- One built-in agent using a user-configured model endpoint.
- Two external agent adapters, provisionally Claude Code and Codex, subject to feasibility tests.
- Separate Git workspaces, persistent task records, retained events, explicit execution profiles, configurable checks, and manual acceptance and integration.

The first vertical slice uses a deterministic test process. The built-in agent follows once persistence and recovery work. Two adapters remain a proposed release commitment; they are not prerequisites for validating the foundation.

### Later releases

OpenCode and Pi adapters, assisted agent transfer, dependency-aware scheduling, cross-agent coordination, public harness extensions, multiple runtime hosts, organization policies, and native mobile applications.

### Exclusions

The first release does not promise autonomous company operation, identical agent capabilities, migration of hidden reasoning, exactly-once shell effects, universal crash recovery, automatic merge-conflict resolution, security isolation from worktrees, execution during host shutdown or suspension, or managed cloud execution. Remote review does not imply a full browser terminal or arbitrary remote filesystem access.

## Assumptions

| ID | Provisional assumption | Consequence |
|---|---|---|
| A-01 | Initial projects use Git. | Workspace creation and integration depend on Git operations. |
| A-02 | The first runtime host runs Linux. | Desktop client platforms are separate choices; other runtime hosts require separate validation. |
| A-03 | Users configure model credentials. | Managed inference billing is outside the release. |
| A-04 | Remote access uses a private network or authenticated tunnel. | Public discovery is unnecessary; application authorization is still required. |
| A-05 | A small team implements the product. | Reliability takes priority over interface breadth and adapter count. |

## Terms and records

| Term | Meaning |
|---|---|
| Task | A durable objective with a versioned acceptance contract and one assigned workspace. |
| Run | One execution attempt by one agent, belonging to exactly one task. |
| Runtime API | The service that authorizes requests and manages task state. |
| Supervisor | The service that owns execution processes, PTYs, launch identities, and termination. |
| Workspace | Mutable project files assigned to a task; separate files do not imply a security boundary. |
| Artifact revision | An immutable, identified snapshot of the source content proposed for review and integration. |
| Acceptance contract | The versioned objective, required checks, check definitions, and declared verification inputs. |
| Check result | Evidence for one check, artifact revision, and acceptance-contract version. |
| Acceptance | A user's recorded decision about a specific artifact and its verification evidence. |
| Integration | Applying accepted source changes to a specified target branch. |
| Checkpoint | Agent-specific stored progress; its recovery capability depends on the adapter. |
| Execution profile | The effective filesystem, network, process, credential, and tool-control boundary. |
| Transfer package | Explicit context prepared for another agent; deferred from the first release. |

A task can have several sequential runs. Reattaching to an existing live agent execution preserves its run ID. Launching a new agent execution, including agent-native resume after exit, creates a new run ID linked to the prior run and recovery attempt. Tool subprocesses remain part of their parent execution scope.

## Mandatory requirements

The host, storage, and required services are assumed operational except where a requirement explicitly covers their failure. Contract sections below define terms and failure behavior used by these requirements.

### Original requirements with clarified wording

| ID | Classification | Requirement |
|---|---|---|
| R-01 | Functional | When a client disconnects, the supervisor MUST retain ownership of each running agent and its PTY and MUST NOT terminate a run solely because of that disconnection. |
| R-02 | Functional | When a task is created, the runtime MUST assign it a distinct workspace identity and MUST prevent execution until that workspace is ready at the recorded base revision. |
| R-03 | Reliability | Before acknowledging a durable event or successful control mutation, the runtime MUST persist its authoritative record according to the declared durability contract. |
| R-04 | Functional | When an authorized client reconnects with a valid retained cursor, the runtime MUST return subsequent retained events in task-sequence order. |
| R-05 | Functional | When an adapter is registered or a run is prepared, the runtime MUST record its version, declared capabilities, and capabilities effective for that run. |
| R-06 | Functional | When a run reaches a confirmed terminal state, the runtime MUST record an outcome for every required check under the verification contract. |
| R-07 | Functional | If any required check is absent, pending, failed, unresolved, or stale for the current candidate and contract, the runtime MUST prevent acceptance. |
| R-08 | Security | If an operation requires approval at an enforceable boundary, the execution service MUST prevent its dispatch until matching valid authorization exists. |
| R-09 | Security | When a control or data-access request arrives, the runtime MUST authorize its identity, action, and resource scope and MUST reject invalid, expired, revoked, or insufficient authorization. |
| R-10 | Reliability | When the runtime restarts, it MUST reconcile recorded execution with supervisor evidence before issuing recovery or replacement launches. |
| R-11 | Functional | When a duplicate mutation request arrives within its supported idempotency scope, the runtime MUST return the recorded operation or result without creating another mutation. |
| R-12 | Functional | When the built-in agent requests inference, it MUST use the configured endpoint without a mandatory product-vendor inference relay. |
| R-13 | Security | The credential service MUST store configured secret values outside authoritative task and control records and MUST restrict credential access to authorized consumers. |
| R-14 | Functional | When an authorized cancellation request arrives, the supervisor MUST record cancellation intent and initiate the termination protocol for the selected run. |
| R-15 | Functional | When a changed candidate or acceptance contract is observed, the runtime MUST invalidate current acceptance eligibility before accepting or integrating that candidate. |

### Additional requirements

| ID | Classification | Requirement |
|---|---|---|
| R-16 | Reliability | While a run can execute, the runtime MUST admit at most one execution instance and one active supervisor owner for that run and MUST reject stale ownership generations. |
| R-17 | Functional | While a runtime-controlled writer holds a task workspace, the runtime MUST prevent another independently controlled writer from acquiring that workspace. |
| R-18 | Reliability | If a launch or external operation may have executed and its outcome is unknown, the runtime MUST block automatic replay until reconciliation establishes a safe outcome or an authorized user explicitly resolves the uncertainty. |
| R-19 | Functional | When acceptance is requested, the runtime MUST atomically validate and record the authorized review decision against the current candidate, acceptance contract, and complete passing evidence. |
| R-20 | Security | When approval consumption, revocation, cancellation, or execution dispatch compete, the execution service MUST serialize their authorization decision according to the dispatch contract. |
| R-21 | Functional | If a cursor cannot be replayed, the runtime MUST return an explicit recovery response that supports a consistent snapshot and continuation cursor. |
| R-22 | Functional | When integration is requested, the workspace manager MUST bind it to the accepted candidate and expected target revision and MUST refuse an unexpected target revision or unverified resulting source tree. |
| R-23 | Security | The runtime and clients MUST expose effective enforcement limits and MUST NOT claim controls that the selected adapter or execution profile can bypass. |
| R-24 | Operational | Before execution is enabled, the runtime MUST publish its effective retention and resource limits and MUST handle exhaustion and deletion according to the retention contract. |

## Execution and persistence contracts

### Task creation and workspace preparation

Creation is a durable control operation. Its initial response identifies the task, workspace, and provisioning state. It does not report a running agent. Workspace state is `preparing`, `ready`, or `failed`; failures retain diagnostics and permit an explicit retry.

The requested base resolves to an immutable commit at creation. Uncommitted changes in the user's existing checkout are not silently imported. The workspace has a distinct directory and branch or equivalent task-specific reference. Workspace creation is itself reconciled after a crash; retries do not allocate a second task or discard partial work.

One runtime-controlled writer owns a task workspace at a time. A writer can be an agent run or a supervised manual terminal session. Agent input remains part of its existing run. A second agent run or independent manual shell waits or receives `workspace_busy`. Host tools outside runtime control can still modify files; that limitation is reflected in revision validation.

Workspace cleanup is an explicit operation. It preserves unintegrated changes unless the user requests their deletion. Ending a run or closing a client does not delete its workspace.

### Launch and ownership

Before dispatching a launch, the runtime persists the run ID, launch token, requested profile, and intended supervisor ownership generation. The supervisor deduplicates a repeated launch token and provides process identity evidence sufficient to distinguish a current process from a reused PID.

The system reconciles the interval between launch intent, process creation, and confirmation. If a process might have started but cannot be identified, its run becomes `interrupted`; the system does not create a replacement simply because a response was lost. A lease timeout by itself is insufficient evidence that an earlier process has stopped. Replacement requires fencing the old execution boundary or confirming termination.

The supervisor owns the PTY and execution scope independently of the desktop, browser, and API connection. Restarting the API can reattach to a surviving supervisor. Supervisor failure has a separate recovery policy; process survival or safe adoption is not assumed.

### Durable state and output

The proposed minimum durability level covers committed control state across runtime and supervisor process crashes. The release configuration also declares whether OS-crash and power-loss durability are supported and tested. Continued execution during a powered-off host is excluded regardless of storage durability.

Authoritative state changes and their durable control events commit atomically. A successful mutation response refers to that committed state. If storage cannot commit, the service returns a storage error rather than a successful durable acknowledgment.

Terminal output is a separate retained stream with run identity and byte or chunk offsets. A live output chunk is not implicitly a durable control event. The interface distinguishes live delivery from persisted replay and displays explicit gaps when bytes are unavailable. The supervisor uses a bounded spool during API outages. Buffer exhaustion has a declared behavior and does not silently imply full transcript retention.

Storage failure blocks new launches and newly authorized managed operations. Existing external processes can continue under their declared execution profile; their effects are not made transactional by the task store. Cancellation remains available as an emergency action when persistence fails, with a non-durable acknowledgment and explicit uncertainty until reconciliation.

### Idempotent mutations

An idempotency record binds a key to the authenticated principal, operation kind, resource scope, and canonical request digest. Reusing a key with different content returns `idempotency_conflict`. Authorization is rechecked on replay; a recorded result does not bypass revoked access.

The key reservation, durable operation identity, and initial state change commit together. Concurrent duplicates return the same operation ID and resource IDs. An operation still in progress returns that recorded operation's status; it does not start a competing action. Workspace and process side effects are reconciled using their operation identities.

The effective retention policy specifies how long keys remain usable. Within that period, duplicates remain recognizable across restarts. Once a key expires, the API rejects it as expired using an enforceable expiry scheme; it does not silently reinterpret an old request as new. Verifiable expiry carried by server-issued keys or retained tombstones are candidate mechanisms. Deleting an opaque key record alone cannot enforce this promise. Active and uncertain operations retain the identity needed for reconciliation.

This contract applies to runtime requests. It does not promise exactly-once execution of shell commands, model requests, network effects, or agent-native recovery.

### Recovery and cancellation

Reconciliation distinguishes a confirmed live execution, a confirmed exit with evidence, a launch known not to have occurred, and an unknown outcome. Unknown state remains `interrupted` and retains its workspace reservation until the ownership risk is resolved.

Cancellation records intent before requesting a graceful stop, then escalates after a finite configured timeout using the supported execution boundary. A successful request means cancellation was requested. `cancelled` means the supervised execution scope is confirmed stopped. Failure to confirm termination leaves the run `stopping` with an explicit termination error; loss of reliable ownership evidence makes it `interrupted`.

The execution profile identifies whether descendants are contained and terminable. The system does not report complete termination after observing only a parent exit while known descendants remain. A failed agent with surviving children enters cleanup with a recorded failure cause; its run is not terminal until the declared scope is stopped. Cancellation cannot reverse already executed external effects.

Retry policies specify eligible failures, an attempt limit, per-attempt timeout, and total deadline. Inference retries do not replay completed tools. Recovery distinguishes transcript access, process reattachment, native agent resume, and checkpoint reconstruction. Available recovery actions identify which form they provide.

## Verification and acceptance contracts

### Artifact identity

An artifact revision identifies immutable source content, not merely the workspace's Git HEAD. Its manifest includes tracked modifications, additions, deletions, included untracked files, file modes, and symlink targets. The capture policy declares treatment of ignored files, submodules, large-file content, and generated inputs; unsupported inputs prevent a claim of complete verification.

The capture process establishes a consistent source snapshot or returns `unresolved`. It does not rely on a filesystem watcher as proof of immutability. Checks run against that snapshot or a disposable copy whose input identity is verified. Check-generated output does not mutate the candidate; if a check changes source inputs, its result cannot pass for the original candidate.

Managed edits mark current acceptance stale before mutation. Unmediated host edits are detected at synchronization boundaries, including review, acceptance, and integration. Clients show the last observed workspace revision and freshness. Acceptance always names the immutable candidate; it never labels arbitrary current working-directory bytes as verified. Instant detection of all external filesystem edits is not promised.

### Acceptance contract and check execution

Each contract version records the objective, check IDs and definition digests, required flags, commands or evaluator identities, timeouts, expected outcomes, and verification inputs. Toolchain and dependency identifiers are recorded where available. Relevant environment or input changes require new evidence under the declared check policy; a source hash alone does not make an environment reproducible.

Only an authorized user can change the required-check set or protected check definitions. Such changes produce a new contract version and invalidate current acceptance. An agent can propose changes but cannot silently remove a failing check, rewrite its authoritative result, or mark its own task accepted. Changes to test files and check-sensitive project scripts remain visible in review; passing checks are evidence for the declared contract, not proof of every aspect of the objective.

When an execution ends, each required check receives a recorded outcome. Checks execute only when a stable candidate and the necessary permissions are available. A missing tool, timeout, interrupted check process, unavailable dependency, unsafe execution context, or absent candidate yields `unresolved` with a reason. A completed evaluation that violates the expected result yields `failed`.

Check processes receive their own declared execution and credential scope. A test command is executable project content and does not gain broader access merely because it is an acceptance check. Check process exits and evidence are recorded by the runtime, not taken solely from an agent's report.

Tasks can be created without required checks for exploration. Under this proposed revision, they remain unaccepted until at least one required check is configured and passes. A manual-only acceptance mode is not assumed.

### Review and acceptance

Verification state is `unchecked`, `checking`, `passed`, `failed`, or `unresolved`. `passed` requires a nonempty required-check set and passing results for the same candidate and contract. Stale historical results remain visible but do not contribute to the current state.

Task acceptance is separate: `unaccepted` or `accepted`. An acceptance request includes the expected task version, artifact revision, contract version, and evidence-set identity. The runtime atomically checks those expectations, authorization, and verification eligibility before recording reviewer identity and time.

Run writers and unresolved execution ownership block acceptance while the current candidate may still change. An artifact or contract change clears current acceptance and sets current verification to `unchecked`, preserving earlier decisions as history. A cancelled or failed run can still leave useful changes; those changes require stable capture, checks, and explicit review like any other candidate.

### Integration

Acceptance does not mutate the target branch. Integration is a separate user-requested operation binding the accepted candidate, target repository, branch, and expected target commit. It records the resulting commit or an explicit failure.

If the target moved, integration stops without overwriting that update. If a merge, rebase, cherry-pick, conflict resolution, or hook changes the resulting source tree, that result becomes a new candidate requiring checks and review. A clean merge alone is not evidence that the combined result passed.

The first implementation can support a narrower integration method, such as fast-forwarding an approved candidate, and declare other methods unavailable. Unrelated working-directory changes are not discarded. Remote pushing and deployment are separate effects outside this integration contract.

## Authorization and adapter contracts

### Trust boundary

Project files, agent messages, terminal output, and generated artifacts are untrusted inputs. They do not grant runtime permissions. Users authorize operations through the control plane; execution identities receive only their declared capabilities.

Enforced profiles protect the control store, approval authority, check-result authority, and credential service from agent writes. Agents do not inherit a general runtime administration token. Repository text cannot change the model endpoint, permission profile, required checks, or approving identity.

The host administrator is trusted. A compromised host or an explicitly trusted external agent with equivalent host access can bypass controls outside the declared boundary. The interface exposes this limitation. Managed tool routing alone does not sandbox a shell command's descendants or constrain every action inside an approved script.

### Execution profiles

| Profile | Effective guarantee |
|---|---|
| Managed | The built-in harness routes supported operations through the permission and approval service. Each tool declares the access granted to its implementation and descendants. |
| Sandboxed external | An external agent runs within a tested filesystem, network, process, and credential boundary. Per-tool approval is claimed only if interception is enforceable. |
| Trusted external | The agent receives declared host access. The interface identifies the controls it can bypass, including any ability to affect task records or credentials. |

Git worktrees separate working files but share repository facilities such as some references and configuration. Their use does not establish a security boundary. Sandboxed access to shared Git metadata therefore needs an explicit design. [Git worktree documentation](https://git-scm.com/docs/git-worktree).

### Approval and dispatch

An approval binds the run, operation ID and canonical digest, scope, permission-policy version, approving identity, expiry, and consumption state. Its description makes the authorized operation understandable to the user.

Operation identity includes relevant arguments, working directory, resource identities, and credential references. If approval depends on file content or a resolved target, the execution service preserves that binding until dispatch or rejects the changed operation. A digest of command text alone does not constrain what a mutable script will do.

Approval states are `pending`, `granted`, `rejected`, `expired`, `revoked`, and `consumed`. The execution service checks validity at dispatch, not only when a user clicks approve. An agent cannot approve its own request using its execution identity.

The dispatch commitment is the serialized decision that validates the current run and policy, consumes a one-use approval when required, and durably records dispatch intent. It occurs at the enforcing executor immediately before release for execution; an operation merely waiting in a queue has not passed this decision. Cancellation or revocation that wins before this point prevents dispatch. If dispatch wins first, later cancellation requests termination but cannot promise that no effect occurred. A consumed approval cannot authorize another attempt.

A crash between dispatch commitment and an observable effect produces an uncertain outcome. Consumption does not prove that an operation ran. The system reconciles that operation before any replay; a user-authorized retry receives a new operation identity and, where required, a new approval.

Rejection or expiry denies the pending operation and returns a structured result to the agent. It does not itself cancel the run. If clock validity is uncertain after restart, pending grants are revalidated or invalidated rather than silently extended.

### Credentials and remote requests

Task configuration stores credential references rather than secret values. The credential service grants scoped access to the intended run or check process. Runtime-owned exports, diagnostics, launch metadata, and control events exclude configured secret values. Known-secret filtering applies to captured output where practical, but external agents can emit secrets; full transcript secrecy is not guaranteed.

Remote transport protects confidentiality and integrity. Every API request and stream subscription has an authenticated principal and resource authorization. Persistent connections enforce authorization expiry and revocation within a declared, tested bound. Private-network membership alone does not authorize a request. Browser origin and cross-site request protections apply to the chosen session mechanism.

The built-in agent uses the endpoint selected by an authorized user. Direct connection describes the network route, not the endpoint operator's privacy or retention policy.

### Adapter capabilities

Each adapter records its adapter version, agent version, launch mode, and declared support for structured events, input delivery, cancellation, native resume, checkpoints, tool interception, usage reporting, and artifact extraction.

Each capability has `supported`, `unsupported`, `conditional`, or `unknown` status, with conditions and limitations. Effective support is constrained by the selected execution profile and tested combination. Unknown capability is unavailable for actions that depend on it. An installed agent update does not silently inherit old compatibility evidence.

Adapter cancellation describes agent-native graceful cancellation. Supervisor termination is a separate runtime capability: every admitted run exposes the R-14 stop control, including when native cancellation is unavailable. The supervisor reports confirmed termination or the explicit inability to confirm it under the selected profile.

External agents are not assumed to share the built-in agent's inference route or approval semantics. Terminal parsing can provide progress hints; it is not authoritative evidence of tool interception, successful verification, or safe termination.

## Event and retention contracts

### Event delivery

Task events have unique event IDs and monotonically increasing sequence numbers within a task. There is no cross-task ordering guarantee. Delivery can repeat events; clients deduplicate by event ID and apply sequence order. Run identity is nullable for task-level events.

A reconnect response identifies the replay range and continuation cursor. A snapshot contains task state and a cursor from the same committed view; events after that cursor can then be replayed without a gap. An expired cursor produces `snapshot_required`, including the earliest retained boundary. A cursor from the wrong task, a future position, or an unsupported format produces a distinct invalid-cursor error.

Unsupported protocol or event-schema versions produce an explicit compatibility error. Clients do not invent state transitions from payloads they cannot interpret. Output stream offsets and control-event cursors are separate identifiers.

### Retention and exhaustion

Before a pilot, the release configuration sets explicit defaults for control-event retention, terminal-output storage, artifact retention, idempotency-key validity, concurrent runs, disk reservations, spool limits, and cancellation deadlines. Limits are visible and configurable within supported ranges. Exact values await workload measurements.

Retention cannot discard records needed to reconcile active or uncertain operations. Pruning replay history preserves a consistent snapshot and retention boundary. Pruning output records a visible gap. Pruning the current candidate or its evidence clears current acceptance eligibility before removal. Historical decision metadata can remain under the retention policy, but unavailable artifacts cannot be newly accepted or integrated.

When capacity is insufficient, new work receives an explicit capacity error. Spool exhaustion applies the profile's declared policy, such as dropping output with a recorded gap or stopping execution with a reason. If it cannot persist a gap immediately, the supervisor retains a loss marker when possible and reports uncertainty on recovery. It does not claim complete output capture.

Deletion identifies which task records, output, artifacts, and workspaces are removed. Active execution is stopped and confirmed before its workspace can be removed. Unknown outcomes block automatic cleanup. Backup copies and external logs have separately declared retention; deleting a task does not imply their erasure.

## Behavior model

### Run states

`queued`, `starting`, `running`, `waiting_approval`, `stopping`, `finished`, `failed`, `cancelled`, and `interrupted`.

`starting` covers the interval between committed launch intent and confirmed process ownership. `waiting_approval` means progress requires an enforceable pending decision; it does not assert that every operating-system thread is suspended. `interrupted` means execution or ownership needs reconciliation and does not assert that all processes have stopped.

| Current state | Trigger and guard | Recorded action | Next state |
|---|---|---|---|
| Queued | Workspace, adapter, profile, capacity, and ownership are ready | Commit launch intent and token | Starting |
| Queued | Cancellation wins before launch commitment | Cancel without launching | Cancelled |
| Queued | Preparation fails permanently | Record actionable failure | Failed |
| Starting | Supervisor confirms the expected execution | Record ownership evidence | Running |
| Starting | Launch is confirmed not to have succeeded | Record launch failure | Failed |
| Running | Progress requires an enforceable approval | Record pending operation | Waiting approval |
| Waiting approval | Valid approval wins dispatch decision | Consume approval and dispatch | Running |
| Waiting approval | Rejection, revocation, or expiry prevents dispatch | Deny operation and notify agent | Running |
| Running or waiting approval | Normal agent exit and execution-scope completion are confirmed | Record exit outcome | Finished |
| Running or waiting approval | Execution scope has stopped with a confirmed failure | Record failure evidence | Failed |
| Running or waiting approval | Agent failure leaves known descendants executing | Record failure and begin cleanup | Stopping |
| Starting, running, or waiting approval | Authorized cancellation wins | Block further dispatch and request termination | Stopping |
| Stopping | Entire declared execution scope is confirmed stopped or launch is confirmed prevented | Record the outcome for the committed stop cause | Cancelled for cancellation; failed for failure cleanup |
| Stopping | Termination deadline passes without confirmation | Record termination failure | Stopping |
| Any execution state | Reconciliation cannot establish ownership or outcome | Block replacement and replay | Interrupted |
| Interrupted | Existing live execution and ownership are safely re-established | Record reconciliation evidence | Running, waiting approval, or stopping, according to durable intent |

If a previously interrupted execution is confirmed stopped, its record retains `interrupted` status and records `execution_confirmed_stopped`, reconciliation evidence, and remaining effect uncertainties. It can then release its workspace reservation. A subsequent resume or retry is a new run. Terminal states do not restart in place. R-06 applies when termination is confirmed; while termination is uncertain, checks that need a stable workspace remain unresolved.

Normal exit racing cancellation is ordered by the durable control decision and observed execution evidence. A run already recorded as finished is not relabeled cancelled by a late request. A cancellation recorded before confirmed exit retains the cancellation outcome even if the process later exits with code zero.

A stop records its cause. A later duplicate or cancellation request does not rewrite an already committed failure-cleanup cause. Both causes block further tool dispatch, and both retain termination errors until the execution scope is confirmed stopped.

## API examples

Examples illustrate record shapes; they are not a complete API schema. IDs and digests are placeholders. Canonicalization, field constraints, authentication transport, and error status mappings remain API design work.

### Task creation

```json
{
  "idempotency_key": "request-123",
  "repository_id": "repo-01",
  "objective": "Add password reset",
  "agent_profile_id": "agent-01",
  "permission_profile_id": "sandbox-01",
  "base_revision": "git-commit-id",
  "acceptance_checks": [
    { "check_id": "unit-tests", "definition_version": 3, "required": true },
    { "check_id": "type-check", "definition_version": 1, "required": true }
  ]
}
```

The response identifies `operation_id`, `task_id`, `workspace_id`, `workspace_state`, and `task_version`. The server resolves check versions into immutable definitions and assigns an acceptance-contract version. Starting execution is a separate idempotent mutation.

### Event envelope

```json
{
  "schema_version": 1,
  "event_id": "event-123",
  "task_id": "task-01",
  "run_id": "run-01",
  "sequence": 42,
  "type": "approval.requested",
  "timestamp": "2026-10-07T09:00:00Z",
  "payload": { "approval_id": "approval-01" }
}
```

### Acceptance request

```json
{
  "idempotency_key": "request-accept-123",
  "task_id": "task-01",
  "expected_task_version": 12,
  "artifact_revision": "artifact-sha256-example",
  "acceptance_contract_version": 2,
  "evidence_set_id": "evidence-07"
}
```

Reviewer identity comes from authentication rather than a caller-supplied identity field. A stale expectation produces `revision_conflict` or `contract_conflict` without accepting another revision.

### Errors

Errors include a stable code, readable explanation, operation ID when allocated, and retry classification. Categories cover invalid input, unauthorized access, permission denial, unavailable capability, incompatible schema, workspace failure, launch failure, inference failure, storage failure, capacity exhaustion, failed checks, stale revision, expired idempotency key, required snapshot, and unknown execution outcome.

Retry classification distinguishes `never`, `after_correction`, `bounded_retry`, and `reconcile_first`. A client never treats `unknown_execution_outcome` as a generic instruction to resubmit an effect.

## Architecture

| Component | Responsibility |
|---|---|
| Desktop client | Terminal display and input, task navigation, diffs, review, and control requests. |
| Browser client | Authenticated monitoring, review, approvals, and cancellation. |
| Runtime API | Authorization, durable control mutations, state snapshots, and event delivery. |
| Process supervisor | PTY ownership, launch deduplication, ownership evidence, execution-scope monitoring, and termination. |
| Task store | Tasks, runs, operations, events, approvals, contracts, evidence, and acceptance decisions. |
| Workspace manager | Workspace preparation, writer coordination, immutable artifacts, and integration. |
| Built-in harness | Direct inference, managed tool requests, context preparation, and checkpoints. |
| Adapter service | Versioned external-agent launch and capability negotiation. |
| Check runner | Scoped execution of protected check definitions against identified artifacts. |
| Credential service | Secret storage and scoped credential delivery. |

### Proposed decisions

| ID | Proposed choice | Reason and remaining validation |
|---|---|---|
| D-01 | Separate supervisor ownership from both clients and API sessions. | Allows client closure and API restart without transferring process ownership to a window. Validate supervisor failure separately. |
| D-02 | Use transactional local storage for one runtime host. | Supports atomic control records without a distributed database. Select and test the database and durability configuration. |
| D-03 | Use worktrees for edit separation and an additional boundary for security. | Shared repository metadata and process access need profile-specific controls. |
| D-04 | Use private authenticated remote access. | Avoids public discovery while retaining application authorization. |
| D-05 | Keep harness internals replaceable and defer a public extension system. | Allows implementation changes without committing to unstable public contracts. |

If SQLite is selected, journal and synchronization settings affect which crashes can lose committed transactions. The implementation records the chosen settings and tests the promised failure class; selecting a transactional database alone does not settle the durability contract. [SQLite synchronization documentation](https://sqlite.org/pragma.html#pragma_synchronous).

## Safety properties and formal modeling

These are proposed invariants, not verified results.

| ID | Property |
|---|---|
| S-01 | Client disconnection alone never requests agent termination. |
| S-02 | Each run has at most one active execution instance and supervisor owner. |
| S-03 | A restricted managed dispatch has matching valid authorization at its dispatch commitment. |
| S-04 | Acceptance requires every required check to pass for a nonempty current contract. |
| S-05 | An approval authorizes only its bound operation and cannot be consumed twice. |
| S-06 | An uncertain effect is not automatically replayed. |
| S-07 | Acceptance binds the reviewed artifact, checked artifact, contract, and evidence set. |
| S-08 | Runtime-controlled writers do not concurrently own the same task workspace. |
| S-09 | Integration never silently replaces an unexpected target revision. |

### Model scope

Use a small TLA+ model with two clients, two tasks, two runs, and two possible supervisor incarnations on one host. Two incarnations represent restart and stale ownership, not a second runtime host. Include a bounded set of operations, artifact revisions, contract versions, approval states, and check outcomes.

Represent durable and volatile state separately. Model launch intent, process dispatch, lost acknowledgment, client disconnect, API crash, supervisor crash, reconciliation, approval grant and consumption, cancellation, expiry, revocation, source changes, checks, and acceptance. Model competing ownership claims explicitly rather than making single ownership true solely by variable type.

Initially no execution is active, no approval exists, and no task is accepted. Check S-02 through S-08. S-01 and S-09 also need implementation tests; integration can be added to a later model. Record model bounds, tool version, invariant definitions, explored states, and counterexamples. A deliberately weakened guard should produce a counterexample for the corresponding property.

TLC explores the specified state model; a passing bounded run is evidence about that model, not proof of operating-system behavior or implementation correctness. [TLC documentation](https://docs.tlapl.us/using:tlc:start).

### Liveness assumptions

With operational services, available storage and capacity, reachable dependencies, finite configured timeouts, and fair scheduling:

- An authorized queued run eventually starts or receives an explicit failure.
- Cancellation eventually confirms termination or reports an inability to terminate.
- An authorized reconnect eventually returns retained events or a snapshot recovery response.
- Each initiated check eventually records a result or an unresolved outcome.

No liveness claim guarantees that an agent achieves its coding objective. A user withholding an approval can legitimately block progress. Safety checks and liveness checks are separate verification activities.

## Verification and traceability

No test below is claimed to have run. Each release result records product and adapter versions, execution profile, host configuration, preconditions, steps, observations, evidence, and pass or fail. Applicability is determined by the declared feature scope; an unsupported advertised requirement is a release failure, not an automatic exemption.

| Test | Requirements | Required evidence and failure cases |
|---|---|---|
| T-01 Close and reconnect | R-01, R-04 | Close every client, including during pending approval. Confirm the same process continues; reconnect and replay without duplicate state application. |
| T-02 Workspace separation | R-02, R-17 | Two tasks edit the same source path in different workspaces. A competing writer for one task is rejected or queued. Failed preparation never launches an agent. |
| T-03 Verification validity | R-06, R-07, R-15, R-19 | Failed, missing, timed-out, empty, unavailable, and stale checks prevent acceptance. Dirty, untracked, mode, contract, and protected-input changes invalidate eligibility. |
| T-04 Authorization and approval races | R-08, R-09, R-20, R-23 | Reject invalid identities, self-approval, expired or revoked grants, altered operations and bound resources, duplicate consumption, and dispatch that loses to cancellation. Exercise each supported boundary. |
| T-05 Crash and durability | R-03, R-10, R-18 | Inject failures before and after commit, launch, dispatch, and acknowledgment. Recover acknowledged records within the declared durability class. Unknown effects never replay automatically. |
| T-06 Duplicate controls | R-11 | Concurrent identical create, start, approve, accept, cancel, and integrate requests return one operation. Changed content conflicts. Expired keys cannot create another effect. |
| T-07 Direct inference | R-12 | A controlled endpoint observes requests from the built-in agent without a mandatory product-vendor relay. Unreachable endpoints exercise bounded retry limits. |
| T-08 Credential and authority separation | R-13, R-19, R-23 | Inspect credential storage, scoped delivery, control events, and exports. Attempt agent writes to protected checks, results, approvals, and acceptance records. Record transcript-leak limitations. |
| T-09 Cancellation | R-14, R-20 | Cancel queued, starting, running, and approval-blocked executions. Exercise descendants, graceful timeout, forced stop, storage failure, and inability to confirm termination. |
| T-10 Ownership reconciliation | R-10, R-16, R-17, R-18 | Exercise stale supervisor generations, reused PIDs, lost launch responses, live orphans, and competing starts with different request keys. No replacement executes while old ownership remains unresolved. |
| T-11 Adapter compatibility | R-05, R-23 | Record versioned effective capabilities for each mode. Unsupported actions remain unavailable; changing the agent version invalidates assumed compatibility. |
| T-12 Events and retention | R-03, R-04, R-21, R-24 | Test atomic snapshot/cursor restoration, pruned history, duplicate events, incompatible schemas, spool overflow, disk exhaustion, and deletion with active or uncertain execution. |
| T-13 Acceptance and integration races | R-15, R-19, R-22 | Race acceptance with source or contract changes. Race integration with target updates. Changed resulting source requires new checks and review; unrelated local edits survive. |
| T-14 Remote sessions | R-09, R-21, R-23 | Test request and stream authorization, expiry, revocation bounds, cross-task access, browser-origin protections, and disconnected or stale client displays. |

Security tests name the attacker and granted profile. Tests of trusted external execution establish accurate disclosure of limits; they do not claim sandbox isolation. All source changes used for verification tests include actual artifact manifests and evidence bindings, rather than relying on UI labels.

## Delivery plan

| Stage | Deliverable | Acceptance gate |
|---|---|---|
| Runtime foundation | Supervisor, store, workspace manager, event replay, deterministic execution process. | Applicable T-01, T-02, T-05, T-06, T-09, T-10, and T-12 cases pass. |
| Built-in agent | Direct inference, scoped tools, credentials, approvals, checks, review, and integration. | T-03, T-04, T-07, T-08, T-09, and T-13 pass in managed mode; foundation regressions pass. |
| External adapters | Two versioned integrations and effective capability reports. | T-11 and all applicable boundary tests pass for each advertised profile. |
| Remote interface | Authenticated monitoring, review, approvals, cancellation, and snapshot recovery. | T-01, T-04, T-06, T-12, and T-14 pass across desktop and browser clients. |
| User pilot | Real repository workflows with recorded failures and continuation behavior. | Defined V-01, V-02, V-06, and V-07 experiments complete; major recovery and permission failures are resolved. |

The full release requires evidence for every mandatory requirement and advertised execution mode. Reduced prototypes are labeled with their implemented scope. No date, staffing estimate, or cost is committed without implementation and team data.

## Validation register

All items start `unvalidated`. Before an experiment, define the sample or workload count, observation period, comparison workflow, pass threshold, and decision rule. Do not choose these after seeing results.

| ID | Hypothesis | Method and provisional criterion | Decision affected |
|---|---|---|---|
| V-01 | Persistent tasks provide meaningful value. | Observe repeated use and interview participants; a majority repeatedly choose task-based continuation over their baseline. | Positioning. |
| V-02 | Remote review adds value beyond a remote terminal. | Compare real workflows; participants complete review or approval without needing desktop access. | Browser scope. |
| V-03 | Agent transfer preserves useful context. | Transfer bounded tasks; receiving agents continue without repeating resolved decisions. Deferred experiment. | Transfer investment. |
| V-04 | Coordination reduces conflicting parallel work. | Compare matched workloads; measured conflict reduction exceeds coordination overhead. Deferred experiment. | Scheduling and ownership design. |
| V-05 | Harness customization serves a defined user group. | Collect concrete requests; multiple users require the same replaceable component. Deferred experiment. | Public extension system. |
| V-06 | Acceptance contracts prevent false acceptance. | Inject failed, missing, stale, and unavailable checks; no injected violation produces accepted status in the defined test set. | Completion architecture. |
| V-07 | Existing products leave meaningful workflow friction. | Test current alternatives in equivalent scenarios and document user cost and workarounds, not feature labels alone. | Market-entry decision. |

Each experiment records product or prototype version, execution mode, participant or workload characteristics, preconditions, steps, observed behavior, workaround, evidence, result, and the decision changed. V-06 is bounded evidence, not a universal reliability claim.

## Risks

| ID | Risk | Mitigation |
|---|---|---|
| K-01 | Agent interfaces change. | Version adapters and compatibility evidence. |
| K-02 | Users confuse client persistence with host availability. | Distinguish disconnection, stale observations, runtime failure, suspension, and shutdown. |
| K-03 | External execution bypasses claimed controls. | Declare effective boundaries and test the actual launch profile. |
| K-04 | Parallel work consumes excessive resources. | Enforce configured run, output, and storage limits. |
| K-05 | Task output contains sensitive information. | Minimize credential exposure, filter known secrets where practical, and expose retention and deletion. |
| K-06 | Scope delays a reliable product. | Validate the foundation before expanding agents and interfaces. |
| K-07 | Recovery repeats an irreversible action. | Preserve operation identity and require uncertainty resolution before replay. |
| K-08 | Reviewed, checked, and integrated content differs. | Bind immutable artifacts, check contracts, and expected target revisions. |
| K-09 | Agents weaken checks or forge completion records. | Protect authoritative definitions and evidence; expose changes to project test logic in review. |
| K-10 | Ownership expires while an old process still executes. | Fence or confirm termination before replacement; test crash windows explicitly. |

## Unresolved decisions

| Decision | Needed before | Required outcome |
|---|---|---|
| Runtime and client platforms | Supervisor implementation | Confirm Linux-first runtime and supported desktop clients; specify suspend and restart behavior. |
| Execution isolation | Advertising managed or sandboxed guarantees | Select filesystem, process, network, credential, and shared-Git boundaries; name supported profiles. |
| Storage and durability | A durable acknowledgment claim | Select database, synchronization mode, recovery procedure, and tested crash classes. |
| Adapter selection | Committing the external-agent release scope | Test pinned Claude Code and Codex versions in the proposed launch modes. |
| Authentication and identity | Remote pilot | Choose single-owner or small-team access, enrollment, credential lifecycle, origin protection, and revocation bound. |
| Artifact format and inputs | Passing-check or acceptance claims | Define manifest format, capture consistency, untracked and ignored files, dependencies, submodules, and external resources. |
| Recovery policy | Exposing resume actions | Publish supported recovery for each agent and API, supervisor, or host failure mode. |
| Retention and limits | Executing pilot workloads | Set concrete defaults, idempotency expiry scheme, exhaustion policy, deletion semantics, and backup treatment. |
| Integration method | Enabling integration | Select supported Git operations, hook handling, target locking, and resulting-tree verification. |
| Performance targets | Performance acceptance | Measure representative repositories, output volumes, concurrent runs, and reconnect workloads before fixing thresholds. |
| Product value and release breadth | Expanding beyond the pilot | Define V-01, V-02, V-06, and V-07 experiments and decide whether two external adapters belong in the first public release. |
