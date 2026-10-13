# Native Xcode diagnostic fixture

2026-05, installation/diagnostics AT-13, work in progress.

AT-13 requires a controlled fixture that runs an installed native Xcode
build/check on macOS — no Docker image or Linux VM — recording toolchain
versions and enforcement evidence. `--fixture xcode` is that fixture.

## What is implemented

- `xcode.capability()` probes the real toolchain: macOS only, then
  `xcodebuild -version` and `swiftc --version` must run and parse. The
  report carries the exact tool paths and versions the run will use;
  every miss reports a reason (`xcode_platform_unsupported`,
  `xcodebuild_unavailable`, `xcodebuild_error`, `swiftc_unavailable`,
  `swiftc_error`). `require_available` gates `harness run --fixture
  xcode` at admission, exit 8 with `xcode_unavailable`.
- The fixture config is closed — `{"fixture": "xcode", "output_limit"}`
  — so submit validates it like every other fixture. `submit` refuses
  `--sandbox` for the fixture: the check needs developer services and
  compiler caches the command sandbox cannot express, and an admitted
  run that cannot work inside the fence would be dishonest.
- `XcodeBroker.run_xcode` spawns the stdlib-only `xcode_fixture.py`
  driver as the owned child (360 s bound, merged output into the
  retained stream). The probe re-runs at launch and passes the probed
  tool paths as explicit argv — the driver never sniffs PATH, so the
  run uses exactly the toolchain the probe reported. A sandboxed
  snapshot or an unavailable toolchain stops with an honest reason
  before any child.
- The driver records `xcodebuild_version`, `xcode_select`,
  `swiftc_version`, then compiles a fixed Swift program into a
  temporary directory and runs it (`compile`/`run` evidence lines).
  Output lands in the retained stream and replays through `attach`
  under L2 redaction.
- `doctor` gains an `xcode` report and an `xcode_fixture` capability
  flag driven by the live probe.
- Snapshots label the profile `trusted_xcode_fixture`.

## Verified

- Real run on this Mac (Xcode 27.0, Swift 6.4): `run --fixture xcode`
  supervised to `finished`, and `attach` replays the evidence lines —
  version probes plus an actual `swiftc` compile of the check program
  and its `xcode-check true` output.
- Unit tests cover the closed config, the sandbox refusal, driver
  evidence and failure paths against a stub toolchain pinned on the
  suite's interpreter, the platform gate (`xcode_platform_unsupported`
  off macOS), CLI flag guards, and a supervised end-to-end run with a
  stubbed capability report.

## Honest limits

- The fixture deliberately runs outside the command sandbox and outside
  every resource-limit control — `require_limits` already refuses the
  fixture as `fixture_unsupported`. Its enforcement evidence is the
  owned process record, bounded output and recorded toolchain identity,
  not a fenced filesystem.
- The check is a compile-and-run probe, not a project build; the
  contract asks for evidence that a real installed Xcode works, and
  `swiftc` compiling a fixed program is the deterministic form of that.
- Probes hit the real toolchain each call (`xcodebuild -version`,
  `swiftc --version`, bounded by a 60 s timeout) — there is no cached
  capability.
