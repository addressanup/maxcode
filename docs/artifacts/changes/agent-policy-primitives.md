# Model-free agent policy primitives

Tier 2, solo assurance, based on `3b714eebd1b1b2c42e09c4b7c27286d4b44a1aaa`.
On 11 October 2026 the user chose to start the built-in agent pieces from the
[harness-design evidence](harness-design-evidence.md) that cannot run anything.
This is a deliberate early start: F5 and F6 remain open, and nothing in this
slice admits inference, dispatches a tool or changes a runtime path.

## Scope and acceptance

Add a `harness_agent` package with three pure modules over JSON-compatible
values. Each validates its input strictly and raises `InvalidSnapshot` on
malformed values. None calls a model, counts tokens, executes a tool, opens
storage or reads the environment, and no runtime or CLI module imports them.

- `harness_agent.context` selects the
  [staged context management](../../model-independent-session-architecture.md#staged-context-management)
  stages for one projection. Callers supply rendered token counts and stub
  sizes from the profile's counting method; the module returns elided items,
  turns to distill, the projected size and an outcome of `unchanged`,
  `elided`, `distill` or `blocked`. It also renders revision 1 stub text with
  a bounded error excerpt for failed results.
- `harness_agent.plan` validates a complete replacement
  [working plan](../../model-independent-session-architecture.md#working-plan),
  computes its canonical SHA-256 digest and renders revision 1 plan and
  reminder text.
- `harness_agent.repetition` decides `continue`, `notice` or `stop` after the
  latest proposal, under the recommended repeated-proposal control in the CLI
  specification's E contract, and renders revision 1 notice text.

Acceptance: unit tests cover every selection rule, boundary, outcome and
rejected input below and pass on CPython 3.11 and the Mac's CPython 3.9. Lint,
types, the full native and Linux suites, the demo and packaging checks pass or
any unrelated failure is recorded unchanged. Formats remain canonical 2 /
runtime 8; schemas, dependencies and existing behavior do not change.

## Design

**Context.** A policy has seven integers: `window_tokens` (the usable input
window), `soft_permille`, `hard_permille`, `recent_permille`, `recent_turns`,
`bulky_tokens` and `summary_tokens`. Thresholds use integer per mille because
canonical records reject floats; limits round down. Items are `fixed` (protected
instructions, the task request, adopted guidance, current facts, the plan),
one optional `summary`, or history `message` and `tool_result` items with
nondecreasing turn numbers. A pinned history item stays verbatim, and its turn
is never distilled.

The recent window keeps the newest `recent_turns` whole turns, then older
turns while they fit `recent_permille` of the window. When the projection
reaches the soft limit, every bulky `succeeded` or `failed` tool result outside
that window whose stub is smaller is elided, as in the study's algorithm. An
item already elided by an earlier projection stays elided, because the study's
history kept its stubs while maxcode recomputes projections from immutable
records. When the result still reaches the hard limit, distillation covers the
fewest oldest whole unpinned middle turns that bring the projection, counting
the new summary at `summary_tokens` and dropping any previous summary, to the
soft limit, or all such turns. Distillation is skipped if it would not shrink
the projection. A projection larger than the window is `blocked` with reason
`context_not_representable`.

**Plan.** A plan has 1 to 50 steps with exactly `content` and `status`.
Content is 1 to 500 characters without surrounding whitespace or control
characters; status is `pending`, `in_progress` or `completed`, with at most one
in progress. Validation never repairs input. The digest covers canonical JSON.

**Repetition.** A streak is the run of latest proposals with the same tool
name and argument SHA-256. A notice is due exactly when the streak reaches
`notice_after`: `failing` when those proposals all failed, otherwise
`repeating`. `stop` is due when the trailing identical failures reach
`stop_after_failures`. `denied` and `unknown` outcomes are not failures and end
the failing run. The decision depends only on the recorded proposals, so a
restarted loop can replay them.

Texts adapt the study's appendix prompts to these rules. The study's
thresholds (0.60/0.85/0.30, two turns, notices at five and stop at eight) stay
starting values: every threshold is an explicit caller input with no default.

The study did not test: integer thresholds, turn-granular distillation, the
soft-limit distillation target, the summary reserve, sticky elision across
recomputed projections, error excerpts, or ending a failing run on a denial or
unknown outcome; the study specified only that denials do not count as
failures. These are maxcode choices that the A1 evaluation can revise.

## Risks and rollback

These interfaces precede the projector, plan tool and loop that will call
them, so integration can still change them; nothing depends on them yet.
Selection is only as good as the caller's counts and classification: an item
wrongly marked as a history tool result could be elided. The future projector
must classify protected records as `fixed`. Starting before F6 adds no
execution or authority path, so the safety gate's purpose is unaffected;
integration still waits for F6 and the A1–A3 briefs.

Rollback removes the package, its tests and the documentation lines that cite
this brief. No data, format, schema or dependency migration exists.
