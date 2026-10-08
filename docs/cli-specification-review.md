# CLI Coding Harness Specification Review

**Historical review of revision 0.5.** The current specification is revision 0.6:
the user subsequently selected both Linux and macOS as first-release runtime
targets. Its [greenfield checkpoint](cli-coding-harness.md#greenfield-readiness-and-ordered-backlog)
records current coverage and work order. Implementation statements below refer
to the reviewed revision, not the latest diagnostic runtime.

The current proposal is a CLI-first `harness` command backed by a persistent local runtime, a built-in agent, and one tested external adapter. Revision 0.4 introduced model-independent state and switching; revision 0.5 resolves the [supplied review findings](review-followup.md), including stage order, post-commit failure, summary freshness, instruction authority, and command gaps. Desktop and remote interfaces remain later scope. The [CLI specification](cli-coding-harness.md) is the current draft; the earlier workspace documents remain design history.

## Material changes in direction

| Area | Earlier workspace proposal | Current CLI proposal |
|---|---|---|
| Primary interface | Desktop terminal workspace plus browser review. | CLI for the complete initial task lifecycle. |
| External adapters | Two proposed adapters. | One tested adapter; selection remains open. |
| Remote access | Included in the first release. | Disabled by default; remote clients are later work. |
| Distribution | Limited detail. | Installation, diagnostics, signed updates, migration recovery, and safe removal are release work. |
| Harness behavior | High-level managed-agent contracts. | Explicit tools, stale-edit handling, bounded execution, context, budgets, and machine-readable output. |

## Findings addressed

1. **The A–Z list and release boundary assign different scope.** Dependencies, agent handoff, public extensions, and multiple budget scopes are mandatory in individual sections but conflict with the instruction to defer the broad feature set. The revision numbers first-release requirements and labels later features separately. Unsupported disclosure does not excuse a missing required feature.

2. **Task state and execution state are mixed.** A process can finish while checks fail or user review is pending. The revision defines `completed` as verified and accepted, keeps separate run states, and adds `needs_verification` and `ready_for_review`. `paused` requires a confirmed safe boundary; `recovering` can still involve a live process.

3. **The command list omits parts of the lifecycle.** Recovery, explicit acceptance, and required export need accessible operations. The revision adds `pause`, `resume`, `verify`, and `accept`, makes `export` part of the core interface, and defines task-aware exit codes and finite non-interactive waits.

4. **Several controls cannot be assumed for external agents.** Managed patch checks, per-tool approval, pause, and exact usage accounting depend on interception or the execution environment. Their limits are now explicit. A requested mandatory control that cannot be enforced rejects admission; it does not silently become an advisory setting.

5. **Path resolution and stale checks need an execution boundary.** Checking a path string before use leaves room for substitution, and a stale-content check alone does not make a later write atomic. The revision requires the authorization and edit preconditions to hold through the controlled operation and distinguishes direct shell writes.

6. **A cost estimate is not an exact spending guarantee.** Concurrent calls can consume the same apparent balance, and provider accounting can arrive late. The revision requires atomic reservations and separates enforced dispatch limits, measured usage, provider charges, and estimates.

7. **Baseline failure attribution can be unknown.** A failed baseline and failed final check do not always establish the same cause. The revision requires comparable evidence and an `unknown` classification when necessary. A pre-existing required failure still blocks completion under the current contract.

8. **Redaction and durability need bounded claims.** The revision defines known-value filtering, including output-chunk boundaries, and distinguishes raw output access from redacted display and export. It also requires a declared crash-durability class rather than equating a database commit with every possible failure guarantee.

## Proposed choices to evaluate

- The first-release default requires at least one independent automated check and explicit user acceptance. Human-only completion remains a possible later mode. This makes the completion gate concrete but is a policy choice beyond the supplied list of possible conditions.
- Project and account budget allocation, persistent cross-task memory, and public integrations are deferred. Task budgets, bounded context, and internal versioned interfaces remain in the first release.
- Accepted patch export can provide the initial integration path. Automated commit, publication, and merge commands are optional and retain separate permissions if implemented.
- A safe-boundary pause stops new built-in planning and tool dispatch once confirmed; it does not claim that arbitrary processes can be frozen or reversed.
- An explicit stop-on-disconnect choice binds a selected run and controlling client connection. Persistence remains the default.

These choices narrow implementation scope without dropping the proposed broader product areas. They are documented proposals rather than implemented behavior.

## Model-independent state requirement

The requested architectural direction is now required for the built-in harness: LLM calls are ephemeral inference operations, and a centralized local session state manager owns their canonical state. The [architecture contract](model-independent-session-architecture.md) defines outbound and inbound adapters, target model profiles, a runtime resource broker, source-linked context distillation, and an atomic switch protocol.

The [JSON Schema](../src/harness_state/session-state.v1.schema.json) separates instructions, conversation, and application metadata. The [example snapshot](../schemas/examples/session-state.v1.json) includes active file and API operations originating before a model switch. Its referenced bytes are supplied as synthetic fixtures for serialization checks.

The refinements distinguish achievable guarantees from broader assertions:

- Lossless preservation applies to the declared durable records and referenced bytes. File handles, live connections, and remote transactions remain owned resources with explicit recovery contracts.
- Prompt formatting follows pinned, tested model profiles. Exact behavioral equivalence or complete knowledge of a model's prompt sensitivities is not assumed.
- Distillation summarizes observable decisions and evidence. It is derived data with source coverage and protected required facts, rather than a lossless transfer of hidden model reasoning.
- Model epochs reject late outgoing inference proposals. Earlier admitted tools keep their operation identity, and their legitimate results remain usable after the switch.
- Continuity means preserving the task and execution loop. Handover can pause inference, wait for tools, or fail because the target cannot represent required context. Token reductions are measured; no zero-overhead guarantee is made.

At least two model profiles representing distinct base models are needed to validate switching; profile/template revisions of one model do not qualify. This is separate from the one-external-agent release commitment: changing a built-in inference model does not establish transfer of an opaque Claude Code or Codex native session.

## Traceability and remaining decisions

The refined document retains all 26 topic areas and 73 numbered first-release requirements. Its 29 release-test definitions include the supplied 12 scenarios, CLI lifecycle cases, six model-state cases, and the new workspace-cleanup case. Normative contract paragraphs/tables elaborate named requirements; source explanations and examples remain informative.

The supplied citation marker did not identify a retrievable source. The revision replaces it with links to the actual project documents and places primary technical references beside the constraints they support. The product positioning and package names remain product proposals, not externally validated conclusions.

The [first implementation slice](../README.md) provides a Python run-session store using SQLite WAL and full synchronization, atomic snapshots/content blobs/store receipts, idempotency, and state-version checks. Its macOS process-exit, concurrency, and integrity tests do not establish Linux runtime or model behavior. The schema ships with the package as one source. Foundation still needs the supervised deterministic task lifecycle and task-control event service before the Built-in agent stage begins.

Implementation decisions remain for the supported runtime OS, execution isolation, service lifecycle, production durability evidence, local identity, model profiles and counting methods, resource recovery codecs, distillation quality thresholds, candidate capture, external adapter, signing and update distribution, and numeric operating limits. The complete task lifecycle and release acceptance tests remain unimplemented.
