# Credential storage and sign-in design

Tier 2, solo assurance, planning only, based on
`84e3bb1b996609568d96b96b8985ef91cbd1443e`. On 11 October 2026 the user asked for a
detailed design of how maxcode stores API keys and ChatGPT plan sign-in. It
applies the [sign-in rules](provider-sign-in.md), S1, B2, P3 and the
[same-user sandboxes](release-platform-decision.md) to the A1 build. The user
has confirmed the defaults listed at the end. On 12 October 2026 the profile
index, all three secret stores and `auth status|add-key|logout`
[landed](credential-stores.md); the ChatGPT `login` flow remains unimplemented.

## What is stored where

| Item | Holds secrets | Location |
|---|---|---|
| Credential profile index | No | `credential-profiles.json` in the per-user config directory: `~/Library/Application Support/maxcode/` on macOS, `$XDG_CONFIG_HOME/maxcode/` (default `~/.config/maxcode/`) on Linux. Directory 0700, file 0600. |
| API key | Yes | One store item per profile. |
| ChatGPT token set | Yes | One store item per profile: access, refresh and ID tokens, expiry, `earliest_refresh_at`, granted scopes, issuer and subject. |
| ChatGPT host ID | No | In the profile index; one per machine and user, created before the first sign-in and reused. |
| Run record | No | The profile ID and credential mode only (V1). |

A profile has an ID (`cred-` plus a random UUID), provider (`openai` or
`anthropic`), mode (`api_key` or `chatgpt_plan`), label, store kind, display
identity (account email or the last four key characters) and, for ChatGPT, the
issued `client_id`. Each ChatGPT account keeps its own `client_id` and token set,
as OpenAI requires. Profiles are per user, not per state directory, so every
state directory on the machine shares them.

## Stores

| Store | Platform | Access | Notes |
|---|---|---|---|
| Keychain | macOS | Security framework calls through `ctypes`; generic-password items, service `maxcode`, account = profile ID | Never pass a secret as a command argument: other processes of the user can read the process list, and the `security` manual recommends a prompt instead. Keychain access lists name the calling program, so a changed interpreter can prompt; qualify with the packaged binary. |
| Secret Service | Linux | `secret-tool store` reading the secret from stdin, `lookup`, `clear`; attributes `application=maxcode`, `profile=<id>` | Needs a session bus, a running secret service and the `secret-tool` program. Doctor reports each. |
| Protected file | Both | `credentials/<profile>.json` under the config directory, 0600, written to a temporary file, flushed and renamed; owner and mode checked on every read, as the state directory already does | The documented protected store S1 allows. It is weaker than an OS store, and doctor says so. |
| Environment | Both | `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` for one foreground command | Never persisted. Service-managed runs ignore it, so a run started from the environment stays foreground. Doctor names the source. |

