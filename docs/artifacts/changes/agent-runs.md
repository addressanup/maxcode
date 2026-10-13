# Agent runs: sessions driven by owned runs

2026-05, built-in agent A1, work in progress.

`harness run --fixture agent` submits the first run whose execution is a
canonical session, not a child process. The run claims like any other
(claim → started → finish/failed/cancelled/interrupted under the per-run
lock), but the supervisor drives `session_inference.drive` instead of a
fixture broker.

## What is implemented

- `store.agent_config` validates the durable config: pinned `model`
  profile, `cred-…` credential reference, bounded `task` and
  `instructions` (system/developer authority), optional `tools`,
  gate `policy` (`read_root`, `write_root`, `command_root`,
  `allowed_commands`, `command_timeout_seconds`, `network`,
  `requires_approval`, `approval_expiry_seconds`, `budget`), `max_steps`
  and `output_limit`. Agent
  runs spawn no fixture process, so `required_limits` and `--sandbox`
  are refused at submit; a `--repository` workspace request is accepted
  and binds the run to a prepared worktree.
- Workspace binding: `harness run --fixture agent --repository PATH
  [--base-revision REV]` prepares the owned worktree before the session
  starts (same `Workspaces.prepare` path as diagnostic fixtures — locked
  checkout, recorded plan and identity). The session's declared roots
  then resolve inside the checkout: `read_root`/`write_root`/
  `command_root` must be submitted as relative paths (no `..`, no
  absolute — absolute paths can't name the worktree before it exists)
  and undeclared roots default to the checkout root. The pinned policy
  records the resolved absolute paths as evidence. A resumed attempt
  reuses the bound checkout; interrupting during preparation records
  `workspace_failed` honestly rather than replaying. The source
  repository is never touched — edits land in the owned worktree, and
  `harness diff`/`workspace inspect` report them the same way as for
  diagnostic runs. The sensitive-file rule exempts
  `<state>/workspaces/` for exactly this reason: it protects state
  records, not the declared work area.
- `submit` leaves `session_id` NULL for agent tasks: the column
  references the sessions table, so the row binds only after the owning
  supervisor creates the session. `bind_agent_session` records it under
  owner fencing; the session ID derives from the run ID
  (`session-<run-uuid>`) so a retried create binds the same session.
- Task-control events still carry `payload.session` once bound, but
  `_event` never writes schema-v2 diagnostic checkpoints into an agent
  session — those are schema-v1 documents owned by `session_inference`
  commits. `session_projection` refuses agent tasks with a clear
  `Conflict` (uncorrupted) and the legacy `bind_session` refuses them.
- `agent_run.run_agent` is the supervisor-side driver: create session
  (idempotent on the run ID) → `inference_started` (starting→running, no
  PID) → loop `drive` → mirror assistant text into bounded run output →
  `finish_inference` maps the verdict to a terminal state.
- Outcomes: `completed` → finished `inference_completed`;
  `stopped` → finished `step_limit`; `paused` `usage_limit` → the run
  stays `running`, waits and retries (30 s × 4, both injectable), then
  fails `usage_limit` honestly; `paused` `authentication_required` and
  other failures → failed with the provider/harness reason code.
- `agent_gate.gate_and_dispatch` is the A2 tool gate. `awaiting_dispatch`
  no longer ends the run: every proposed operation crosses the gate, is
  decided, and the loop drives again once results are recorded.
  - `policy` is pinned at session create as an opaque `resource-policy`
    record (`metadata.policy_ref`), like the tool registry.
  - Decisions: undeclared or unexecutable tools, unsafe paths and a
    missing `read_root` fail closed — `record_denial` commits
    `proposed → failed` with a denial observation (`outcome: denied`)
    that returns to the model as a normal tool result.
  - `requires_approval` parks the op at `awaiting_approval` with an
    approval record; the run stays `running` and polls recorded
    `approval.decision` events for up to `approval_wait` seconds
    (900 s default, injectable), then ends `awaiting_approval` — the
    parked proposal survives for a future resume path.
  - `harness approve|deny|revoke TASK [--approval ID] [--reason …]`
    records the decision as a durable `approval.decision` task event —
    the session stays single-writer. Each decision binds the deciding
    OS user (`decided_by`), the approved arguments' canonical digest
    (`arguments_sha256`) and the pinned `policy_ref` the decision was
    taken under, so a changed proposal is visibly not the approved
    action. Granted proposals authorize and
    dispatch; denied and revoked ones fail as recorded denials
    (`approval denied|revoked[: reason]`) the model observes. A revoke
    is legal only on a granted, unconsumed approval — the gate re-reads
    decisions immediately before authorizing so a revocation that lands
    first wins; a consumed grant conflicts and cannot undo its effect.
    Each approval's decision chain is otherwise single-shot.
    `approval_expiry_seconds` bounds grant freshness: a grant older
    than the bound at the authorization re-read — or one whose
    `decided_at` timestamp cannot be verified — fails closed as an
    "approval expired" denial the model observes.
  - `harness resume TASK --idempotency-key …` requeues a settled agent
    run whose reason is resumable (`awaiting_approval`, `usage_limit`,
    `authentication_required`) — and an `interrupted` run whose
    operations all sit at safe boundaries; a mid-chain operation
    (authorized, dispatched or running) is an uncertain effect and
    refuses the resume honestly. A new run attempt claims the task and
    reloads the session bound by the first attempt — parked proposals
    are gated first (awaiting operations owe the model a result, so
    `drive` never steps past them into a billed call), recorded
    decisions are consumed, and otherwise the wait restarts with a fresh
    bound. The session's `run_id` keeps the creating attempt (immutable
    there); the `run.resume` event maps from→to run ids and dispatch
    evidence carries the driving attempt's id.
  - `harness pause TASK --idempotency-key …` records a durable
    `pause.requested` event for a queued or live agent run; the owning
    loop consumes it at a turn boundary and settles
    `finished`/`paused` — a resumable reason, so `resume` requeues the
    same session. A request binds the run_id it was recorded against:
    the resumed attempt starts unpaused. The pause precedes the next
    billed call but never interrupts an in-flight turn, and a queued
    run parks before its first billed call. Counter, terminal and
    external-agent fixtures have no internal safe boundary and refuse
    the request. A waited `attach` on the settled run exits 6.
    `paused` joins the resumable reasons alongside
    `awaiting_approval`, `usage_limit` and `authentication_required`.
  - `policy.budget` pins a `resource-budget` record on the session
    (`budget_ref` now points at it): `max_operations` caps dispatched
    tool executions, `max_read_bytes`/`max_write_bytes` cap cumulative
    tool bytes, `max_tokens` caps billed model tokens,
    `max_disk_bytes` bounds measured usage of the declared write_root
    (allocation blocks, du-style — a breach settles the run
    `disk_limit_exceeded`, checked before each dispatch and at each
    turn boundary, so it covers subprocess writes the byte counters
    cannot see), and `max_seconds` bounds the attempt's wall clock —
    checked between turns and inside approval waits, ending the run
    `time_limit`. A disk bound with no writable root (no `write_root`
    and no bound workspace) is refused at submission.
    Consumption is derived only from committed records — operation
    dispatch refs and result `bytes` for tools, and each committed
    turn's `counted_input_tokens` + reported `usage.output_tokens` for
    tokens — so it survives resume; a denied proposal never consumes.
    The time bound alone is per attempt: a resume or a relaunched
    interruption starts a fresh bound, and the record shows each
    attempt. Every refusal — undeclared, unexecutable, over budget —
    resolves before any authorization commit, so a denied operation is
    never left authorized. A spent token budget stops the drive loop
    before the next billed call as `finished` `token_limit`.
  - Five file tools and four process tools exist. `start_process`
    spawns a sandboxed child under the same `allowed_commands`/
    `command_root` rules as `run_command` and returns a `proc-…`
    handle — with `"pty": true` the child runs on a raw-mode
    pseudo-terminal (the diagnostic terminal's termios profile: ISIG
    with VINTR=^C, VQUIT/VSUSP disabled, 24x80, no controlling tty) and
    its master output drains into the same offset-tracked log on every
    interaction; `write_process` feeds bounded input (4 KiB per call,
    nonblocking — a full buffer is a recorded error, never a hung gate)
    and `eof` closes a pipe child's stdin (denied on pty children,
    which have no half-close); `poll_process` reports running/exit plus
    new output (64 KiB-capped, offset-tracked); `stop_process` sends
    SIGTERM then SIGKILL. The registry is attempt-owned: the driver
    kills every live child on any exit path, `command_timeout_seconds`
    caps each child's lifetime, and a poll, write or stop on a dead
    handle is a recorded error — children never outlive their attempt,
    and an interrupted attempt's children die with it (a resumed run
    must restart its processes; the record says so). `handle` is
    optional when exactly one process is live. `read_file` reads UTF-8 inside the declared
    `read_root` (≤ 64 KiB); `list_files` returns a sorted recursive
    listing inside the same root (directories marked with a trailing
    slash, capped at 1024 entries, sensitive entries filtered out
    rather than named); `write_file` lands UTF-8 text inside
    `write_root` atomically (same-directory temporary + rename,
    ≤ 64 KiB, parent must exist) and reports `wrote`/`overwrote` with
    the byte count. `edit_file` replaces one unique `old` text span
    with `new` under the same write_root rules — a missing or repeated
    match is a recorded error, and the write-byte budget counts the
    full resulting file since the atomic rewrite writes all of it.
    Escapes, missing parents and oversized content are
    recorded outcomes. All four file tools deny a fixed sensitive-file
    set wherever a root points — `.env*` env files, private-key names
    (`id_rsa`, `id_dsa`, `id_ecdsa`, `id_ed25519`) and suffixes
    (`.pem`, `.key`, `.p12`, `.pfx`), common credential files
    (`.netrc`, `.pgpass`, `.git-credentials`, `.npmrc`, `.pypirc`) and
    anything under the runtime state or config directories.
    `run_command` executes a declared
    `allowed_commands` argv prefix **only inside the OS sandbox**
    (`sandbox.policy_for` + `wrap` — never unsandboxed): argv is
    exec'd without a shell under a minimal environment (no inherited
    credentials or `PYTHONPATH`), writes are limited to `write_root`
    and a per-invocation `run_tmp`, state/credential/secret paths are
    hidden, network is denied unless `policy.network` allows it, and
    output is merged-captured and truncated at 64 KiB. Timeouts
    (default 30 s, capped 300) kill the wrapped session; a missing
    allowlist, `command_root` or sandbox backend denies before any
    exec. The op walks the full legal chain (authorized → dispatched →
    running → terminal) with a `dispatch-<run>` record ref, one commit
    per state.
  - Repetition control replays recorded proposal history
    (`harness_agent.repetition`) after each resolved outcome: a notice
    rides inside the fifth identical proposal's result, and eight
    consecutive identical failures stop the run —
    `failed` `repeated_failing_proposal` — before the step limit.
    Denials count as `denied`, never as failures.
