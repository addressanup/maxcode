# Maxcode

Maxcode is a local-first CLI coding harness written in Python with SQLite.
The runtime owns tasks and execution state; models provide inference through
explicit adapters. The implementation includes persistent sessions,
supervised built-in and external agents, Git workspaces, policy-controlled
tools, model switching, context management, and candidate verification,
acceptance and export. This is a development prototype: platform qualification
and release acceptance remain incomplete. The
[current backlog](docs/foundation/feature-backlog.md) distinguishes implemented
capabilities from release evidence.

The [CLI specification](docs/cli-coding-harness.md) defines the product. The [session architecture](docs/model-independent-session-architecture.md) defines model-independent state, resource ownership, context distillation, and model switching.

Linux and macOS are both first-release runtime targets. macOS must support native
tools, including Xcode, without requiring Docker or a Linux VM. Current diagnostic
tests are partial implementation evidence. The
[platform decision](docs/artifacts/changes/release-platform-decision.md) selects
macOS 26 and 27 on Apple silicon and Ubuntu 24.04 and 26.04 LTS on x86_64 and
arm64, plus the sandbox and limit mechanisms; all still need qualification. In
particular, macOS has no implemented whole-scope descendant-cleanup proof.

## Development loop

Start with the [six-step foundation status](docs/foundation/README.md) and
[prioritized backlog](docs/foundation/feature-backlog.md).
Keep product framing, acceptance criteria, architecture decisions, risks, the
verification harness, and the next build's scope current. Resolve decisions that
affect the next build before implementing it. Greenfield planning and the
implementation milestone named Foundation have separate completion conditions;
the Foundation gate still precedes built-in agent work.

Use Level 7's solo loop for one bounded intent at a time:
inspect → classify risk → implement → test → repair → self-review → local handoff.
Tier 1 changes need a concise task; Tier 2/3 changes need one brief with scope,
acceptance criteria, risks, and rollback. Keep commits small, run focused checks
before the full suite, and label self-review accurately. Publication, deployment,
and protected-branch integration are separate authorized boundaries.

