# Project init and guidance adoption

2026-05, installation B1 / instruction-trust K1, work in progress.

`harness init [DIRECTORY]` configures one project directory — the current
directory by default — by writing `maxcode.json`. It creates exactly one
file, never modifies an existing file, and never touches shell
configuration. A `maxcode.json` that is not a readable version-1 maxcode
configuration fails as an actionable conflict (exit 11) naming the file
rather than being silently replaced.

## What is implemented

- The `harness` entry point is the package's console script
  (`pyproject.toml [project.scripts]`), satisfying B1's "installation
  provides `harness`".
- `harness init` writes `maxcode.json` atomically (temp file +
  `os.replace`, private 0o600 mode): `tool`, `schema_version: 1`,
  `created_at`, and a `guidance` list.
- Re-running `init` on a configured project is idempotent: it reports
  `state=existing`, preserves `created_at`, and rewrites nothing unless
  new guidance is adopted.
- `harness init --guidance PATH` (repeatable) records explicit
  per-file adoption under K1: each record binds the adopter's username,
  `scope=project`, the source path (as passed and resolved), the exact
  content (`sha256` + byte length) and the adoption timestamp.
  Re-adopting a changed file refreshes its digest — stale provenance
  never persists silently, matching AT-15's changed-file invalidation.
- Adoption is provenance only. Recorded guidance is never loaded into
  any run's privileged instructions automatically; binding adopted
  content into a run's instruction layers is a later context-assembly
  slice.
- Refusals: a missing/unreadable/directory guidance path, a file over
  the 1 MiB adoption bound, and a foreign or malformed `maxcode.json`
  all refuse before any write — a refused adoption leaves no config.

## Verified

- Fresh init creates the private config; a second init returns
  `existing` without rewriting `created_at` (`tests/test_init.py`).
- Existing sibling files are byte-identical after init.
- Malformed, foreign-tool and malformed-guidance `maxcode.json` files
  each raise the named conflict; a non-directory root refuses.
- An adopted `AGENTS.md` binds its SHA-256, byte count, resolved path,
  adopting user and `project` scope; editing it and re-adopting updates
  the digest with one record per resolved path.
- CLI responses validate against the diagnostic schema; an unreadable
  guidance path exits 2 and a conflicting config exits 11.

## Honest limits

- The configuration filename (`maxcode.json`) and record shapes are API
  design decisions the spec leaves open; a later version can migrate.
- Adoption provenance is not yet consumed by any run — the file that
  turns `scope=project` records into user-priority instruction items is
  the pending context-assembly work.
- Init does not create the state directory or a git repository; a
  project's runtime store still initializes lazily on first use under
  `--state-dir`.
- Shell integration (completions, PATH edits) is out of scope by B1's
  "no silent shell configuration" clause; that stays a manual user step.
