# ChatGPT plan sign-in

2026-05, provider sign-in, work in progress.

`harness auth login chatgpt` signs a ChatGPT plan in through the browser
(OpenID flow, `auth.openai.com`) and stores the issued token set so the
built-in agent can call the Responses API on the plan's quota. This is the
`chatgpt_plan` credential mode from `provider-sign-in.md`, implemented.

## What is implemented

- `harness auth login chatgpt [--label NAME] [--profile cred-…]`
  `[--store auto|keychain|secret-service|file] [--timeout SECONDS]`.
- Discovery: endpoints come from the issuer's OpenID configuration
  (`/.well-known/openid-configuration`); tests inject a loopback issuer.
- Flow: a persistent opaque host ID (SHA-256 of a random `0600` file in the
  config dir, never the machine name); fresh `state`, `nonce` and PKCE
  (S256); a loopback listener on a random port; the browser is opened and
  the URL is printed when launch fails or `--timeout` expires.
- ID-token validation in pure Python (no new dependencies): RS256 signature
  against the issuer JWKS (`alg`/`kid` must match), issuer, audience,
  nonce, expiry and the `chatgpt.plan_usage` scope.
- Token set (access, refresh, `id_token`, `client_id`, expiry, earliest
  refresh) is stored only after validation, in the chosen store; the
  profile carries `client_id` and `needs_sign_in` metadata, never tokens.
- Dispatch: `fresh_access_token` refreshes when the access token is within
  60 s of expiry or past `earliest_refresh_at`, under a per-profile file
  lock; the loser re-reads the stored set after acquiring the lock, so a
  flock of waiters makes one refresh call. Rotated refresh tokens are
  persisted. A rejected refresh clears the stored set and sets
  `needs_sign_in`.
- Reauth: `login --profile cred-…` keeps the profile's `client_id`, passes
  the still-valid `id_token` as `id_token_hint` in the authorization URL
  only (never in any response), and refuses if the issued client differs.
- Logout: `auth logout` posts refresh-token revocation first, then clears
  the stored set even when revocation is unconfirmed; the response reports
  `revocation` honestly (`confirmed` or `unconfirmed`), and an unreachable
  service or an already-missing stored set can never keep the profile.

## Hard rules enforced

- No silent fallback to a metered key: `usage_limit` from a plan call
  stays a `usage_limit` failure.
- Plan requests are shaped in `providers.py` at build time:
  `store: false`, `stream: true`, no output cap or temperature.
- The token set never appears in profiles, logs, exports or responses.
- Sandboxed commands cannot reach the config dir or the stores (unchanged).

## Verification

- 17 tests (`tests/test_chatgpt_auth.py`) drive a fake authorization server
  on loopback: real HTTP, real RSA-signed JWTs, real PKCE. They cover state
  and nonce mismatch, bad signature, wrong issuer/audience, missing plan
  scope, code exchange, refresh and rotation, four concurrent refreshers
  sharing one refresh call, refresh rejection → `needs_sign_in`, reauth
  preserving `client_id`, a different issued client being refused, and
  revocation reporting on logout.
- `test_providers.py` checks dispatch uses the fresh access token as the
  bearer and that the catalog probe takes the same mode-aware path.
- The suite is pinned to the protected-file store so nothing touches the
  real Keychain; a post-suite sweep confirmed zero `com.maxcode.harness`
  items.

## Honest limits

- Live sign-in succeeded on 21 October 2026 after the audience-array
  compatibility repair below. Complete built-in agent execution with plan
  credentials remains blocked: the required preflight token-count endpoint
  rejects this credential with HTTP 401 before inference. No local estimate
  or alternate billing path is substituted.
- Device-code sign-in (headless hosts) is not implemented; login requires
  a browser or a second machine to complete the URL.
- The plan path depends on OpenAI continuing to accept these token
  parameters on the Responses API.

## 21 October 2026 live compatibility repair

Tier 3, solo assurance. The first real OAuth attempt rejected an ID token
whose `aud` is an array containing the issued client ID. Support the OIDC
string/array forms while retaining signature, issuer, nonce, expiry and
exact client checks. Multiple audiences require a matching authorized party;
any supplied `azp` must match. Reject malformed arrays and foreign audiences.
The plan model catalog also uses `models[].slug`, rather than the API-key
catalog's `data[].id`; doctor now preserves visible slugs in server order.

Acceptance: signed fake tokens cover valid arrays, foreign/malformed arrays
and authorized-party mismatches; failed logins store no profile. The existing
authentication suite still covers signature, nonce, scope, refresh and
revocation. The catalog test covers visibility, order, duplicates and absent
slugs. Repeat live sign-in and catalog access without recording tokens.
Rollback reverts these parser changes; no schema, format or existing stored
credential migration is involved. Do not relax a failed audience comparison
or bypass counting to make a live request succeed.

Observed: live sign-in stores a ChatGPT plan profile in the OS keychain,
and the live account catalog lists `gpt-6.1-sol`. A workspace-bound built-in
task stops with `authentication` before any model invocation because
`POST /v1/responses/input_tokens` returns 401, “This ChatPass credential is
not authorized for the requested operation.” This is an integration gap,
not a completed coding task. Official flow and catalog references:
[registration](https://developers.openai.com/siwc/token-sharing-open-source/sign-in),
[models and inference](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference).
