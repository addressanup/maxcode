# Provider keys and subscription-plan sign-in

Tier 2, solo assurance, based on `ddd7be8305d2e0a8b63824e42c0f23749bc417bd`.
On 11 October 2026 the user required bring-your-own-key (BYOK) access and
sign-in with Codex (ChatGPT) and Claude subscription plans, and asked to run
maxcode's evaluation on subscription plans. After the provider rules below
were checked, the user chose: Claude plans only through Claude Code, with
maxcode's own agent using Claude API keys; the license decided before any
public release; and, with no Claude plan yet, Haiku's test funding decided
before the pilot. Planning documents only.

## Provider rules checked on 11 October 2026

| Rule | OpenAI (ChatGPT and Codex plans) | Anthropic (Claude plans) |
|---|---|---|
| Plan sign-in in other apps | Allowed through Sign in with ChatGPT. Plan usage is open to open-source projects, personal projects that run locally and selected private apps; paid or remotely hosted apps need OpenAI's approval. | Not allowed. Anthropic forbids third-party apps to offer Claude.ai login, route requests through Free, Pro or Max credentials, or collect, store or intermediate Claude credentials or session tokens. |
| Eligible plans | ChatGPT Plus and Pro | Claude Code itself accepts plan sign-in; no third-party route exists. |
| Permitted alternatives | The user's own API key | The user's own API key, which Max and Team plans fund with monthly API credits ($100 Max 5x, $200 Max 20x, Team $20 or $100 per seat pooled up to $500). A user can sign in to the unmodified Claude Code binary, including when another product runs it. |
| Conditions | Responses API only, with `store: false`, `stream: true` and full history in `input`. `max_output_tokens`, `temperature` and `prompt_cache_retention` are among the unsupported fields; hosted tools are unsupported; models come from the account's catalog; usage limits return errors; each installation needs a persistent opaque host ID; apps follow OpenAI's disclosure guidelines. | A product that runs Claude Code needs Anthropic's Commercial Terms, the unmodified binary, every built-in sign-in method kept, and no paying for, reselling or intermediating users' Claude usage. |

Sources: [Sign in with ChatGPT quickstart](https://developers.openai.com/siwc/quickstart),
[plan usage overview](https://developers.openai.com/siwc/token-sharing-open-source),
[preview limitations](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations),
[UI/UX guidelines](https://developers.openai.com/siwc/ui-ux-guidelines),
[Claude Code legal and compliance](https://code.claude.com/docs/en/legal-and-compliance)
and [Max and Team API credits](https://support.claude.com/en/articles/17154008-monthly-api-credits-for-max-and-team-plans).

Anthropic's help center also says Agent SDK, `claude -p` and third-party app
usage still draw on plan limits
([7 October 2026 update](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan)),
while its legal page forbids third-party Claude login and token handling.
maxcode follows the stricter legal page. Running the user's own Claude Code
satisfies both. Anthropic changed these rules several times in 2026, and
OpenAI's plan usage is a preview.

## Decisions

- **BYOK is required.** The built-in agent accepts the user's OpenAI and
  Anthropic API keys, including Anthropic keys funded by Max or Team credits.
  Keys live in the OS credential store and never enter configuration, prompts,
  logs, task records or exports (S1, L2).
- **ChatGPT plan sign-in is required for the built-in agent**, through
  OpenAI's official flow: browser sign-in with PKCE and a loopback callback,
  dynamic client registration, a persistent opaque host ID, tokens in the OS
  credential store, and the Responses API constraints above. The CLI follows
  OpenAI's disclosure guidance: first-use confirmation, "Using ChatGPT plan" in
  status output and a link to manage usage. It is allowed now for personal
  local use. A public release needs the license decision first, and a paid or
  hosted release needs OpenAI's approval before the feature is enabled.
- **Claude plans run only through Claude Code.** The external-agent adapter
  (E1) is Claude Code: maxcode launches the user's installed, unmodified Claude
  Code, which signs in through Anthropic's own flow. maxcode never offers a
  Claude login and never reads, copies, stores or forwards Claude credentials or
  tokens. Its version and launch mode are pinned before E1. Distributing this
  integration means accepting Anthropic's Commercial Terms and its conditions.
- **The built-in agent uses Claude only through API keys.**
- **No silent fallback.** A plan usage limit pauses the run or fails it
  explicitly (U2). It never switches the run to a metered key unless a
  preconfigured policy allows it.
- **Usage and records.** Plan usage reports token counts and limit events, not
  charges; metered keys report provider usage and list-price estimates (U1).
  Each run records its credential mode without secret values (V1).

A Codex external adapter, for example through Codex app-server, which OpenAI
documents for plan usage, stays later scope; the built-in agent's ChatGPT plan
sign-in already covers Codex plan holders.

## Testing on subscription plans

- **GPT-6.1 Sol runs on the user's ChatGPT plan** through the same sign-in,
  allowed for this personal local project. Before the pilot, confirm that
  `gpt-6.1-sol` is in the signed-in account's model catalog; otherwise record
  the closest catalog model as the strong profile. The route has no
  `max_output_tokens`, so output limits are recorded, not pinned. Usage-limit
  errors pause the evaluation until limits reset, which lengthens its schedule.
- **Claude Haiku 5.5 cannot use a Claude plan login.** Before the pilot, the
  user chooses its funding: a Max or Team plan's monthly API credits, about
  $80–205 of pay-as-you-go API usage, or an OpenAI model on the ChatGPT plan in
  its place. The last option removes the OpenAI–Anthropic switch evidence that
  Claude support in the built-in agent needs (Contract H4, M1, M3, E4).
- **The cost metric does not change.** Decisions still use provider-reported
  tokens at API list prices, which is what BYOK users pay; plan-limit events are
  recorded separately.
- **Claude Code compatibility tests** (AT-17) can run on the user's own Claude
  plan once they have one. They test Claude Code's lifecycle under maxcode, not
  the built-in agent's harness settings.

## Scope, verification and rollback

Documentation only: the specification (revision 0.9 contract, adapter choice,
AT-11, AT-16, risk and delivery records), the architecture's credential
section, the A1 and E1 backlog rows, the evaluation plan's funding and gates,
and the foundation status. No code, credential, sign-in flow, provider call,
schema or dependency is added. Verification covers local links/anchors,
requirement and release-test counts and every provider rule against its source.
Review is self-review. Rollback reverts the document edits; no data migration
exists.

## Verification and self-review

Verified source candidate: `cccde461d24015b326cad2364220e00bcba2a827`.

11 October 2026, documentation only. All 44 Markdown files and 432 local
links/anchors, code fences and diff whitespace pass. The 73 numbered
requirements and 29 release-test rows remain; AT-11 and AT-16 are extended.
Every provider rule was read from the linked official OpenAI and Anthropic
pages on this date. No Python, schema, dependency or CI file changed, so
runtime suites were not rerun.

Solo self-review checked each rule against its source, the user's three
choices, the stricter reading where Anthropic's pages differ, consistency across
the specification, architecture, backlog and evaluation plan, and that no text
describes reading or reusing another product's credentials. This is
self-review, not legal advice or an independent audit.
