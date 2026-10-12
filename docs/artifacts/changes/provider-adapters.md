# Provider adapters and model profiles

Implements the adapter half of A1: pinned model profiles, canonical
invocation rendering, transport, normalized results and a doctor probe, per
the [boundary-adapter contract](../../model-independent-session-architecture.md#boundary-adapters)
and the [evaluation plan](model-evaluation-plan.md). Inference admission into
runs, the canonical session state it projects from, and ChatGPT `auth login`
remain later slices.

## What landed

- **Pinned profiles** (`harness_runtime/providers.py`): `gpt-6.1-sol` on the
  OpenAI Responses API and `claude-haiku-5-5` on the Anthropic Messages API,
  carrying each profile's usable window (256K/96K, below the repricing
  thresholds), output limit, counting method, allowed credential modes and
  reasoning efforts. `harness_configuration` is None until the evaluation
  pins it per model — a configuration never inherits across models.
- **Canonical invocation** (v0): instructions plus ordered items — user and
  assistant turns with text/tool_call/opaque content blocks, tool_result
  pairings, tools, and top-level opaque items. Renderers map it to each
  provider's wire shape: Responses `input` items (function calls and
  reasoning are their own items) and `instructions`; Messages `system` plus
  `messages` with `tool_use`/`tool_result` blocks.
- **Opaque continuations stay provider-scoped.** OpenAI reasoning items and
  Anthropic thinking blocks pass back unchanged to their originating
  provider only; a foreign or context-free blob refuses before any call.
- **Plan constraints honored at render.** The Responses body always carries
  `store: false` and `stream: true`; `max_output_tokens` is set for `api_key`
  mode and dropped for `chatgpt_plan` mode, which also allows no
  `temperature` or hosted tools.
- **`complete()`** dispatches one invocation: it resolves the credential
  profile (provider and mode checked — a wrong-provider key or disallowed
  mode refuses before any network), reads the secret into memory only, calls
  the provider and returns a normalized result: blocks (text, tool_call,
  opaque), stop reason, provider-reported model, request ID and usage with
  cache splits. Streaming is consumed for its final `response.*` event;
  deltas have no consumer yet.
- **`count_tokens()`** calls each profile's counting endpoint with the
  rendered request minus generation fields.
- **`harness doctor --probe CRED-…`** lists the credential provider's model
  catalog over the network (not billed) and reports reachability; the result
  carries the profile ID, provider and model IDs — never the key.
- **Error reasons as wire codes**: `authentication`, `model_unavailable`,
  `usage_limit`, `context_window`, `provider_unavailable`, `provider_error`.
  A usage-limit failure reports `usage_limit` so the future admission path
  can pause the run; nothing falls back to another credential or provider.

## Verification

- 13 tests drive a stub HTTPServer on loopback: request shape and plan
  constraints, SSE and JSON response normalization, opaque scoping, error
  mapping for 401/403/404/429/500/400-context cases, malformed and unfinished
  streams, both counting endpoints, probe behavior and CLI schema validity.
- Every test that handles a key asserts the key never appears in results,
  errors or rendered records.
- No real provider call was made: there are no keys to spend. Live probe and
  generation checks wait for the first real credential.

## Still open

- `auth login chatgpt` (browser sign-in, token storage, refresh, revoke).
- Inference admission into a run: recording `model_profile` + credential
  mode per invocation (V1), usage-limit pause handling, step budgets.
- Persistent opaque host ID and catalog gating for the ChatGPT plan route.
- Token-budget admission: local estimates, counted check, selection retry.
- The agent loop that produces invocations and consumes proposals.

Built on the credential-store commit `e280e5e`.