- Cancellation is the durable store decision polled before every billed
  call, during pause sleeps, during approval waits and between gate
  queue commits — a `stopping` run settles `cancelled` even mid-batch,
  leaving untouched proposals `proposed` rather than consuming them.
- Model switching: `harness swap-model TASK_ID --to MODEL_PROFILE
  [--credential …] [--expect-epoch N] [--wait-seconds N]` records a
  durable `model.swap` task event bound to the bound session's epoch;
  the owning run consumes the newest unconsumed request at the top of
  each turn boundary and runs the session swap coordinator
  (`session-inference.md`), then records the terminal outcome as a
  `model.swap.settled` event. When the session record still holds a
  non-completed swap after that — a refused terminal outcome or a
  coordinator that died mid-phase — the same boundary calls
  `session_inference.swap_resolve`, which settles the record without
  rolling back a committed rebind (`committed`/`failed_after_commit`
  complete, `preparing` aborts `coordinator_lost`, `blocked`/`aborted`
  release), and the task records it as `model.swap.resolved`. A
  resolved rebound adopts the target credential from the original
  `model.swap` request for later turns (the run's own
  `config.credential` otherwise). A stale `--expect-epoch`, the
  already-bound profile, an unbound task or a second pending request
  all conflict before anything is recorded; identical replays return
  the original receipt.
