# Inference admission

2026-05, provider sign-in / inference admission, work in progress.

`harness_runtime.inference` is the gate every model call crosses. It sits
between a canonical invocation and the provider adapters from
`provider-adapters.md`, and `harness infer` is its diagnostic surface.

## What is implemented

- `admit(model_id, credential_id, invocation)`:
  1. validates the canonical invocation shape — before any network call;
  2. resolves the credential profile and checks provider/mode
     compatibility — before any secret is read;
  3. counts the rendered request with the profile's own counting endpoint
     (`input_tokens` for OpenAI, `count_tokens` for Anthropic);
  4. refuses when the count exceeds the profile's usable window — the
     billed call never happens;
  5. dispatches and binds the normalized result.
- The returned record carries a runtime-assigned `invocation_id`
  (`inv-…`), `model_epoch` (0 while inference runs outside a run
  session), the model profile, provider, credential profile ID and mode,
  the counted input tokens, provider request ID, stop reason, normalized
  blocks and usage — never a secret.
- `harness infer --model … --credential … [--invocation FILE]` exercises
  the whole path: file or stdin JSON in, a versioned schema response out.
  It performs one real call on explicit request; API keys are billed and
  plan calls count against plan quota. The command is stateless — it
  opens no runtime store.
- Exit codes: 2 for invalid invocation JSON/shape, unknown model or
  credential profile, credential/provider mismatch, unreadable file and
  over-window (`context_window`); 8 for `usage_limit`, `authentication`,
  `model_unavailable` and `provider_unavailable`; the wire code is the
  provider reason.

## Rules enforced

- Count-before-dispatch: an over-window invocation is refused on the
  counting call alone — the tests assert the billed endpoint was never
  requested.
- No silent fallback: `usage_limit` surfaces as `usage_limit` (exit 8);
  nothing retries on a metered key.
- Provider continuations still cannot cross providers, and a malformed
  invocation can no longer crash the validator (non-list `items`/`tools`
  and non-object blocks raise `InvalidSnapshot` — a latent `TypeError`
  found while writing the admission tests).
- Secrets appear only as bearer headers; tests assert they occur in no
  record, response or error.

## Verification

- `tests/test_inference.py` (10 tests): count-then-dispatch ordering,
  invocation binding and evidence fields, over-window refusal before the
  billed call, both providers, plan-mode dispatch through
  `fresh_access_token`, error reasons, CLI schema validity, file/stdin
  input, TTY refusal and secret-free output — all against a loopback stub.
- `tests/test_providers.py` still passes after the validator hardening.

## Honest limits

- `model_epoch` is 0: there is no run session to assign epochs yet. When
  the session store lands, `admit` takes the session's epoch rather than
  minting its own.
- One call per command; there is no conversation persistence, tool loop
  or budget ledger. Admission into runs is the remaining A1 work.
- Output-token reservation is folded into each profile's usable window
  rather than computed per call.