Codex offers `file`, `keyring` and `auto` (OS store, else file); Claude Code
uses the Keychain on macOS, falls back to a 0600 file when the Keychain refuses
a write, and uses a 0600 file on Linux. OpenAI's own sign-in guide stores the
token set in a 0600 file with atomic replacement.
[Codex credential storage](https://github.com/openai/codex/blob/main/codex-rs/login/src/auth/storage.rs),
[Claude Code authentication](https://code.claude.com/docs/en/authentication),
[OpenAI sign-in storage](https://developers.openai.com/siwc/token-sharing-open-source/sign-in),
[secret-tool manual](https://man.archlinux.org/man/core/libsecret/secret-tool.1.en).

## Who can read secrets

Only the runtime process that sends a model request reads a secret, at
dispatch, and keeps it in memory for that request. Tool and agent processes
start from a fresh minimal environment, as the diagnostic children already do.
Their sandbox denies the config directory and the credential files. The
Seatbelt profile must also deny the Keychain services, and the Linux sandbox
must not expose the session bus that reaches the Secret Service. Tests prove a
sandboxed process cannot read a planted credential. Errors, events, exports and
logs never contain secret values or authorization URLs that carry an
`id_token_hint`.

## API keys

- `harness auth add-key --provider openai|anthropic [--label NAME] [--store auto|keychain|secret-service|file]`
  reads the key from stdin with echo off, or from a pipe, never from the command
  line, and trims surrounding whitespace.
- An optional check lists the provider's models. Doctor says beforehand that it
  uses the network and is not billed (B2).
- Anthropic keys funded by Max or Team monthly API credits are ordinary keys.

## ChatGPT plan sign-in

`harness auth login chatgpt [--label NAME]`:

1. Create or reuse this machine's host ID (a JWK-thumbprint or `urn:uuid` value).
2. Listen on `127.0.0.1` at a random port, and create fresh `state`, `nonce` and
   PKCE values.
3. Open the system browser at OpenAI's authorize endpoint, using
   `dynamic_agent_client` for a new registration or the saved `client_id`.
   Print the URL when no browser opens.
4. On the callback, check `state`, exchange the code with the PKCE verifier,
   and validate the ID token's signature, issuer, audience, nonce and expiry and
   the granted plan-usage scope. Only then store the token set.
5. Show a one-time notice: "You're using your ChatGPT plan", with the manage
   usage link <https://chatgpt.com/settings/usage>. Status output then shows
   "Using ChatGPT plan" for runs that use it.

**Refresh.** Refresh near expiry and not before `earliest_refresh_at`, with the
saved `client_id`. Access tokens last an hour; each refresh returns a new
30-day refresh token. Concurrent runs share a profile, so refreshes take a
private per-profile lock in the config directory, then re-read the store
before refreshing, since another process could already have done it. The new
token set replaces the old one in one write. A rejected refresh marks the
profile as needing sign-in and pauses its runs (U2).

**Sign-out.** `harness auth logout PROFILE` revokes the refresh token at the
revocation endpoint, retrying network and server errors with backoff. If
revocation stays unconfirmed, it clears the tokens anyway and says so; the user
can disconnect maxcode in ChatGPT settings. It keeps the `client_id` and host
ID for a later sign-in.

**Limits.** A usage-limit error pauses the run with the manage-usage link and
never switches to an API key. ChatGPT Plus has a five-hour limit shared across
all apps using the plan; Pro has none
([accounts and sessions](https://developers.openai.com/siwc/token-sharing-open-source/profiles-and-sessions),
[token reference](https://developers.openai.com/siwc/token-sharing-open-source/token-reference)).

**Headless machines.** OpenAI's guide for this program describes browser
sign-in and moving credentials to a self-hosted VM, not a device-code flow.
The first release signs in through a browser on the same machine; moving
credentials to a remote host is later work.

## Claude

maxcode stores nothing for Claude plans. It never reads Claude Code's
Keychain item or `.credentials.json`, never offers a Claude login, and leaves
sign-in to Claude Code itself. Doctor reports only whether Claude Code is
installed. The built-in agent uses Claude through API keys.

## Removal and diagnostics

`harness auth status` lists profiles with provider, mode, store, availability
and expiry, never values. `harness doctor` includes the same report (B2).
Uninstallation lets the user keep or remove every maxcode credential item and
the profile index (P3). A locked or missing store pauses the run with
`credential_unavailable`; maxcode never falls back to another store or key.

## Tests for A1

- Unit tests with fake stores for every path, including locked stores, corrupt
  files, wrong modes and owners.
- Opt-in native tests that write and remove throwaway Keychain and Secret
  Service items, confirming cleanup, like the launchd probes.
- Two processes refreshing one profile at once make one refresh request and
  both use the new tokens.
- A local fake authorization server covers the sign-in, refresh, revocation
  and error paths; default tests never contact OpenAI.
- Redaction tests over events, exports, errors and logs.
- Sandboxed processes cannot read the store (AT-16).

## Confirmed defaults

The user accepted these defaults on 11 October 2026.

1. **No usable OS store** (common on headless Linux): refuse and explain,
   unless the user chose the file store. Codex and Claude Code fall back to a
   file automatically; an explicit choice keeps the weaker store visible.
2. **Environment variables**: allowed for foreground commands only.
3. **No new dependency**: `ctypes` on macOS and `secret-tool` on Linux rather
   than adding the `keyring` package.
4. **Command names**: `harness auth status|add-key|login|logout`. The C1
   command contract must add them when A1 builds them.

## Scope and rollback

Documentation only. The specification and architecture now name the
documented protected file store next to the OS store, matching S1, and the A1
backlog row links this design. No code, credential, provider call, schema or
dependency is added. Rollback reverts the document edits.

## Verification and self-review

Verified source candidate: `ec01576c56c805f9e394715bfb179266b9f214c2`.

11 October 2026, documentation only. All 48 Markdown files and 462 local
links/anchors, code fences and diff whitespace pass. The 73 numbered
requirements and 29 release-test rows are unchanged. Each provider fact was read
from its linked source on this date: OpenAI's sign-in, accounts and token
pages, Codex's storage code, Claude Code's authentication page and the
`secret-tool` manual. The macOS `security` manual was read on the diagnostic
Mac. No Python, schema, dependency or CI file changed, so runtime suites were
not rerun.

Solo self-review checked that no text describes reading another product's
credentials, that every secret path keeps values out of arguments, logs and
records, that the wording matches S1, and that the open defaults are marked as
proposals. This is self-review, not a security audit.
