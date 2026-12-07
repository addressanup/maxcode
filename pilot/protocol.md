# Maxcode v1 User Pilot Plan

This plan locks in the cohort, duration, and pass/fail bar **before** testing starts so results stay honest.

---

## Two Phases

### Phase 1 — Solo Use (1–2 weeks)
- **Who:** Project author, on real daily coding tasks.
- **Goal:** Catch obvious rough edges before inviting other developers.
- **Minimum tasks:** 10 matched tasks (at least 5 with Maxcode, 5 with your normal workflow).
- **Gate to start Phase 2:**
  - Zero lost or corrupted user edits.
  - Zero leaked credentials.
  - All P0 crash/blocker bugs found during solo use are fixed.

### Phase 2 — Small Developer Pilot (2–4 weeks)
- **Who:** 5–10 developers across **macOS (Apple Silicon)** and **Ubuntu 24.04/26.04 LTS** (at least 2 testers on each OS).
- **Goal:** Measure whether Maxcode actually saves time and protects work on real projects.
- **Minimum tasks:** 10 matched tasks per developer (50+ total across the group, split between Maxcode and their usual tool).

---

## What Every Tester Tracks

For each coding task (both normal workflow and Maxcode), log:
1. **Setup time** (minutes to install, pass `harness doctor`, and start the first task — logged once per tester).
2. **Resume time** (seconds to pick up a task again after closing the terminal, switching machines/tasks, or pausing).
3. **Re-explain steps** (how many manual prompts, pasted files, or re-run commands it took to rebuild context).
4. **Lost / restarted work** (did you have to throw away the run and start over after an interruption or crash?).
5. **Finished & accepted** (did the task pass checks and get accepted into your codebase?).
6. **Voluntary repeat use** (in week 2+, did you choose Maxcode on a new task without being asked?).
7. **Friction & bugs** (every error, slow step, or surprise — recorded alongside what worked well).

---

## Pass / Fail Bar for v1 Launch

Maxcode passes the pilot only when **all** of these hold in Phase 2:

| Metric | Pass Bar |
|---|---|
| **Data & secret safety** | **0** cases of corrupted repos, lost user changes, or leaked secrets |
| **Setup time** | Median setup **≤ 15 minutes** |
| **Resume speed** | Median resume time **≥ 30% faster** than baseline (or **≤ 30 seconds**) |
| **Context rebuilding** | Fewer manual re-explain steps than baseline (median **≤ 1 step** on Maxcode) |
| **Lost / restarted tasks** | Lower restart rate than baseline (and **≤ 10%** on Maxcode) |
| **Accepted work** | **≥ 70%** accepted outcomes (and within 5 points of baseline) |
| **Repeat use** | **≥ 60%** of testers voluntarily use Maxcode again in their final week |

---

## Honest Decision Rule
- **All pass:** Clear to ship v1 publicly with only these measured numbers (no invented claims).
- **Safety fails:** Stop pilot immediately and fix before continuing.
- **Value or UX misses:** Fix the top friction points or cut scope, then re-test on a fresh 2-week round before launching.
