# Persistent Agent Workspace Specification Review

**Historical review of revision 0.2.** See the [CLI specification review](cli-specification-review.md) for the current CLI-first proposal and release decisions.

The product's central distinction is clear: a task persists independently of the client and the agent execution that happens to be working on it. The supplied specification also correctly separates proposed behavior from verified results. Its main implementation risks are incomplete contracts around launch, authorization, artifact identity, and acceptance.

The [revised specification](persistent-agent-workspace.md) preserves the product concept, first-release scope, original requirement IDs, assumptions, validation register, and deferred features. It adds explicit contracts and test coverage for the gaps below. The revision remains a proposal.

## Findings and refinements

| Priority | Finding in the supplied specification | Refinement |
|---|---|---|
| Before implementation | The acceptance-state list describes check execution, but no state or atomic transition records the user's acceptance. A finished run and passing checks could be mistaken for approval. | Separate run status, verification state, acceptance, and integration. Bind acceptance to reviewer identity, expected task version, candidate, contract, and evidence. R-07, R-19. |
| Before implementation | An artifact revision has no content definition. A Git commit alone does not identify uncommitted or untracked changes, and checks can mutate their own inputs. | Define immutable source manifests, consistent capture, check isolation, declared input coverage, and stale-evidence handling. R-06, R-15. |
| Before implementation | Duplicate start requests are covered, but a crash between recording intent, launching a process, and acknowledging it is not. A single owner can also accidentally launch two executions. | Add a `starting` state, launch tokens, durable intent, execution identity, ownership generations, and explicit uncertain outcomes. R-10, R-11, R-16, R-18. |
| Before implementation | Approval and cancellation require an atomic decision, but the point at which dispatch becomes authorized is undefined. Consuming an approval is not proof that its effect happened. | Define a serialized dispatch commitment, both race outcomes, one-use consumption, revocation, mutable-resource binding, and uncertainty after commitment. R-08, R-20. |
| Before implementation | Separate workspaces isolate different tasks, but several runs of one task can still overlap. Interactive manual shells are another writer. | Admit one runtime-controlled writer per task workspace. Unknown ownership retains the reservation until resolved. R-17. |
| Before implementation | An agent can potentially weaken checks or edit completion records if the runtime authority shares its writable execution boundary. | Protect check definitions, results, approvals, and acceptance authority; distinguish user and execution identities. Keep test-file changes visible to reviewers. R-13, R-19, R-23. |
| Before integration support | Matching reviewed and checked changes does not ensure the integrated result is the same source tree. The target can move, and a conflict-free merge can produce different behavior. | Bind integration to an expected target commit. A changed resulting source tree needs fresh checks and review. R-22. |
| Before a persistence claim | A committed event does not by itself define the supported crash class. Retained events do not imply a complete terminal transcript. | Declare process-crash versus OS/power-loss durability and separate control-event persistence from bounded output capture. R-03, R-24. |
| Before remote pilot | Cursor expiry, stream authorization revocation, and snapshot restoration lack complete contracts. | Define a consistent snapshot/cursor pair, explicit history gaps, resource authorization, session protections, and a tested revocation bound. R-09, R-21. |
| Before formal verification | A model with only one possible supervisor can make an ownership check weak or trivially true. | Model two supervisor incarnations on one host, competing claims, durable versus volatile state, lost acknowledgments, and weakened-guard counterexamples. |

## Proposed policy changes

These choices are explicit in revision 0.2 so they can be evaluated as product policy:

- Exploration tasks may omit checks, but acceptance requires at least one required passing check. This closes the empty-check-set ambiguity without silently introducing a manual bypass.
- A task has one runtime-controlled writer at a time, including supervised manual terminal sessions. Parallel tasks still use separate workspaces.
- Authorization applies to local control requests as well as remote requests. Private transport does not replace action and resource authorization.
- Idempotency has a declared scope and retention contract. An expired key is rejected; forgetting a key does not silently authorize a repeat effect. The implementation must choose a mechanism that can enforce this.
- The minimum proposed durability promise covers process crashes. OS-crash and power-loss claims depend on the selected configuration and separate tests.
- Managed edits invalidate acceptance immediately. External edits are reconciled at explicit boundaries; the UI identifies the accepted immutable snapshot and observation freshness. R-15 no longer implies instantaneous detection of arbitrary host writes.
- Integration stops when the target differs from the expected revision. Any changed resulting source tree needs a new candidate and evidence.

The proposed two-adapter release scope is preserved. Foundation work and the built-in agent remain independently testable milestones. No stack, sandbox, authentication design, or adapter feasibility result has been selected by this review.

## Standards and traceability

The supplied introduction says each requirement contains an explicit MUST, while the requirement rows use lowercase “shall.” Its document-wide statement conveys the intended obligation, but the mixed convention is unnecessary. The revision uses uppercase MUST in each requirement and replaces unresolved citation markers with source links. BCP 14 assigns special meaning to uppercase keywords; it does not say that all other prose is incapable of expressing an obligation. [RFC 2119](https://www.rfc-editor.org/info/rfc2119/), [RFC 8174](https://www.rfc-editor.org/info/rfc8174/).

The revision describes its requirement syntax as an EARS-style adaptation. The original notation organizes conditions, triggers, the system, and its required response in a consistent order. [EARS guidance](https://alistairmavin.com/ears/).

The storage and workspace qualifications reflect documented platform behavior: Git worktrees share some repository metadata, and SQLite durability depends on journal and synchronization settings. These sources support the stated design constraints, not a claim that the proposed implementation meets them. [Git worktrees](https://git-scm.com/docs/git-worktree), [SQLite synchronization](https://sqlite.org/pragma.html#pragma_synchronous).

R-01 through R-15 remain traceable; R-16 through R-24 cover ownership, writer coordination, uncertain effects, acceptance, dispatch races, snapshot recovery, integration, enforcement disclosure, and retention. T-01 through T-14 cover all 24 requirements. The TLA+ section remains a modeling plan; no executable model or model-checking result is claimed. [TLC documentation](https://docs.tlapl.us/using:tlc:start).

The next decisions are the runtime platform, execution isolation, durability level, authentication model, artifact capture format, and adapter launch modes. Each now has a stated decision boundary in the specification. Performance values and pilot sample sizes remain open until representative workloads and participants are defined.