- CLI: `harness run --fixture agent --model … --credential … --task …`
  with `--task-file`, `--instructions`, `--tools`, `--policy` (files or
  `-` for stdin) and `--max-steps`; `harness approve|deny` decides
  parked approvals. `doctor` reports `model_calls` and `agent_runs`.
- Schema: `execution_profile` gains `session_inference`, `config` gains
  the agent shape; responses stay `kind: diagnostic`.

## Verified

- 55 tests (`tests/test_agent_run.py`): config validation; submit binds
  `session_inference` with no session row; a text turn ends
  `inference_completed` with the committed message, invocation ref and
  mirrored output and **no** diagnostic checkpoint rows; `read_file`
  dispatches end to end (succeeded op, dispatch ref, content result the
  model receives as `function_call_output`); paths outside the root,
  undeclared/unexecutable tools and a missing `read_root` deny;
  `.env`, `id_rsa` and `*.pem` deny under a broad read root and a
  sensitive write target denies without touching the filesystem; an
  approval policy parks `awaiting_approval` with its approval record;
  a granted approval authorizes, dispatches and completes; a denied
  approval returns as an observation; the wait times out honestly at
  `awaiting_approval`; decisions are validated, idempotent and
  single-shot and bind `decided_by` plus the approved arguments'
  digest; an unconsumed grant revokes into a recorded denial while
  a consumed one conflicts; a grant older than `approval_expiry_seconds`
  at the authorization re-read denies as "approval expired"; a parked
  run resumes against its committed
  session — a late grant dispatches under the new attempt, a missing
  decision re-parks with a fresh wait, and non-resumable settlements
  conflict; an interrupted run with clean operations resumes while one
  with a mid-chain operation refuses to replay it; durable budgets
  deny over-limit proposals — an operation cap
  and a byte cap count committed dispatches and recorded result bytes,
  a granted approval still faces the budget before authorizing, and a
  token cap stops the drive loop before the next billed call;
  `run_command` executes allowed argv inside the sandbox (writes land
  in `write_root`, an escape attempt fails without reaching the host
  filesystem), denials fire without a sandbox (outside the allowlist,
  no allowlist, no `command_root`), the child environment carries no
  inherited `OPENAI_API_KEY`/`PYTHONPATH`, and a timeout records an
  honest error; eight identical read failures stop
  `repeated_failing_proposal` before the step limit with the notice
  riding the fifth result; `usage_limit` pauses then fails with
  state_version untouched; durable cancel during a 30 s pause settles
  `cancelled`, and a cancel inside a proposal batch leaves the
  undispatched operations `proposed`; a swap request recorded on a
  parked run is consumed by the resumed attempt at its first turn
  boundary — the coordinator completes the epoch rebind and the
  settled event closes the request — while the CLI records requests
  under an `--expect-epoch` guard, conflicts a second pending request
  and replays identical keys; `session_projection` refuses; CLI
  approve/deny record schema-valid decisions; CLI submit +
  schema-valid response + supervised completion; CLI rejection of
  missing fields. Pause: a request on a queued run parks it before
  the first billed call (`finished`/`paused`, zero provider calls)
  and `resume` then completes it; a request landing inside turn 2's
  billed call is consumed at the next boundary — the in-flight turn
  commits first — and never carries to the resumed attempt; replaying
  the key returns the stored receipt, while counter fixtures, settled
  and purged tasks each refuse; a CLI `pause` returns a schema-valid
  receipt and the waited `attach` exits 6.

