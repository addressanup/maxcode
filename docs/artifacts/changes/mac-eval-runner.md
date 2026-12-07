# Native Mac benchmark runner and nested-worktree sandbox repair

Tier 3, solo assurance, branched from `codex/stabilize-linux-ci` (`12fada6`).

## Decisions confirmed

On 7 December 2026 the user confirmed the next delivery choices for Parts 3–5:

- **Part 3 (AI benchmarks):** Build and verify the benchmark runner first without
  making paid API calls yet.
- **Part 4 (Release & packaging):** Release v1 as an open-source / free local
  tool, distributed via **Homebrew** on macOS and **`.deb` packages** on Ubuntu.
- **Part 5 (User pilot):** Start with **1–2 weeks of solo dogfooding**, then
  expand to **5–10 developers**.

## Scope and changes

1. **Scoped evaluation profile overrides (`src/harness_runtime/providers.py`):**
   Adds a thread-safe `profile_override(model_id, *, plan_enabled=None,
   usable_window_tokens=None)` context manager backed by `contextvars`.
   Production `PROFILES` remain immutable and schema/database formats stay
   unchanged, while evaluation runs can test `S2` (working plan off) and `S3`
   (half usable context window) through the real admission and session paths.
2. **Benchmark runner and analyzer (`src/harness_runtime/eval_runner.py`,
   `evals/macos-native/run.py`):**
   - Computes deterministic per-task and dataset SHA-256 digests (`--dry-run`).
   - Isolates each run in a temporary single-commit Git repository containing
     only `task/repo/` (never `checks/` or `solution/`), then supervises
     Maxcode's real built-in agent across setups `S0`–`S3`.
   - Overlays `checks/` onto a clean copy of the post-run worktree (stripping
     `.git`, `.build`, `.swiftpm`) and grades with the fixed `swift test` /
     `xcodebuild` command.
   - Records per-task JSONL telemetry (pass, edit status, stop reason, turns,
     tool calls, elisions, distillations, peak projected tokens, token usage,
     list-price USD cost including repricing tiers, duration, grader log tail),
     with `--resume` and `--max-cost-usd` spending caps.
   - Implements the exact paired decision procedure from
     [model-evaluation-plan.md](model-evaluation-plan.md): exact two-sided
     McNemar tests, Benjamini-Hochberg FDR adjustment, seeded paired bootstrap
     95% cost CIs, the 2-point margin rule, and pilot cost-cap alerts.
3. **Nested-worktree OS sandbox repair (`src/harness_runtime/sandbox.py`):**
   Testing `S1` (shell-only `run_command`) inside a Maxcode-managed worktree
   (`<state>/workspaces/<id>`) uncovered a defect on both platforms: hiding the
   parent `<state>` directory overrode the child worktree's read/write access in
   Seatbelt and mounted an empty read-only tmpfs over it in bubblewrap.
   - Seatbelt now re-opens read/write strictly for the declared nested worktree
     (with `file-read-metadata` only on intermediate ancestor paths) while
     keeping `<state>` files, directory listings, sibling workspaces, and
     `<worktree>/.git` denied.
   - Bubblewrap now mounts `--tmpfs <state>`, bind-mounts the declared child
     worktree and its read-only `.git`, then remounts `<state>` read-only.

## Verification

- All 20 native macOS evaluation tasks pass oracle reference grading on
  Xcode 27.2 / Apple Swift 6.4.2 (`test_eval_tasks.py` with
  `MAXCODE_MAC_EVAL_ORACLE=1`: 9 tests / 60 task-mode runs green in 132.9 s).
- `tests/test_eval_runner.py`: 10/10 pass against a local loopback stub server
  covering `S0`–`S3`, hidden-check isolation, real Seatbelt `run_command` edit,
  Anthropic half-window enforcement, pricing/repricing math, McNemar/BH/bootstrap
  decisions, JSONL resume, budget cap, and `run.py --dry-run` / `--analyze`.
- `tests/test_sandbox.py`: 25 pass (1 Linux-only skip), including live Seatbelt
  verification that a nested worktree is readable/writable while `<state>` DB,
  directory listings, sibling worktrees, and `.git` remain blocked.
- Static checks: `ruff` and `mypy` clean; full local suite and persistence demo
  verified below.

## Honest limits

- No live paid model benchmark runs have been executed yet; API keys for OpenAI
  and/or Anthropic (or a resolved ChatGPT plan counting path) are still needed
  before running the 20-task pilot.
- The bubblewrap nested-worktree mount order is verified by unit tests on macOS
  and still needs live execution inside the Ubuntu systemd container.
