# Claude Code: the tested external-agent adapter

2026-10, external-agent adapter E1, work in progress.

`harness run --fixture claude` submits a task executed by the user's own
installed Claude Code binary. The adapter is the first external-agent
adapter: an external coding agent driven through one pinned,
machine-readable launch mode, with its result normalized into a durable
record the runtime controls.

## What is implemented

- `harness run --fixture claude --task …` (or `--task-file`) submits an
  external-agent task. Optional `--claude-binary PATH` overrides the
  `PATH` lookup; `--timeout-seconds` (1–3600, default 600) bounds the
  run's lifetime; `--output-limit` bounds retained output; `--contract`
  declares a completion contract. Agent-only flags (`--model`,
  `--credential`, `--instructions`, `--tools`, `--policy`,
  `--max-steps`) and process-fixture flags (`--steps`,
  `--interval-ms`, `--lifetime-seconds`) are rejected at submit;
  Claude-only flags are rejected on other fixtures.
- `store.claude_config` validates the durable request: fixture name,
  bounded task text (1–16384 chars), nullable binary path, bounded
  timeout and output limit, and the shared completion-contract
  validator. The snapshot reports `execution_profile: "external_agent"`.
- A claude task bound to `--repository` runs inside the prepared
  worktree (the supervisor's workspace preparation is fixture-generic),
  and a declared contract makes it verification-eligible: the same
  `harness verify` → `harness accept` → `harness export` arc as agent
  runs — candidate capture, disposable-copy checks, baseline
  classification, atomic acceptance and redacted export — applies
  unchanged. A contract on a workspace-less task verifies nothing:
  `verify` refuses it honestly (the task has no Git workspace).
- `claude_adapter.discover` locates the binary (explicit path or
  `PATH`) and probes `--version` with a 5 s cap and a bounded capture.
  Failure is a report, not an exception — `available` false plus an
  `error_code` (`claude_binary_not_found`,
  `claude_version_probe_failed`, `claude_version_unreadable`) — so
  `doctor` can report an honest capability. A found binary reports
  `version`, the `TESTED_VERSION` pin (2.1.291) and `compatible` (same
  major).
- One pinned launch mode: `claude -p TASK --output-format json
  --permission-mode bypassPermissions --permission-prompts none
  --no-session-persistence --prompt-suggestions false`. Print mode is
  the non-interactive surface; the JSON document is the result wire.
  `--no-session-persistence` is pinned because a restored transcript is
  not resumed execution.
- `ClaudeBroker` extends the shared process broker: one admitted child
  (`purpose: external_agent` — admitted only when the task's config is
  the claude fixture), owner-fenced `started`/`append_output`, the
  lifetime cap and the owned SIGTERM/SIGKILL cancellation path. Child
  output mirrors to the bounded task output stream as it arrives, and
  the adapter additionally buffers up to `output_limit` bytes for
  result parsing. The child runs the task's workspace `cwd` and the
  declared sandbox — under `--sandbox`, `policy_for` confines
  filesystem writes, the user's `~/.claude` directory is made writable
  when present, and network is allowed because the agent's own API
  calls need it.
- The child environment is the minimal `child_environment` plus `HOME`,
  `TERM`, `USER` and `TMPDIR` (Claude reaches its own sign-in through
  the user's HOME); no provider credentials and no `PYTHONPATH` are
  inherited. The runtime never reads Claude Code's credentials.
- `parse_result` normalizes the final JSON result document: a document
  with `type: "result"` parses to `parse: ok` with `is_error`,
  `result` (4 KiB cap), `session_id`, `num_turns`, `duration_ms`
  (integer) and `cost_usd_millionths` (integer — canonical records
  carry no floats). Anything else is `parse: unreadable`. The verdict
  gains `adapter: claude-code`, the discovered `version`,
  `compatible`, `launch_mode: print` and the process `exit_code`.
- `store.record_external_result` commits the normalized verdict as the
  `external_agent.settled` task event (`payload.adapter`) under owner
  fencing and expected-generation fencing.
- External-agent tasks bind no diagnostic session — the session table
  is scoped to run-attempt identity (immutable `run_id`), and a
  resumed attempt carries a new run_id the session cannot take. The
  canonical record is the settled verdict and the task-control stream;
  `bind_session` refuses claude tasks. This mirrors the agent
  treatment: `payload.session` stays absent from their events.
- Lifecycle: an owner-lost claude run reconciles to `interrupted`
  (unsettled resources record `unknown`); `harness resume` requeues
  only an `interrupted` claude run — `--no-session-persistence` means
  resume is task re-execution under a fresh attempt, not transcript
  continuation, and a bound worktree is reused as found (an orphaned
  prior child may have left partial edits). `finished`/`failed` runs
  refuse resume; retry by submitting again. Cancellation during the
  run reports `cancelled`/`fixture_termination_confirmed` — a recorded
  stop outranks an ambiguous adapter verdict.
- Admission and termination settle per attempt: `process_admit` and
  run finish check only the current run's resources — a lost attempt's
  `unknown` children are retained evidence (the owner is gone and the
  records are never replayed), not permanent blockers. A
  `linux_subreaper` scope still requires a verified `empty` state: an
  unknown descendant set refuses admission honestly.
- The supervisor maps the verdict to an honest settlement: a missing
  binary fails with the discovery `error_code` before launch;
  `parse != "ok"` finishes `failed` `external_result_unreadable`;
  `is_error` finishes `failed` `external_agent_error`; a parsed
  non-error result finishes normally with the child's exit code.
- `doctor` reports `external_adapters.claude-code`: the CAPABILITIES
  record (enforced vs not-enforced guarantees, credential posture and
  the Anthropic Commercial Terms note) plus live `discovery` output.
  `capabilities.external_agent_adapter` is true only when a binary is
  discovered.
- Schema: `execution_profile` gains `external_agent`, `config` gains
  the `claude` branch, `externalAdapterResult` is the settled-record
  shape, `payload.adapter` carries it, and doctor gains required
  `external_adapters` with the `claude-code` descriptor.

## Verified

- 18 tests (`tests/test_claude_adapter.py`), green on macOS and
  Debian: versioned discovery of a stub binary; missing and
  unversionable binaries report instead of raising; the pinned argv
  and minimal environment; result normalization across ok, error and
  garbage output; a supervised run ends `finished` with the
  `external_agent.settled` verdict recorded and the output spooled; an
  `is_error` document ends `external_agent_error`; garbage output ends
  `external_result_unreadable`; a missing binary fails before launch;
  config validation rejects bad shapes including bad contracts;
  `harness run --fixture claude` runs end to end against the stub with
  a schema-valid response; agent-only flags reject on claude and
  Claude-only flags reject on other fixtures; `doctor` reports the
  adapter with schema-valid output; a workspace-bound stub edit
  verifies, accepts and exports through the shared machinery; and a
  contract on a workspace-less task refuses verification; a supervisor
  killed mid-run reconciles to `interrupted` and a `resume` re-runs the
  task under a fresh attempt to `finished`; a finished run refuses
  resume; a mid-run cancel reports `fixture_termination_confirmed`,
  not an ambiguous verdict; and `record_external_result` rejects both
  foreign and stale owners.

## Honest limits

- Adapter behavior depends on the installed Claude binary and the
  user's own sign-in; discovery reports what is found, not what should
  exist. `compatible` is a major-version check, not a guarantee.
- The pinned permission mode bypasses Claude Code's internal tool
  prompts: the OS sandbox is the containment boundary, not Claude's
  permission system. CAPABILITIES states this explicitly.
- Cancellation is SIGTERM/SIGKILL only — no mid-run pause, no native
  session resume and no transcript import. `--no-session-persistence`
  is pinned so a later run cannot silently continue a prior
  conversation.
- No token or dollar budgets and no network confinement — the agent's
  own API requires network, and cost lands only as evidence in the
  verdict (`cost_usd_millionths`).
- External-agent verification needs a bound workspace — a contract on
  a plain (no `--repository`) claude task can never pass because there
  is no Git tree to capture; `verify` refuses rather than faking it.
- A resumed run may share a bound worktree with an orphaned prior
  child that owner loss could not kill (F1's `not_recoverable`
  contract) — the new attempt's records settle normally while the
  orphan's outcome stays `unknown` forever.
- Resume is task re-execution, not continuation: it cannot roll back
  partial worktree edits the dead attempt left behind.
- Two-platform qualification, the Anthropic Commercial Terms check
  before redistribution and the applicable lifecycle/compatibility
  evidence (AT-01–14/16/19/22) remain open under E1.
