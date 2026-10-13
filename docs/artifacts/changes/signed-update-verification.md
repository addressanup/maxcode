# Signed update verification

2026-05, installation/diagnostics D1, work in progress.

P2 requires updates to verify package integrity and a signature from a
trusted release key before installation, reject incompatible platform
packages, and not silently break active process ownership. The install
itself stays with the package mechanism; `harness update` is the gate
that must pass first.

## What is implemented

- `harness update --manifest PATH --package PATH [--signature PATH]
  [--key PATH]` verifies a detached RS256 signature over the exact
  manifest bytes. The signature defaults to `MANIFEST.sig`. RS256
  verification is pure Python (RSASSA-PKCS1-v1_5 with SHA-256, constant
  -time compare), the same construction the ChatGPT sign-in path uses;
  no new dependency is added.
- The trust anchor is explicit: a `release.jwk` RSA public JWK pinned in
  the private state directory, or a `--key` path the user names. Either
  way the file must be a regular, owner-only 0600 file, and a missing
  anchor fails `release_key_missing` (exit 8) rather than trusting
  nothing silently.
- After the signature verifies, the manifest must satisfy: `schema: 1`,
  `platform` equal to this host (`darwin-arm64`, `linux-x86_64`, ...),
  `release` newer than the installed `VERSION`, `runtime_format` at
  least the current `RUNTIME_FORMAT` (an older format would downgrade
  live state semantics), and a 64-hex `package_sha256` that the package
  file streams to exactly.
- With a state directory present, unsettled tasks or unreadable state
  block the update with exit 11 — an update must not replace code under
  live supervisors.
- A successful gate reports the verified fields and an honest
  `install` note: verification only; the package mechanism performs the
  swap.

## Verified

- A correctly signed manifest for this platform verifies end to end,
  CLI included, with schema-valid output.
- A signature over different bytes, a foreign platform, a wrong digest,
  a stale release version and a lower runtime format are each refused
  with exit 2.
- A missing pinned key, malformed JWK and a world-readable key each
  fail honestly (8 or 2).
- A queued task blocks the gate with `Conflict`/exit 11.
- Key material in tests is a throwaway pair generated for the suite;
  signing is pure Python via the public exponent path in reverse, so no
  `openssl` dependency enters the test run.

## Honest limits

- The gate verifies; it does not install, swap or roll back binaries.
  Installing is deliberately the supported package mechanism's job —
  the same contract P3 leaves to it for uninstall.
- No release key ships with the repository; pinning `release.jwk` is a
  deliberate operator act. Until a real release program publishes a
  key, `--key` and the state-dir anchor carry equal trust — the gate is
  the mechanism, the anchor is policy the operator installs.
- `release` ordering is numeric dotted compare only; pre-release tags
  are rejected rather than parsed.
- The check reads the whole package once for its digest — bounded work,
  no package contents are trusted beyond the signature.
