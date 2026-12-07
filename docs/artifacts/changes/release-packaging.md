# Part 4: Release packaging, signing, and Linux Landlock fallback

Tier 3, solo assurance, branched from `feat/eval-runner` (`bcbf428`).

## Scope and changes

Implements the Part 4 release-packaging slice based on the user's confirmed
choices (open-source / free local tool, **Homebrew** on macOS Apple Silicon,
**`.deb` packages** on Ubuntu 24.04/26.04 LTS for `arm64` and `amd64`):

1. **Release signing & key generation (`src/harness_runtime/release_sign.py`,
   `packaging/sign_release.py`):**
   - Generates RSA-2048/3072 release keypairs (`release.jwk` + owner-only
     private key, mode `0600` from creation) using OpenSSL + pure-Python JWK
     serialization.
   - Creates schema-1 release manifests and detached RS256 `.sig` files that
     self-verify against `release_verify.py` and pass `harness update`.
2. **Ubuntu `.deb` builder & AppArmor profile
   (`packaging/debian/build_deb.py`, `packaging/debian/apparmor/maxcode-bwrap`):**
   - Pure-Python reproducible `.deb` archive builder for `arm64` and `amd64`
     (targeting `python3 >= 3.12` on Ubuntu 24.04/26.04).
   - Ships `/etc/apparmor.d/maxcode-bwrap` (AppArmor 4.0 `userns,` rule) with
     `postinst` reload so `bubblewrap` works out of the box on Ubuntu, plus a
     `prerm` notice preserving user state and workspaces.
3. **macOS Homebrew formula & release bundle
   (`packaging/homebrew/build_release.py`, `packaging/README.md`):**
   - Builds reproducible release tarballs (with optional `--wheelhouse` offline
     vendoring) and renders `maxcode.rb` targeting Apple Silicon macOS with
     `python@3.12`, honest Z1 caveats, and a `harness doctor` test block.
4. **Linux Landlock backup sandbox (`src/harness_runtime/landlock_exec.py`,
   `src/harness_runtime/sandbox.py`, `diagnostic-cli.v1.schema.json`):**
   - Pure-Python `ctypes` Linux Landlock ABI v4+ helper enforcing filesystem
     allow-list confinement (hiding state, config, secrets, and `/run/user`)
     and TCP network denial when `bubblewrap` is unavailable.
   - Automatically probed as a fallback on Linux when `bubblewrap` fails due to
     blocked user namespaces or missing binary.
   - Honestly reports Landlock's limits (no PID/mount namespaces, no UDP
     filtering, and `git_rewrite` reported as `unsupported` in `sandbox check`).

## Verification

- `tests/test_packaging.py`: tests RSA keygen/signing/verification roundtrip,
  tamper rejection, `.deb` reproducibility & structure for `arm64`/`amd64`,
  Homebrew tarball + `ruby -c` formula syntax + live macOS `verify_release`,
  Landlock kernel struct ABI sizes, rule expansion, fallback probe, and CLI
  schema validation.
- Static checks: `ruff`, `mypy`, Python 3.9 AST parsing, and regression suites
  (`test_packaging`, `test_release_verify`, `test_sandbox`, `test_eval_runner`).

## Honest limits

- No official private release key is committed to this repository; generating
  and storing the production key offline is an operator step.
- Live Linux container execution of `.deb` installation and Landlock kernel
  enforcement depends on a Linux 6.7+ host/container and remains part of target
  host qualification.