## Honest limits

- A swap request is consumed only at a turn boundary of a live run —
  on a settled task it waits for a resume. The swap's credential
  choice lives in the attempt's memory: a later resume falls back to
  the run's configured credential and fails admission honestly if it
  cannot serve the rebound profile. A coordinator interrupted inside
  a holding phase leaves the session fenced (`session-inference.md`)
  until the next boundary's `swap_resolve` settles it — recorded as
  `model.swap.resolved`, never replayed blindly.
- `interrupted` runs resume only when every operation sits at a safe
  boundary (proposed, awaiting_approval or terminal). A run that died
  mid-gate leaves an operation stuck between authorized and terminal;
  resume refuses it honestly rather than replay an uncertain effect —
  such an op stays mid-chain, documented not recovered.
- Revocation serializes event-vs-authorize honestly but a revoke that
  lands inside the narrow read→commit window can still lose — contract
  S3 allows this (post-dispatch revocation cannot promise reversal).
  Approval expiry bounds grant freshness; scope and identity binding
  are still ahead (A2).
- Budgets cover dispatched operations, read/write bytes and billed
  tokens (counted input + reported output); the token check runs
  between turns, so a single turn can overshoot the cap before the
  next admission refuses. A granted approval's effect is decided
  before its authorize commit — a revoke that lands inside the
  read→commit window still cannot undo the read.
- `run_command` exists but is argv-allowlist only; process tools are
  attempt-owned (no cross-attempt persistence or attach), pty children
  get no controlling terminal (so ^C bytes are input, not guaranteed
  signals) and pty output drains only on poll/write/stop — a child
  that floods its pty between polls stalls on a full kernel buffer.
  Killing a timed-out wrapper is best-effort against grandchildren,
  and `write_root` is a declared path, not yet bound to a runtime
  workspace resource.
- Cancellation is checked between billed calls and between gate queue
  commits, but not inside a single operation's commit chain — an
  in-flight executor (a running command) finishes before the stop
  lands. `harness pause` shares that granularity: it is consumed at
  the same turn boundary, so a running tool or a long billed call
  completes first, and a run parked on `awaiting_approval` settles
  that way — the request is not separately consumed there.
- Pause tuning (30 s × 4) is a placeholder policy, not a studied one.
- Assistant text mirrors into output only at committed-turn boundaries;
  no streaming deltas.
- The spawned supervisor resolves credentials through the normal user
  config; only in-process tests can redirect `base_url`/credential root.
  There is no durable endpoint override by design — a stored URL would
  receive bearer tokens.
- The model cannot see the workspace; there is no filesystem for it yet
  (`read_root` is declared per run, not a bound workspace resource).
