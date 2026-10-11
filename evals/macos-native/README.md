# Native macOS evaluation tasks

Twenty small Swift packages for the
[model evaluation plan](../../docs/artifacts/changes/model-evaluation-plan.md).
Each one is a fix a coding agent makes on a Mac; hidden checks then grade it.
Nothing in maxcode runs an agent on them yet.

## Layout

Each `tasks/<id>/` directory contains:

- `task.json`: the ID, title, category, toolchain, the instruction given to
  the agent and a timeout. Xcode tasks also name their scheme.
- `repo/`: the package the agent receives.
- `checks/`: hidden test files, added only after the agent finishes. Never
  show them to the agent.
- `solution/`: a reference fix that replaces or adds files in `repo/`.

Grading copies `repo/`, applies the changes under test, adds `checks/` and runs
`swift test`, or for `xcodebuild` tasks
`xcodebuild -scheme <scheme> -destination platform=macOS test`, with private
scratch and DerivedData folders. A task passes when that command exits 0.
Manifests never contain commands; the grader builds them from the toolchain.

| Category | Tasks | Starting state |
|---|---|---|
| `logic` | 11 | Builds and passes its visible tests; hidden tests expose the bug. |
| `build` | 3 | Does not compile. |
| `manifest` | 3 | `Package.swift` is wrong, so the package does not build. |
| `concurrency` | 3 | Fails Swift 6 data-race checks. |

Four tasks are graded with `xcodebuild`; the rest use `swift test`. All
packages use Swift 6 language mode, need no dependencies or network, and
target macOS 14 or later.

## Rules for new tasks

- The original fails its hidden checks, and the reference solution passes them.
- A logic task's visible tests pass before the fix; other categories fail to
  build before the fix.
- Hidden checks only add new files under `Tests/`.
- Instructions state any API the hidden checks rely on.
- Tests set time zones and locales explicitly.

## Checking the tasks

The normal test suite checks every manifest and file layout. Grading all
tasks natively takes about two minutes on the diagnostic Mac:

```sh
MAXCODE_MAC_EVAL_ORACLE=1 .venv/bin/python -m unittest discover -s tests -p test_eval_tasks.py -v
```

These tasks live in this repository. Once it is published, later models can
learn them, so treat results for models trained after publication as possibly
memorized.
