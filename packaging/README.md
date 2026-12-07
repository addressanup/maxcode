# Release Packaging & Signing

Maxcode v1 is distributed as free, open-source local software for:
- **macOS (Apple Silicon):** Homebrew (`python@3.12`)
- **Ubuntu 24.04 & 26.04 LTS (ARM and Intel/AMD):** `.deb` packages with an AppArmor profile for `bubblewrap`

Model-provider usage (OpenAI, Anthropic, Codex CLI, Claude Code) is billed separately by the user's chosen provider.

---

## 1. Create an official release signing key (once)

Keep the private key offline and never commit it to Git.

```sh
.venv/bin/python packaging/sign_release.py keygen \
  --public dist/release.jwk \
  --private ~/secure-keys/maxcode-release-private.jwk \
  --bits 3072
```

Users pin `release.jwk` in their state directory (`~/.local/state/maxcode/release.jwk`, mode `0600`) so `harness update` verifies every release before installation.

---

## 2. Build Ubuntu `.deb` packages (`arm64` and `amd64`)

```sh
.venv/bin/python packaging/debian/build_deb.py \
  --output-dir dist \
  --release-key dist/release.jwk \
  --sign-key ~/secure-keys/maxcode-release-private.jwk
```

Each `.deb` installs:
- `/usr/bin/harness` and `/usr/lib/maxcode/src/`
- `/etc/apparmor.d/maxcode-bwrap` (allows `bubblewrap` unprivileged user namespaces on Ubuntu 24.04/26.04)
- `/usr/share/maxcode/release.jwk` (when `--release-key` is supplied)

Uninstalling the `.deb` preserves all user tasks, workspaces, and credentials (use `harness state remove` to delete saved state intentionally).

---

## 3. Build macOS Homebrew release bundle & formula

```sh
.venv/bin/python packaging/homebrew/build_release.py \
  --output-dir dist \
  --release-key dist/release.jwk \
  --sign-key ~/secure-keys/maxcode-release-private.jwk
```

This creates:
- `dist/maxcode-<version>.tar.gz`
- `dist/maxcode.rb` (Homebrew formula using `python@3.12`)
- `dist/maxcode-<version>-darwin-arm64.manifest.json` and `.sig`

Pass `--wheelhouse DIR` to vendor the pinned runtime wheels inside the tarball for 100% offline Homebrew installs.

---

## 4. Verify a release before installing

```sh
harness update \
  --manifest dist/maxcode-<version>-darwin-arm64.manifest.json \
  --package dist/maxcode-<version>.tar.gz \
  --key dist/release.jwk
```
