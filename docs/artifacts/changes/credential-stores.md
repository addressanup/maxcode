# Credential stores and auth commands

Implements the credential-profile half of the
[credential storage design](credential-storage-design.md): profile index,
three secret stores, `auth status|add-key|logout`, and doctor reporting.
ChatGPT `auth login` and its refresh/revocation flow are a later slice; the
index and store contracts already accept its token-set items.

## What landed

- **Profile index** `credential-profiles.json` in the per-user config
  directory (`~/Library/Application Support/maxcode` on macOS,
  `$XDG_CONFIG_HOME/maxcode` or `~/.config/maxcode` on Linux). The directory
  is forced to `0700`, the file is written to `0600` through a temp file and
  atomic rename, and every read refuses an index that is not owner-only. The
  index holds IDs, providers, modes, stores, labels and display identities —
  never secrets.
- **File store**: `credentials/<profile>.json`, `0600`, atomic write, owner
  and mode checked on every read.
- **Keychain** (macOS): Security-framework calls through `ctypes`, service
  `maxcode`, account = profile ID. The `security` CLI is deliberately unused:
  its `-w` flag would place the secret in the process list, which its manual
  warns against and the design forbids.
- **Secret Service** (Linux): `secret-tool store/lookup/clear` with the
  secret on stdin and attributes `application=maxcode profile=<id>`. A probe
  lookup reports availability; a missing tool or dead service refuses.
- **Environment**: `OPENAI_API_KEY`/`ANTHROPIC_API_KEY` are reported as
  foreground-only sources by `auth status` and doctor; they are never
  persisted.
- **`auth add-key`** reads the key from a pipe or an echo-off prompt —
  never an argument — trims surrounding whitespace, rejects empty or
  interior-whitespace values, stores under `--store
  auto|keychain|secret-service|file`, and rolls the store item back if the
  index write fails. `auto` picks this platform's OS store and refuses with
  the `--store file` hint when none works; the file store is never a silent
  fallback (confirmed default 1).
- **`auth status`** lists profiles (values never), each store's availability
  and environment presence. **`auth logout`** removes the profile's store
  item then its index entry.
- **Doctor** reports the same `credentials` block and lifts
  `credential_store` when any store works.
- Secret values never reach command arguments, responses, logs or records;
  the run record keeps the profile ID and mode only (V1) once runs consume
  them.

## Boundary

- `auth` commands never open the state directory.
- `read_secret` is the only path that returns an item, for the dispatching
  process to hold in memory; it turns a missing/unreadable item into
  `credential_unavailable` so a locked or stripped store pauses work instead
  of degrading.
- The command sandbox already hides the config directory; a planted
  credential stays unreadable inside Seatbelt/bubblewrap (tested live).

## Verification

- 19 unit tests cover both file stores, the simulated `secret-tool` paths
  (stdin, lookups, clears, failures) plus a real-subprocess stub `secret-tool`
  on PATH, index lifecycle and corruption, store
  selection and refusal, the CLI paths (pipe, echo-off prompt, schema
  validity, no state directory), doctor reporting and sandbox hiding.
- Live on this Mac: `add-key --store auto` wrote a real Keychain item,
  `status` showed it available, `logout` removed item and index entry, and a
  direct ctypes round trip verified put/get/upsert/delete with nothing left
  behind.
- Opt-in platform tests (`MAXCODE_KEYCHAIN=1`, `MAXCODE_SECRET_SERVICE=1`)
  exercise the same round trip and cleanup on each real store.

## Still open

- `auth login chatgpt`: browser sign-in, dynamic client registration, PKCE,
  ID-token validation, refresh locking and revocation.
- Credential consumption at dispatch: runs do not read profiles yet; V1
  recording of profile ID and mode lands with the inference path.
- Linux container qualification of the Secret Service path.

Built on the disk-limit commit `57fbb83`.
