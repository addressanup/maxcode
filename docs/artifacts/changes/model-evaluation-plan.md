# First model profiles and harness evaluation plan

Tier 2, solo assurance, based on `cc0db06304be05b97afc11f1f550f8ee0928dbe4`.
On 11 October 2026 the user selected GPT-6.1 Sol and Claude Haiku 5.5 as the
first two model profiles, the standard evaluation budget and a two-point cost
margin. This change records those decisions and the method from the
[harness-design evidence](harness-design-evidence.md) that will select each
profile's harness configuration. It is planning only: running the plan needs
A1's adapters and execution loop, which still wait for F6.

Revised later on 11 October 2026 by the
[provider sign-in decision](provider-sign-in.md): GPT-6.1 Sol's runs use the
user's ChatGPT plan, and Claude Haiku 5.5's funding is decided before the pilot,
because Claude plans cannot sign in to maxcode's own agent.

## Decisions

| Decision | Selection | Basis |
|---|---|---|
| Strong profile | `gpt-6.1-sol` through the OpenAI Responses API | Near-flagship coding model; the Responses API is required for its tool calling. |
| Efficient profile | `claude-haiku-5-5` through the Anthropic Messages API | Low price; a different provider and base model, so switch tests also produce OpenAI–Anthropic evidence (Contract H4, M1, M3, E4). |
| Counting | `POST /v1/responses/input_tokens` for Sol; `POST /v1/messages/count_tokens` for Haiku | Each provider's documented counting endpoint for the full request, including tools. |
| Usable windows | Sol 256,000 tokens; Haiku 96,000 tokens | Largest round value below each provider's repricing threshold (272K and 100K input tokens). |
| Budget | Standard: 200 tasks, four setups, both models, after a 20-task pilot | About $1.7K–4.2K for the main run; see the estimate below. |
| Decision rule | A significant success difference wins; otherwise the cheaper setup wins unless it scores more than 2 points lower | User-selected cost margin, fixed before any run. |
| Test funding | Sol on the user's ChatGPT plan; Haiku on API credits or pay-as-you-go, chosen before the pilot | User requirement; Anthropic forbids third-party Claude sign-in ([sign-in brief](provider-sign-in.md)). |

## Provider facts checked on 11 October 2026

| Fact | GPT-6.1 Sol | Claude Haiku 5.5 |
|---|---|---|
| List price per million tokens | Input $2, cached input $0.10, cache writes $2.50, output $10 | Up to 100K prompt tokens: input $0.10, cache hits $0.01, 5-minute cache writes $0.125, output $0.50 |
| Repricing | Prompts over 272K input tokens cost 2x input and cache rates and 1.5x output for the whole request | Prompts over 100K tokens cost 5x: input $0.50, cache hits $0.05, output $2.50 |
| Limits | 1,050,000-token context, 922,000 input, 128,000 output | 1M-token context, 128,000 output |
| Reasoning | Effort `low`, `medium` (default), `high`, `xhigh` or `max` | Adaptive thinking; default effort `medium` |
| Knowledge cutoff | 30 April 2026 | June 2026 |
| Version identity | Only snapshot listed is `gpt-6.1-sol` | API ID equals the alias; retirement not before 7 October 2027 |
| Counting endpoint | Documented as the exact count the model receives | Documented as an estimate that can differ slightly |

