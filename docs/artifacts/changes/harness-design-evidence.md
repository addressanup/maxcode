# Built-in agent harness-design evidence

Tier 2, solo assurance, based on `0dc500421e69ab4320d2c977c1202ef917df7f3c`.
Planning documents only. On 11 October 2026 the user asked to apply the
findings of
[An Empirical Study of Harness Design for Coding Agents](https://arxiv.org/abs/2609.20804)
(Fan et al., arXiv:2609.20804v1, 17 September 2026) to maxcode. The user
selected a documentation-only change because the Foundation gate still
precedes built-in agent work.

## Study and findings

The study keeps one ReAct coding loop fixed and varies three components:
context management, a persistent plan and the action interface. It evaluates
Nemotron-3 30B, 120B and 550B and Mistral Medium 3.5 128B on SWE-Bench
Verified (500 tasks) and Terminal-Bench 2.1 (89 tasks) in 176 matched
settings, with context windows from 32k to 128k tokens. Workspace path guards,
read-before-write checks, permissions, post-edit diagnostics and repeated-call
detection are held fixed in every setting.

| Finding | Evidence in the study | Consequence for maxcode |
|---|---|---|
| Context management mostly prevents overflow stops. | Averaged across models, managed policies beat no management by 35.7, 15.9, 5.5 and 2.7 points on SWE-Bench at 32k, 64k, 96k and 128k (9.5, 7.5, 4.8 and 2.8 on Terminal-Bench). Unmanaged runs lost 78.7% of SWE-Bench and 61.0% of Terminal-Bench tasks to overflow at 32k; managed policies lost none. | Context management is mandatory for the built-in agent. A run must not stop on raw history size while a compliant reduced projection fits. |
| Cheap elision before LLM summarization is the most efficient policy. | The staged policy matched the other managed policies' success. It had the lowest cost in seven of eight model–benchmark panels, the lowest mean cost and peak context at every window size, and fewer summarization calls than summarization alone. | The default policy elides eligible completed tool-result bodies at a soft threshold and distills only at a hard threshold. |
| A model-facing recall tool adds machinery without benefit. | Elision with recall versus elision alone: 15 wins, 14 losses and 3 ties (mean −0.36 points). 36 of 64 recall-enabled settings never called it; at 128k it averaged 0.007 calls per task. | No retrieval tool in the first release. Sources stay retained for audit; stubs tell the model to re-read or re-run. |
| Planning helps weak models finish and strong models stop sooner. | Planning raised the 30B model's SWE-Bench success by 11.6 points; its median run was 40 turns with planning and 5 without. It cut the 550B and Mistral models' SWE-Bench cost by about 30% and 32% with −2.0 and −0.4 points, mostly by removing repeated post-edit verification. The 120B result depended on task type. | A runtime-stored working plan, projected fresh each turn, enabled by default and pinned per profile. It carries no authority. |
| The best action interface depends on the model and task type. | Structured tools raised the 30B model's success by 15.0 (SWE-Bench) and 10.1 (Terminal-Bench) points. Shell only raised the 550B model's success by 3.6 and 5.6 points while cutting cost by 53% and 30%. Mistral gained 23.2 points from tools on SWE-Bench but 6.7 from shell only on Terminal-Bench. | Each model profile pins its own evaluated action interface; no global default is inherited. A shell tool bypasses managed edit protection. |
| Calls to missing tools ended weak-model runs. | 66% of the 30B model's shell-only Terminal-Bench runs ended after calls to tools outside its interface, cutting the average run from 71 to 15 turns. | Out-of-interface or invalid proposals never execute and return recoverable errors instead of ending the run. |

maxcode already requires the study's fixed safety substrate in stricter form:
resolved-path authorization including symlinks (F1), content-version-bound
edits (F2) and deny-overrides permissions (I2). Its retained source records and
content blobs let elision happen in the projection without deleting data.

## Scope and acceptance

- The [session architecture](../../model-independent-session-architecture.md#staged-context-management)
  adds staged context management and a working plan. It extends the profile's
  pinned harness configuration and the handling of invalid proposals, and makes
  distillation the second context stage.
- The [specification](../../cli-coding-harness.md) moves to draft revision 0.8.
  It adds three defined terms and contract paragraphs under E, F, K and M,
  states later retrieval-tool scope, extends AT-08, AT-23, AT-24 and AT-28, and
  records the related decisions and transfer risk. The 73 numbered
  requirements and 29 release-test definitions remain.
- The [feature backlog](../../foundation/feature-backlog.md) refines A1–A3
  acceptance; the [foundation status](../../foundation/README.md) notes this
  planning update.
- Normative strength follows the evidence. Overflow prevention, protected
  regions, plan authority and invalid-proposal handling are required. Elision
  before distillation is the required default, replaceable only with recorded
  evaluation evidence. Repeated-call control is recommended and post-edit
  diagnostics are optional, because the study held both fixed and did not
  measure their effect. The structured-tool evidence covers its tested bundle,
  which includes post-edit diagnostics.

This change creates no code, schema, database format, dependency or execution
path, and admits no model or tool. Foundation scope, the F5/F6 order and the
existing release gates are unchanged. A future schema version must add the
working-plan record and manifest elision entries before an implementation
relies on them.

## Limits of the evidence

- Each setting ran once per task. Terminal-Bench has 89 tasks, so many of its
  contrasts are not individually significant. SWE-Bench Verified is Python only.
- The models are locally served open-weight Nemotron-3 and Mistral Medium 3.5
  models. Size is an imperfect proxy for capability, and the authors say the
  crossover points need validation for other model families. maxcode's
  profiles are not yet selected.
- Planning and the action interface were ablated only at 128k with the full
  staged policy. The action-interface comparison bundles tool availability,
  prompts, file-state tracking and post-edit diagnostics.
- The study's staged policy included recall. Elision plus distillation without
  recall was not run; treating them as equivalent rests on recall being almost
  never called.
- The study's plan lived only in memory, and its harness had no durable state,
  approvals or model switching. maxcode's durable, authority-free plan and
  manifest-recorded elision are adaptations, not tested configurations.
- The bounded error excerpt in failed-result stubs is a maxcode addition for
  K2. The study's stubs carried only the removed size and a recovery hint.

## Risks, verification, and rollback

The main risk is treating one study's crossover points as facts about
maxcode's future models. The change therefore pins configuration per profile
and requires evaluation before a profile is admitted; it fixes no
model-specific numeric threshold. Elision could hide a detail the model needs.
Protected regions, failed-result excerpts and the re-read/re-run path limit
that risk, and AT-28 tests it. A plan could be mistaken for progress evidence;
it has no authority, and AT-08 tests that.

Check local links/anchors and code fences, the requirement and release-test
counts, cited figures against the paper's tables, terminology consistency and
the final diff. Review is self-review. Runtime tests are not rerun for this
documentation-only change; existing results remain historical evidence.
Rollback reverts these document edits and needs no data migration.

## Verification and self-review

Verified source candidate: `5d4cf21cd68697fd22f4fb3592af3df909c62411`.

11 October 2026, documentation only. All 41 Markdown files and 401 local
links/anchors, code fences and diff whitespace pass. The 73 numbered
requirements and 29 release-test rows remain; AT-08, AT-23, AT-24 and AT-28
are extended, and AT-28 now also maps K2. Every cited figure was checked
against the paper's text and tables; its "%" success gains are percentage
points. No Python, schema, dependency or CI file changed, so the runtime
suites were not rerun.

Solo self-review checked normative strength against the evidence, the
language rules, consistency across the specification, architecture and
backlog, and that no text claims an implemented plan record, elision or
evaluation. This is self-review, not an independent audit.
