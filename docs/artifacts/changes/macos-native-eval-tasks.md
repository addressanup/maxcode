# Native macOS evaluation tasks

Tier 2, solo assurance, based on `6f55dd9ea39cea738eccdb710b78d66f58b61b48`.
On 11 October 2026 the user asked for the 20 maxcode-authored Mac tasks that
the [model evaluation plan](model-evaluation-plan.md) needs, because no public
benchmark covers native Swift and Xcode work. This change adds the tasks, a
grader and tests. It does not run an agent, call a model or change runtime
code, formats, schemas or dependencies.

## Scope and acceptance

Add [20 tasks](../../../evals/macos-native/README.md) under
`evals/macos-native/tasks/`, each with an instruction, the starting package,
hidden checks and a reference solution. Add a test helper,
[`tests/eval_tasks.py`](../../../tests/eval_tasks.py), that validates manifests
and layouts and grades a task natively, and
[`tests/test_eval_tasks.py`](../../../tests/test_eval_tasks.py).

Acceptance: structure tests run in the default suite on both platforms.
Opt-in native grading (`MAXCODE_MAC_EVAL_ORACLE=1`) shows, for every task, that
the original fails its hidden checks and the reference solution passes them.
Visible tests pass before a logic fix, and every other category fails to build
before its fix, for the intended reason.

## Design

A manifest has exactly `schema_version`, `id`, `title`, `category`,
`toolchain`, `instruction` and `timeout_seconds`; Xcode tasks add `scheme`.
Manifests carry no command text: the grader builds a fixed `swift test` or
`xcodebuild ... test` command. Grading copies the task into a private
temporary directory, overlays the solution when requested and then the hidden
checks, and runs with a minimal environment (`PATH`, `LANG`, `TZ=UTC`, plus
`HOME`, `TMPDIR` and `DEVELOPER_DIR` when set) and the task timeout. Scratch
and DerivedData stay inside that directory. An earlier probe found that
`xcodebuild -list` without `-derivedDataPath` writes into the user's global
DerivedData folder; the grader never runs that form, and the probe's entry was
removed.

Validation rejects unknown keys or values, IDs that do not match their
directory, untrimmed or oversized text, timeouts outside 60–1,800 seconds,
packages that fetch dependencies, hidden or build paths, hidden checks outside
`Tests/` or already present in `repo/`, and solutions that touch hidden checks.

| Task | Category | Toolchain | What is wrong |
|---|---|---|---|
| `ascii-slug` | logic | xcodebuild | Slugs keep accents and punctuation. |
| `bundled-resource` | manifest | xcodebuild | A JSON resource is not declared, so `Bundle.module` is missing. |
| `counter-actor` | concurrency | swiftpm | Shared mutable counter state fails Swift 6 checks. |
| `csv-quoted-fields` | logic | swiftpm | The CSV parser ignores RFC 4180 quoting. |
| `decimal-invoice-total` | logic | swiftpm | Money uses `Double`; totals need `Decimal` and half-up rounding. |
| `generic-mean-constraints` | build | swiftpm | A generic mean lacks numeric constraints. |
| `grapheme-truncation` | logic | swiftpm | Truncation counts UTF-16 units and splits emoji. |
| `lower-bound-search` | logic | xcodebuild | Binary search has off-by-one bounds. |
| `lru-cache-recency` | logic | swiftpm | The cache evicts the newest entry and ignores reads. |
| `main-actor-loader` | concurrency | swiftpm | A loader calls a main-actor model unsafely and skips failure cleanup. |
| `missing-target-dependency` | manifest | swiftpm | A target imports a module it does not depend on. |
| `query-encoding` | logic | swiftpm | Query values are not percent-encoded. |
| `regex-deployment-target` | manifest | swiftpm | `Regex` needs a higher minimum macOS version. |
| `retry-backoff-cap` | logic | swiftpm | Backoff is off by one and uncapped. |
| `semver-ordering` | logic | swiftpm | Versions compare as strings, ignoring prerelease rules. |
| `sendable-renderer` | concurrency | swiftpm | Child tasks share a non-Sendable class. |
| `shape-perimeter-requirement` | build | swiftpm | Types miss a new protocol requirement. |
| `snake-case-config` | logic | swiftpm | Decoding ignores snake_case keys and a default. |
| `throwing-sum-propagation` | build | swiftpm | A throwing call is not marked `try` or propagated. |
| `week-start-calendar` | logic | xcodebuild | Week ranges ignore the calendar's first weekday and time zone. |

## Risks and limits

- The tasks are small and written by maxcode, so they are easier and less
  varied than real projects. They test native toolchain handling, not
  large-codebase skill.
- Instructions name the APIs that hidden checks use, which narrows the
  solution space.
- Tests cannot see how a fix was made: an agent can satisfy a concurrency task
  with a design the instruction forbids. Some checks require an actor or
  `Sendable` type at compile time; review remains necessary.
- After publication, later models can learn the tasks and their solutions.
- Results depend on the toolchain. On the diagnostic Mac, `xcodebuild` warns
  that CoreSimulator is older than Xcode 27 expects; macOS-destination tests
  still run. Simulator destinations are not used.

## Compatibility and rollback

The Linux test image now copies `evals/` so the structure tests run there.
No runtime module, CLI, schema, format or dependency changes. Rollback deletes
`evals/`, the two test files and the image lines, and reverts the documents.
