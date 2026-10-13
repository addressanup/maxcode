# Doctor diagnostics completeness

2026-05, distribution D1 / diagnostics B2, work in progress.

`harness doctor` already reported platform, versions, Git, credentials,
sandbox, resource-limit and service probes. Its flat `capabilities` map
still carried dev-era `false` values for features that have since landed
— `coding_agents`, `approval_enforcement`, `verification` and
`resource_limits` — so diagnostics understated the runtime.

## What is implemented

- Landed features now report true: `coding_agents`,
  `approval_enforcement`, `verification`, `model_switching`,
  `context_management`, `pause_resume` and `retention_purge`.
- Probe-derived flags follow the live probe instead of a constant:
  `resource_limits` is true when any declared control is enforced on
  this host (Linux cgroup/tmpfs controls, false on macOS), and
  `command_sandbox` mirrors the sandbox backend's actual probe.
- B2's permission check reports as `permissions.state_directory`: the
  enforced owner/mode/writability of the state directory after ensure.
  A directory that fails enforcement still surfaces as the typed
  `StorageError` before the report — the report is the affirmative side
  of the check, not a replacement for it.
- `security_isolation` stays false: model-directed file operations are
  policy-gated, and only spawned commands run inside the OS sandbox —
  the flag flips when all model-directed effects are fenced.
- `remote_listener` and `resource_broker` stay false; nothing provides
  either.

## Verified

- `test_doctor_reports_permissions_and_landed_capabilities` asserts the
  permission report against the live state directory, compares the
  sandbox and resource-limit flags to their probes, and pins the
  intentionally-false capabilities.
- The resource-limit doctor test compares the flag against
  `capability()` instead of a constant, so it holds on hosts where
  controls are enforced as well as hosts where they are not.

## Honest limits

- `permissions` covers the state directory only; credential-store file
  modes are already reported per store under `credentials.stores`.
- Capability booleans assert feature presence, not correctness — the
  test suites carry the behavioral evidence each name cites.
- `doctor` still creates the state directory as a side effect of
  reporting it; a broken pre-existing directory surfaces as an error
  result rather than a `permissions` row showing failure.