Sources: [GPT-6.1 Sol](https://developers.openai.com/api/docs/models/gpt-6.1-sol),
[OpenAI token counting](https://developers.openai.com/api/docs/guides/token-counting),
[Claude models](https://platform.claude.com/docs/en/about-claude/models/overview),
[Claude pricing](https://platform.claude.com/docs/en/about-claude/pricing) and
[Claude token counting](https://docs.claude.com/en/docs/build-with-claude/token-counting).
Prices must be rechecked before the pilot.

Considered and not selected: Claude Sonnet 5.5 with GPT-6 Luna (the recommended
strong/cheap pair), Sonnet 5.5 with GPT-6.1 Sol (two strong models at twice
the evaluation cost), and Sonnet 5.5 with the Apache-2.0
[Qwen3-Coder-Next](https://huggingface.co/Qwen/Qwen3-Coder-Next). Qwen has 80B
total parameters, so its weights alone need about 40 GB at 4-bit precision,
more than this Mac's 36 GB of memory.

Four consequences shape the plan:

- **No frozen versions.** Neither model has a dated snapshot, so a provider can
  change behavior behind the same ID. Profiles record each response's reported
  model, and drift checks guard the evidence (H1).
- **Context limits are price limits.** Both providers reprice the whole
  request above an input size, so each usable window stays below that
  threshold. Haiku's 96K and 48K windows fall within the study's 32K–128K
  range, where context management mattered more as the window shrank.
- **Caching changes the study's cost result.** The study priced uncached
  tokens; here cached input costs 5% (Sol) or 10% (Haiku) of base input.
  Eliding or summarizing a middle record changes the prompt prefix after it,
  which forfeits cached reads for the rest of the request. The staged policy's
  cost advantage must be re-measured with caching, not assumed.
- **Counting needs two steps.** Selection in `harness_agent.context` uses
  per-item sizes, which cannot each cost a network call. A1 estimates item sizes
  locally, then counts the final rendered request with the profile's endpoint
  before dispatch, repeating selection with a smaller budget when it does not
  fit. The Haiku window's 4K margin absorbs estimate error; the pilot measures
  it against billed usage.

Requests carry the full projected input and use no provider-side conversation
state (A4). Both providers return opaque reasoning continuations, which stay
provider-scoped blobs under the
[boundary-adapter contract](../../model-independent-session-architecture.md#boundary-adapters).

## Evaluation design

Each model runs four setups that change one factor from its baseline, as in
the study. Everything else is fixed: pinned reasoning effort, step limits,
output limits where the route supports them, prompt-template revision and
repetition thresholds (notice at five, stop at eight identical failing
proposals).

| Setup | Action interface | Working plan | Context policy | Usable window |
|---|---|---|---|---|
| S0 baseline | Structured workspace tools and a shell tool | On | Soft 600, hard 850, recent 300 per mille; two recent turns | Sol 256K; Haiku 96K |
| S1 | Shell tool only | On | As S0 | As S0 |
| S2 | As S0 | Off | As S0 | As S0 |
| S3 | As S0 | On | As S0 | Sol 128K; Haiku 48K |

**Tasks.** The 200 tasks reflect maxcode's intended work: 120 repository
issues, 60 terminal tasks and 20 native Mac tasks. Repository issues come from
the newest [SWE-bench-Live](https://huggingface.co/datasets/SWE-bench-Live/SWE-bench-Live)
Python and multi-language instances created after 31 July 2026, later than
both models' cutoffs; any shortfall comes from SWE-bench Verified, flagged as
possibly memorized and reported separately. Terminal tasks are a fixed random
sample of [Terminal-Bench 2.1](https://github.com/harbor-framework/terminal-bench-2-1)'s
89 tasks. The [Mac tasks](../../../evals/macos-native/README.md) are
maxcode-authored Swift/Xcode build-and-fix tasks with hidden checks, run on the
native profile; no public benchmark covers the native-tool requirement. The
list of task IDs and dataset digests is frozen before the pilot. Each task's
reference solution must pass first; failures are dropped and recorded, never
swapped after results.

**Integrity.** Agents get no web access; the network allows only the model
provider. Repository histories contain nothing after the base commit, closing
the [SWE-bench Multilingual leak](https://github.com/SWE-bench/SWE-bench/pull/581).
Hidden tests and reference patches never enter the agent's environment. Only
public benchmark tasks and maxcode-authored tasks are sent to the providers.

**Measurements.** Each run records whether the task's verifier passed, cost
from provider-reported usage at list prices (including cache reads and
writes), stop reason, turns, tool calls, elisions, distillations, peak
projected size and whether the agent edited anything.

**Statistics.** Comparisons pair tasks within a model: S1, S2 and S3 each
against S0. Success uses two-sided exact McNemar tests with Benjamini–Hochberg
false-discovery control at 0.05 across a model's three comparisons. Mean cost
per task uses paired bootstrap 95% intervals. With 200 tasks, a 10-point net
difference where 16% of tasks change outcome is detected 94% of the time at
the unadjusted 0.05 level (88% at the strictest adjusted level); a 7-point
difference with 13% changing is detected 75% (59%) of the time. Smaller real
differences can stay unclear; the cost rule then decides.

**Decision rule.** For each factor and model: when success differs
significantly, choose the higher-success setup. Otherwise choose the cheaper
setup unless its measured success is more than 2 points lower. If more than
one factor changes from S0, run the combined setup on a fixed 50-task subset
and pin it only if it scores no more than 2 points below the best tested setup.
The chosen harness configuration and this evaluation's ID enter the model
profile and its AT-24 evidence.

**Gates.** The 20 pilot tasks belong to the 200. Before the pilot, confirm that
`gpt-6.1-sol` is in the signed-in ChatGPT account's model catalog; otherwise
record the closest catalog model as the strong profile. The pilot runs S0 on
both models, checks grading and harness behavior, and measures cost per task
and the counting margin. If measured cost per task exceeds 1.5 times the upper
estimate ($7.50 for Sol or $0.38 for Haiku), stop and re-plan. When the harness
is unchanged, the pilot's S0 runs also serve as a replicate that measures
run-to-run variation. Spending stops at the stage estimates below.

**Drift.** Rerun the 20 pilot tasks at S0 whenever a provider announces a change
to either model, and monthly during A1 and V1. A drop beyond the pilot's
measured run-to-run variation requires rerunning the affected comparisons
before relying on the pinned configuration.

**Runner.** A Harbor
[custom external agent](https://docs.harborframework.com/agents/custom-agents)
wraps maxcode's loop and acts on each task container through the environment,
as in the study. This evaluates loop configuration, not runtime process
ownership, which Foundation tests cover. Mac tasks run natively.

## Budget

Assumptions: each task uses 2–5 million prompt tokens and 0.1–0.3 million
output tokens; 90% of prompt tokens are cache hits; prompts stay below each
repricing threshold. The study's 128K runs implied up to about 2–5 million
prompt tokens per SWE-Bench task. These give roughly $2–5 per Sol task and
$0.10–0.25 per Haiku task, the rounded ranges used below. The pilot replaces
them.

| Stage | Runs | Estimate |
|---|---|---|
| Pilot | 20 tasks x S0 x 2 models = 40 | $42–105 |
| Main run | 200 tasks x 4 setups x 2 models = 1,600 | $1,680–4,200 |
| Combined-setup check, if needed | 50 tasks x 2 models = 100 | $105–262 |
| Each drift check | 20 tasks x 2 models = 40 | $42–105 |

Funding: Sol's runs draw on the user's ChatGPT plan, so its dollar figures are
list-price equivalents for the decision rule, and plan limits can stretch the
schedule. Haiku's runs, about $80–205 including the pilot, need a Max or Team
plan's monthly API credits or pay-as-you-go usage.

## Risks and limits

- Results transfer only to tasks like the set. Public tasks can differ from
  the user's own projects; V1's pilot and optional tasks from the user's
  repositories address that later.
- One-factor setups can miss interactions; the combined-setup check covers
  only the chosen combination.
- Terminal-Bench 2.1 and any SWE-bench Verified fill-ins are public and could
  be memorized. Each comparison runs both setups on the same tasks, so
  memorization distorts absolute scores more than setup differences; only the
  fill-ins are flagged.
- Haiku's small window drives more elision and distillation, so its cost
  estimate is the least certain.
- Provider prices and model behavior can change during A1.
- ChatGPT plan usage is a preview with usage limits; its rules and model
  catalog can change before or during the evaluation.

## Scope, verification and rollback

This change edits documentation only: the architecture's counting and window
rule, the specification's decision and risk records, A1's backlog dependencies
and the foundation status. It adds no code, credential, provider call, schema
or dependency, and it does not move F6 or start A1. Verification covers local
links/anchors, requirement and release-test counts, the cited provider facts
and the power and budget arithmetic. Review is self-review. Rollback reverts
the document edits; no data migration exists.

## Verification and self-review

Verified source candidate: `56218e8df9b77c54f5b448eded66087dd2301e57`.

11 October 2026, documentation only. All 43 Markdown files and 423 local
links/anchors, code fences and diff whitespace pass. The 73 numbered
requirements and 29 release-test rows are unchanged. Provider facts were read
from the linked official pages on this date. The power figures are exact
two-sided McNemar calculations over 200 paired tasks, and the budget figures
follow from the stated assumptions; both were recomputed for this brief. No
Python, schema, dependency or CI file changed, so runtime suites were not
rerun; the agent primitives' verification remains current.

Solo self-review checked each cited figure against its source, the user's three
selections, consistency across this brief, the specification, architecture and
backlog, and that no text claims a run, a credential or a pinned harness
configuration. This is self-review, not an independent audit.