The project now has a local Git baseline. Work on a change branch and review the
diff against its starting commit. Earlier implementation handoffs describe the
pre-Git workspace and retain their historical evidence. The
[Foundation tests workflow](.github/workflows/tests.yml) installs the package,
runs the full suite, and runs the persistence demo on Linux and macOS with Python
3.11. [Hosted results](https://github.com/addressanup/maxcode/actions) and local
verification are separate evidence; a configured workflow does not establish
a passing result.

## Run the foundation

The foundation retains Python 3.9+ compatibility, including this Mac's default interpreter. Use a maintained Python 3.11+ interpreter for new environments; Python 3.9 is end-of-life upstream. [Python version status](https://devguide.python.org/versions/).

From this checkout, upgrade the virtual environment's pip before the editable install. Older bundled pip versions cannot install this pyproject-only project in editable mode.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -c constraints.txt -e '.[dev]'
.venv/bin/python -m pip check
.venv/bin/python -m ruff check src tests examples
.venv/bin/python -m mypy
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python examples/session_store_demo.py
```

The [development harness](docs/foundation/harness.md) records check scope,
environment configuration, logging, and current verification limits. The
[native Mac evaluation tasks](evals/macos-native/README.md) hold 20 graded Swift
and Xcode tasks for the planned agent evaluation.

The demo uses synthetic fixture data in a temporary database. It imports a checkpoint, saves a tool result, reopens the database, and verifies the saved bytes. No model calls, project edits, network requests, or live resource recovery occur.

To keep the demo database, use `--database /absolute/path/demo.sqlite3`. The parent directory must exist. Repeating the demo uses the recorded mutation receipts.

## Quick start (`maxcode`)

Install Maxcode on macOS or Linux with one command:

```sh
curl -fsSL https://raw.githubusercontent.com/addressanup/maxcode/main/install.sh | sh
```

Then use `maxcode` inside any Git repository just like `claude` or `codex`. It
auto-detects the repo, picks an available engine (`codex`, `claude`, or saved
API-key `agent`), auto-detects local tests, streams readable output, verifies
changes, and asks before applying them to your working tree:

```sh
cd /path/to/your-repo
maxcode                         # interactive prompt
maxcode "fix the login bug"     # one-shot task
maxcode --until-pass "fix bug"  # auto-retry with test failures until green
maxcode parallel "a" "b" "c"    # run multiple tasks in parallel worktrees
maxcode ui                      # open the live Terminal UI (tasks, diffs, approvals, cost)
maxcode --model ollama/qwen2.5-coder:14b --fallback-model gemini-2.5-pro --until-pass "fix bug"
maxcode models                  # list ready cloud and local Ollama/MLX models
maxcode mcp                     # inspect configured MCP servers and tools
maxcode diff                    # inspect latest diff
maxcode apply                   # verify and apply latest task
maxcode pr                      # open a GitHub PR with verified test proof
maxcode update                  # update Maxcode to the latest release
maxcode doctor                  # human-readable system check
```

To uninstall the app without touching your repos or saved state:

```sh
curl -fsSL https://raw.githubusercontent.com/addressanup/maxcode/main/install.sh | sh -s -- --uninstall
```

The low-level JSON automation interface remains available via `harness`.

## Run a Codex coding task

The opt-in [Codex CLI adapter](docs/artifacts/changes/codex-cli-adapter.md)
uses the installed `codex-cli 0.174.0` and its existing sign-in. Other versions
refuse execution pending compatibility evidence. A prepared Git workspace is
required. Codex runs with its native `workspace-write` sandbox, no approval
prompts, an ephemeral session, and `gpt-6.1-sol` by default. `maxcode --model codex:MODEL`
can select a different model. Maxcode supervises
the process and owns the completion checks; Codex controls its internal tools.

```sh
codex login status
.venv/bin/harness run --fixture codex --repository /absolute/path/to/repo \
  --task 'Fix the reported bug and run the project checks.' \
  --contract /absolute/path/to/contract.json --idempotency-key codex-task-1
```

A completion contract declares nonempty checks, for example
`{"checks":[{"id":"tests","argv":["python3","-m","unittest","discover"]}]}`.
After execution settles, use `harness diff TASK_ID` and
`harness verify TASK_ID` to review and check the candidate, then explicitly
accept that candidate with `harness accept TASK_ID --candidate CANDIDATE_ID`
and export it with `harness export TASK_ID --to /new/output/directory`.
Execution alone never accepts the task. See the adapter brief for cancellation,
interrupted-run re-execution, output limits and unsupported controls.

## Try the diagnostic runtime

The installed `harness` command runs fixed diagnostic fixtures on Linux or macOS. Its supervisor survives client exit while the host remains operational. The counter writes deterministic output; the opt-in terminal fixture also accepts explicit user bytes. Neither edits a repository, reads project instructions, or inherits provider credentials.

```sh
.venv/bin/harness doctor
.venv/bin/harness run --fixture counter --steps 100 --interval-ms 50 --idempotency-key first-demo
.venv/bin/harness tasks
```

`tasks` returns up to 100 tasks, newest first. Set `--limit` to 1–1,000 and, while
`result.has_more` is true, pass the returned `result.cursor` as JSON to
`tasks --cursor '…'` to reach older tasks. The `task_list` cursor is separate from
the event/output cursors used by `attach`. Pages show current task state; they are
not a frozen history snapshot. Start again without a cursor to see new submissions.

Copy the returned `task_id` into the commands below. A new task needs a new idempotency key; retrying the same request returns the original submission receipt and current state.

```sh
.venv/bin/harness status TASK_ID
.venv/bin/harness attach TASK_ID --wait-seconds 1
.venv/bin/harness cancel TASK_ID --idempotency-key stop-first-demo --wait-seconds 5
```

Commands return one JSON response. `attach` returns retained events and base64 output after a finite wait; it is not an interactive terminal. Exit 10 means the wait expired without cancellation. A waited cancellation returns 5. A finished fixture returns 3 because verification and acceptance are unavailable; `status` remains a successful query with exit 0. Fixture execution never marks a task completed or accepted.

`run --sandbox` runs the fixture inside the host's OS sandbox — Seatbelt on
macOS, bubblewrap on Linux. The child can write only to its workspace (or a
private run folder) and approved temp areas, cannot use the network and cannot
read maxcode state, configuration or credentials. If no sandbox works here the
submission is refused with exit 8 before any task exists. The request is
stored with the task and joins its idempotency fingerprint. On Linux it
composes with the limits below, inside the same scope.

`run --require-limits '{"memory_bytes":268435456,"processes":8}'` requests
mandatory resource controls. On Linux with a systemd user manager, the counter
fixture runs inside those memory and process limits, checked before it starts;
`cpu_time_ms` adds a watcher that stops it at its CPU-time budget. On Linux
where the sandbox works, `disk_bytes` bounds a workless run's writable
filesystem to a size-capped tmpfs; the request implies `--sandbox` and cannot
carry a workspace. The terminal fixture and macOS still return exit 8 before
creating a task. `doctor` reports each control's status. See the
[resource request contract](docs/diagnostic-runtime.md#mandatory-resource-requests)
for all four keys, validation and retry behavior.

`harness auth add-key --provider openai|anthropic` stores an API key — read
from stdin or an echo-off prompt, never an argument — in the OS credential
store (Keychain on macOS, Secret Service on Linux) or an explicitly chosen
`0600` file. `harness auth status` lists profiles without values and
`harness auth logout` removes one. Profiles live in the per-user config
directory, shared by every state directory, and the command sandbox hides
them. The built-in agent requires a supported token-count endpoint. Direct
ChatGPT plan runs cannot perform that check. Use `maxcode login codex` and
`maxcode --engine codex` for your subscription, or explicitly choose an
OpenAI API model with a metered API key. Native CLI installation does not
confirm sign-in. The optional outer `--sandbox` can block native credential
stores, including macOS Keychain; Maxcode does not weaken the sandbox to
make sign-in work. See the [credential store note](docs/artifacts/changes/credential-stores.md).

State defaults to `$XDG_STATE_HOME/maxcode`, or `~/.local/state/maxcode`. The global `--state-dir PATH` option selects a private directory before the subcommand. Pending starts persist. Dispatch comes from `run`, `attach`, or the optional queue service below. Supervisor loss produces an interrupted run and never an automatic relaunch. See the [runtime boundary](docs/diagnostic-runtime.md) and [owned process handoff](docs/owned-processes.md) for ownership, cancellation, recovery limits, and verification evidence.

To try a supervisor-owned PTY, submit the finite terminal fixture:

```sh
.venv/bin/harness run --fixture terminal --lifetime-seconds 30 --idempotency-key terminal-demo
.venv/bin/harness status TASK_ID
```

Once `result.snapshot.run_state` is `running`, copy its `run_id`,
`terminal.terminal_id` and `owner_generation` into this input request:

```sh
.venv/bin/harness input TASK_ID --run-id RUN_ID --terminal-id TERMINAL_ID --owner-generation GENERATION --data-base64 aGVsbG8K --idempotency-key terminal-hello
.venv/bin/harness attach TASK_ID --wait-seconds 1
```

That sends `hello\n`; the fixed helper reports the line as hex. Send `cXVpdAo=`
with a new key to send `quit\n`, or `Aw==` for an execution interrupt. Input
acknowledgment means queued: inspect `terminal.inputs` for the write outcome.
An identical retry returns the original receipt and never resends bytes.
Client Ctrl-C only ends its wait. No command reads or forwards client stdin.
Terminal output cursors include the terminal ID and explicit discarded ranges.
See the [input limits and recovery contract](docs/diagnostic-runtime.md#diagnostic-terminal-input)
before interpreting a partial or unknown write.

Run a queue service in one terminal:

```sh
.venv/bin/harness service run --max-active 2
```

In another terminal, submit pending work and inspect capacity:

```sh
.venv/bin/harness run --fixture counter --enqueue --idempotency-key queued-demo
.venv/bin/harness service status
```

The service dispatches queued diagnostic tasks automatically. Its limit of 1–32
runs persists in that state directory and also applies to direct `run` and
`attach` dispatch. Ctrl-C stops the service while active supervisors continue;
restart the same command to resume queue dispatch. Interrupted runs retain their
capacity reservations because their execution may be uncertain. Before a limit
is configured, direct dispatch retains its original unlimited behavior. See the
[queue service](docs/queue-service.md) for lifecycle and recovery limits. On
Linux, `--supervisor-units systemd` starts each supervisor as its own systemd
user unit, so stopping the service leaves runs alive; see
[Linux supervisor units](docs/queue-service.md#linux-supervisor-units). On
macOS, `--supervisor-units launchd` does the same with launchd jobs, for an
installation outside the folders macOS protects; see
[macOS supervisor jobs](docs/queue-service.md#macos-supervisor-jobs).

Inspect native service prerequisites without creating or opening runtime state:

```sh
.venv/bin/harness service preflight
```

The report observes the current user's launchd GUI domain or Linux systemd user
manager. Exit 0 means the report was produced, including unavailable results.
`installation_supported` says whether `harness service install --max-active 2`
can register the queue service to start now and at each login;
`harness service uninstall` removes it. `doctor` includes the same report.

Check that this Mac or Linux host can fence in a command:

```sh
.venv/bin/harness sandbox check
```

It runs fixed probes inside the OS sandbox (Seatbelt on macOS, bubblewrap on
Linux): workspace and private-temp writes work; writes elsewhere, reads of
secrets and maxcode state, network connections and child-process escapes fail.
Exit 0 means every boundary held; 8 means no sandbox works here. The same
sandbox optionally fences fixture runs (`run --sandbox`); agent commands still
arrive with model-directed execution. See
the [sandbox brief](docs/artifacts/changes/sandbox-backends.md).
The selected [first-service scope](docs/artifacts/changes/native-service-preflight.md)
preserves work across client closure and dispatcher restart while logged in;
full OS logout survival is outside that scope. See the
[installed service](docs/queue-service.md#installed-service).

On a Linux host with the required kernel/Python primitives, opt into descendant cleanup:

```sh
.venv/bin/harness run --fixture counter --process-scope linux-subreaper --idempotency-key linux-demo
```

`doctor` reports availability. Each dedicated supervisor rechecks before execution. This mode drains adopted descendants after every command, including detached sessions and double forks, and records `execution_scope.state=empty` only after kernel confirmation and durable resource exits. The default `direct-child` mode records no whole-scope proof. Missing Linux support produces an explicit error; macOS supports only the default mode. These are process lifetime controls within the trusted diagnostic profile. Filesystem, network, credential, and resource isolation remain unavailable. See the [Linux scope design and review handoff](docs/linux-descendant-scope.md).

## Repository-backed diagnostic tasks

Add `--repository` to create a retained Git worktree and task-specific branch before the counter runs. The source checkout's staged, unstaged, and untracked changes stay in that checkout. The new worktree starts from the observed `HEAD`, or the full commit ID supplied with `--base-revision`.

```sh
.venv/bin/harness run --fixture counter --repository /absolute/path/to/repository --idempotency-key repo-demo
.venv/bin/harness workspace inspect TASK_ID
.venv/bin/harness diff TASK_ID
.venv/bin/harness workspace cleanup TASK_ID
```

Wait until `status` reports `workspace.state=ready` before inspecting the workspace or its diff. `status` includes the workspace request, resolved base commit, source dirty-state metadata, branch, path, and preparation outcome. `diff` returns a base64 Git patch for tracked changes against the starting commit, plus untracked path metadata. Untracked file contents are excluded, and the diff is not an immutable verification candidate.

Workspaces and branches are retained and Git-locked against ordinary pruning/removal. `workspace cleanup` provides a [read-only preview](docs/git-workspaces.md#read-only-cleanup-preview) of the recorded removal scope and blockers; it preserves all data. Explicit `workspace cleanup TASK_ID --apply PLAN_ID` applies a matching clean version 2 plan under the [guarded effect protocol](docs/git-workspaces.md#guarded-cleanup-apply); unknown attempts never repeat deletion. System Git 2.31+ is required; `doctor` reports availability and version. Git hooks and optional helpers are disabled, and external filters, conditional includes, sparse checkouts, partial clones, and submodules are outside this slice's supported boundary. Worktrees provide edit separation, not security isolation. See the [workspace design and review handoff](docs/git-workspaces.md).

`status` also includes `process_resources`: durable launch, PID, owner-generation, stop, and observed exit records. In Linux subreaper mode these include adopted descendants linked to their originating root command. Cancellation stops an active Git preparation command and prevents later fixture launch. If creation had begun, the run can be `cancelled` while its retained workspace remains `interrupted` for inspection. Stored PIDs never authorize a kill or restart, and direct-child exit does not prove arbitrary descendants stopped. See the [process ownership and cancellation handoff](docs/owned-processes.md) and its [Linux extension](docs/linux-descendant-scope.md).

Each supervisor-owned Git command now has a [live-lease broker](docs/artifacts/changes/workspace-git-broker.md).
Preparation and counter execution retain the generation returned by the original
run claim. A stale owner cannot admit a later command or commit workspace
readiness, failure or cancellation. Owner loss retains uncertain resources and
capacity; no saved PID recreates control. Client inspection and diff remain
bounded observational operations.

In opt-in Linux subreaper mode, [descendant handles now share the live-lease
ownership contract](docs/artifacts/changes/descendant-lease-fencing.md).
Each command's adopted children remain bound to its root resource and original
owner generation. Stale owners cannot signal normally, publish exits, or confirm
an empty scope. Emergency teardown requires the original live lease and never
converts uncertain records into confirmed completion.

Run and queue-service locks now preserve the original owner's authority when a
forked copy exits its inherited lock context. Only the acquiring process
explicitly unlocks it; forked copies close their own descriptors. The
[fork ownership repair](docs/artifacts/changes/fork-lock-ownership.md) covers
false owner-loss reconciliation and preserves the existing no-replay behavior
after an actual owner crash.

Supervisor shutdown and failure reporting now check the original owner token
and generation in the same transaction as the interruption records. A stale
supervisor cannot interrupt a changed claim; after it releases the run lock,
normal reconciliation records any owner loss and retains uncertain capacity.
See the [supervisor interruption repair](docs/artifacts/changes/supervisor-interruption-fencing.md).

## Implemented boundary

`harness_state.SessionStore` provides a trusted, in-process runtime API:

| Operation | Behavior |
|---|---|
| `create(snapshot, artifacts=..., idempotency_key=...)` | Import a standalone v1 checkpoint and its referenced bytes atomically. This does not start or resume execution. Runtime-owned task/run identities are reserved. |
| `commit(snapshot, expected_version=..., expected_epoch=..., idempotency_key=..., artifacts=...)` | Compare current versions and commit standalone v1 state, new artifacts, event, and mutation receipt in one transaction. Diagnostic sessions can be written only through task control. |
| `get(session_id, version=...)` | Read the current or a historical snapshot, checking shape, record relationships, and referenced bytes. |
| `get_artifact(session_id, reference)` | Return exact bytes after SHA-256, size, identity, and media-type checks. |
| `events_after(session_id, after=..., limit=...)` | Read a bounded page of stable events for reconnection. |

`Artifact` is the v1 API name for an immutable **content blob** and its reference. A task-output artifact under specification O1 is a separate manifest with producer and creation-time metadata; that manifest service is not implemented. The packaged [v1 model schema](src/harness_state/session-state.v1.schema.json) separates instructions, conversation, and application metadata. The separate [v2 diagnostic schema](src/harness_state/session-state.v2.schema.json) retains those sections while recording model absence explicitly. These packaged schemas are the sources used by code and documentation. These are unreleased draft contracts; consumers need the matching package/schema revision.

The [first F2 slice](docs/artifacts/changes/diagnostic-session-checkpoints.md)
gives each new diagnostic submission one canonical session. Status and task
events expose `session={session_id,state_version}`. Each control event commits
its exact canonical checkpoint and diagnostic state blob in the same SQLite
transaction. Read the envelope with `SessionStore.get` and its `runtime_state_ref`
bytes with `get_artifact`. Checkpoints preserve original owner/generation evidence;
they cannot recover handles or admit model/tool execution. Output bytes retain
their independent replay stream, and checkpoint output counts describe the
control-event instant. Existing runs stay explicitly unbound (`session=null`)
until the trusted runtime explicitly calls
`TaskStore.bind_session(task_id, expected_version=..., idempotency_key=...)`.
This [legacy binding](docs/artifacts/changes/legacy-session-binding.md) appends
`task.session_bound` and starts canonical history at the next task version in
one transaction. Earlier checkpoint versions remain absent; historical receipts
and events retain their original bytes. An identical retry returns the original
binding receipt. Binding preserves execution ownership, uncertainty and capacity.
There is no automatic binding or CLI binding command.

`TaskStore.session_projection(task_id, version=...)` now provides a read-only
[operation/resource view](docs/diagnostic-runtime.md#persistence-and-replay) of that
exact checkpoint; omit `version` for the latest control event. It preserves
stable root-operation and resource identity, descendant membership, original
ownership and source-blob pointers. Its `process_tracking` field distinguishes
older `legacy_untracked` records: an empty inventory there supplies no process
termination evidence. Command arguments remain explicitly
`digest_only`. Root outcomes and historical resource observations do not establish
current ownership or whole-scope termination. This
[F2 projection slice](docs/artifacts/changes/diagnostic-resource-projection.md)
changes no database format and cannot dispatch, recover or signal a process.

The store rejects unknown fields and versions, invalid calendar timestamps, duplicate record identifiers, invalid conversation ordering, missing blob or resource references, mismatched worker generations, and inconsistent recorded switch state. UTC timestamps accept no fraction or 1–9 fractional digits consistently across supported Python versions and preserve their exact text. Summary checks cover retained message references and shape. A summary's fact references and validation reference describe its creation, so later policy or approval changes do not rewrite it. The future projector is responsible for current authoritative facts, freshness, and the missing task-event delta; the store does not assess prose fidelity or resolve external records.

Ordinary commits preserve task/run identity, the complete protected instruction list, conversation history, operation identity, and resource ownership. They reject replay transitions for operations with unknown outcomes and changes to completed operations. A tool result can originate from an earlier model epoch if its recorded operation and owner are preserved. `expected_epoch` prevents stale runtime writes within this run session; invocation authentication and response admission belong to the future inbound adapter.

Model-profile, model-epoch, swap-state, resource-owner, and protected instruction changes are rejected by ordinary commits. Those transitions need dedicated configuration or execution coordinators. New user instructions are append-only conversation records. Importing a fixture that describes an earlier switch, including `failed_after_commit`, does not demonstrate a working switch coordinator or resource recovery.

`harness_agent` provides pure functions for the future built-in agent. `reduce_context` selects [staged context management](docs/model-independent-session-architecture.md#staged-context-management) for one projection from caller-supplied token counts. `validate_plan` checks a complete [working plan](docs/model-independent-session-architecture.md#working-plan). `repetition_decision` returns `continue`, `notice` or `stop` for the latest recorded proposal. They keep no state, call no model and are not called by the runtime. See the [policy primitives brief](docs/artifacts/changes/agent-policy-primitives.md).

## Storage and recovery limits

- One logical SQLite database contains snapshots, blob bytes, store events, and idempotency receipts. WAL mode also uses `-wal` and `-shm` sidecar files. A live backup cannot copy only the main file or copy the three files independently; use SQLite's online backup mechanism or a correctly quiesced/checkpointed copy. Backup/restore tooling is not implemented. Writes use `BEGIN IMMEDIATE` and `synchronous=FULL`; mutation results return after commit. [SQLite WAL file lifecycle](https://sqlite.org/wal.html#the_wal_file).
- Request keys are scoped to a session. Identical retries return the original snapshot and event, even after later updates. A changed request with the same key fails. This deduplicates store mutations; it does not make arbitrary external actions exactly-once.
- Store-event cursors are **per run session** and start at 1. Events identify `stream=session_store`; they are mutation receipts, separate from the task-control sequence referenced by conversation messages. New diagnostic sessions have atomic task-event/version correspondence. Actual model conversation linkage, aggregation, and retention remain future work; the session-store API itself does not implement R1.
- Standalone stored runs can reference one task. A run and a run session are one-to-one; `session_id` and `run_id` are immutable. Each new diagnostic task reserves one session, writable only through task control and its existing owner/generation fences. Explicit legacy binding starts the same contract at its binding event; it cannot take over a standalone session or invent earlier checkpoints. Sequential diagnostic runs and built-in agent scheduling remain future work. A model epoch is scoped to the run/session pair. PTY sessions, API sessions, and external agents' native sessions have separate resource identities. Blob identifiers are scoped to a run session.
- All revisions and blobs are retained. Replay validates each referenced snapshot and hashes each distinct blob reference once per page/read transaction, with no cache across reads. Full snapshot validation still has a history-size cost. Compaction, task-artifact retention, reference-aware deletion, capacity limits, and performance targets remain open.
- Canonical database format 2 adds session writer ownership; diagnostic runtime format 6 adds session/event binding and format 7 adds optional terminal/input state; runtime format 8 fences durable cleanup intent/outcomes. Each format upgrades in its own transaction from canonical format 1/runtime formats 1–7; original snapshots, blobs, task receipts and events remain intact. A failed runtime upgrade may leave the completed canonical upgrade in place. Legacy process/scope uncertainty remains unchanged. Unknown formats are rejected, and older binaries reject the new formats. Stop runtime processes before changing installed code. Code rollback requires restoring a consistent pre-upgrade backup with the matching older code; reverting code alone is insufficient. Process-exit tests cover macOS and a Linux container using container-local storage. Host power loss, disk exhaustion, network filesystems and release profiles remain unqualified.
- New database files use mode `0600`. Data is not encrypted or filtered for secrets. Use a private local directory and pass only data authorized for task storage. Credential storage and output redaction are separate future services.

This API accepts **trusted runtime snapshots**, never raw model responses or arbitrary remote-client mutations. It does not implement authentication, approval enforcement, invocation provenance, external record resolution, a live resource broker, provider adapters, prompt counting, or context distillation. It does not recreate file handles, sockets, processes, or API sessions from JSON.

## Verification and next boundary

Tests exercise real temporary databases and separate processes: round trips, integrity failures, stale and concurrent writes, duplicate mutation requests, transactional fault injection, process exit before/after commit, historical reads, event replay, and durable operation-state constraints. These are foundation tests, not passing results for the complete product's release tests.

The Foundation stage is incomplete. Implemented slices supply durable submissions, a CLI/control boundary, detached fixture ownership, conservative launch reconciliation, typed task-control/output replay, cancellation, retained Git worktrees, observational diffs, process records, preparation cancellation, opt-in Linux descendant draining, a foreground queue service with transactional run-capacity admission, a [fixed-counter broker bound to the live supervisor lease](docs/artifacts/changes/fixed-counter-broker.md), [Git preparation broker ownership](docs/artifacts/changes/workspace-git-broker.md), [Linux descendant lease fencing](docs/artifacts/changes/descendant-lease-fencing.md), and [same-user command sandboxes](docs/artifacts/changes/sandbox-backends.md) (Seatbelt and bubblewrap). Their [owner-loss qualification](docs/artifacts/changes/owner-loss-qualification.md) completes F1 for the declared diagnostic resources. F2 now binds new diagnostic sessions and checkpoints, provides read-only operation/resource projections, and explicitly binds legacy runs from a new event onward. Its [integration qualification](docs/artifacts/changes/session-integration-qualification.md) completes F2 for the declared single-run diagnostic scope. F3's [platform contract](docs/artifacts/changes/pty-platform-contract.md) and [durable diagnostic PTY slice](docs/artifacts/changes/durable-pty.md) now supply supervisor-owned terminals, bounded user input and output replay. Their [integration qualification](docs/artifacts/changes/pty-integration-qualification.md) completes F3 for the fixed diagnostic fixture. F4's [read-only cleanup preview and guarded apply](docs/git-workspaces.md#guarded-cleanup-apply) are [integration-qualified for diagnostic workspaces](docs/artifacts/changes/cleanup-integration-qualification.md). F5 now has a [mandatory resource-admission contract](docs/artifacts/changes/resource-admission-contract.md): unsupported requested controls reject submission before effects. Its [native limit probes](docs/artifacts/changes/native-resource-probes.md) now demonstrate why inherited POSIX limits do not implement those whole-run requests. The [per-user service contract and preflight](docs/artifacts/changes/native-service-preflight.md) now record the selected logged-in scope and observe manager prerequisites. Native enforcement, release platform choices and installed-service integration/qualification remain next. Future broker resource classes and recovery mechanisms, OS service installation, broader resource limits, and general candidate/export retention remain outstanding. Arbitrary agent execution still needs its own execution boundary and evidence on both Linux and macOS.

Inference admission, provider projection, and the switch coordinator follow that gate. Switching depends on confirmed draining and cancellation order, an active run/session binding, and broker-held resources; storing a switch-shaped snapshot does not satisfy those dependencies. The [review response](docs/review-followup.md) records the current fixes and remaining evidence boundaries.

To reproduce the Linux suite using Docker, build the pinned test image and run it as its configured non-root user. Tests create databases inside the container, not on a macOS bind mount.

```sh
docker build -f Dockerfile.tests -t maxcode-foundation-tests:local .
docker run --rm --init maxcode-foundation-tests:local
```
