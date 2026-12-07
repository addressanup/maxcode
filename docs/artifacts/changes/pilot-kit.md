# Part 5: V1 user pilot protocol, onboarding, and tracker

Tier 2, solo assurance, branched from `feat/release-packaging` (`bd76f3e`).

## Scope and changes

Prepares the V1 user pilot before recruitment or dogfooding starts:

1. **Pre-registered pilot protocol (`pilot/protocol.md`):**
   - Locks in the two-phase rollout: **Phase 1** solo use (1–2 weeks, 10+
     matched tasks) followed by **Phase 2** with **5–10 developers** across
     macOS (Apple Silicon) and Ubuntu 24.04/26.04 LTS (2–4 weeks, 50+ matched
     tasks, at least 2 testers per OS).
   - Fixes numerical pass/fail bars for all six V1 measures: data/secret safety
     (0 incidents), setup time (≤ 15 min), resume speed (≥ 30% faster or ≤ 30 s),
     context-rebuilding steps (≤ 1 and lower than baseline), lost/restarted task
     rate (≤ 10% and no worse than baseline), accepted outcomes (≥ 70% and within
     5 points of baseline), and voluntary repeat use (≥ 60%).
2. **Tester quick-start guide (`pilot/onboarding.md`):**
   - Plain-English setup instructions covering Homebrew / `.deb` install,
     `harness doctor`, `harness sandbox check`, connecting keys or external
     CLIs, running a full coding task through verification/export, logging
     results, and clean state removal.
3. **Pilot logger and scorecard (`pilot/tracker.py`, `tests/test_pilot_kit.py`):**
   - Appends setup and task entries to a local JSONL file (`setup`, `task`) and
     computes an honest scorecard (`report`) that stays `needs_more_data` until
     minimum sample sizes and OS coverage are reached.

## Verification

- `tests/test_pilot_kit.py` covers solo pass/wait states, safety/setup failure
  gating, Phase 2 dual-OS cohort checks, and CLI roundtrips.
- Lint (`ruff`), `mypy`, and Python 3.9 syntax checks pass.

## Honest limits

- This slice provides the protocol, onboarding guide, and scoring tool; no
  observed pilot results exist yet. V1 stays open until Phase 1 and Phase 2
  produce real logged evidence.
