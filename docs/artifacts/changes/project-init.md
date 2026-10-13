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
- Adoption is provenance only until a run consumes it: `harness run
  --fixture agent` loads the project config (the `--repository` root
  when bound, otherwise the current directory), verifies each adopted
  file's digest, and submits the exact verified bytes in the task
  config — a queued run cannot pick up content changed between submit
  and start. A changed or vanished adopted file fails the run submit
  with an actionable conflict (AT-15 invalidation), never silently
  trusting stale content.
- Inside the session, each adopted item becomes a `user`-role,
  `user_instruction`-trust message — user priority, never
  system/developer authority — prefixed with a provenance header and
  bound by `source_ref` to a `resource-guidance-N` opaque resource
  whose descriptor artifact stores the full adoption record.
  Unadopted project files are never loaded.
- `harness run --fixture agent --context PATH` (repeatable, ≤32,
  ≤1 MiB each) completes K1's assembly inputs: a user-selected file
  enters the session as a `user`-role, `untrusted_source`-trust
  message — S2's rule that project content stays untrusted regardless
  of who selected it — with `path`/`sha256`/`bytes` provenance in a
  `resource-context-N` descriptor artifact. Missing, unreadable,
  directory and oversized paths refuse at submit; resolved-path
  duplicates dedupe. Selection is submit-time, so the committed bytes
  are exactly what was read.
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
- `load_guidance` returns verified content for an unchanged adoption
  and conflicts on a changed or deleted file (`tests/test_init.py`).
- A supervised agent run with adopted guidance commits it as a
  `user`/`user_instruction` message with its provenance artifact and
  `resource-guidance-1` record; malformed guidance entries refuse
  config validation (`tests/test_agent_run.py`).
- A supervised agent run with a selected file commits it as a
  `user`/`untrusted_source` message ordered after the task request and
  adopted guidance, with `resource-context-1` provenance; the loader
  dedupes aliases and refuses missing, directory and oversized paths
  (`tests/test_init.py`, `tests/test_agent_run.py`).

- A run bound to a different `--repository` or run from another
  directory does not pick up this project's config — project lookup
  checks exactly one root, not parent directories.
- Adopted guidance and selected files only reach built-in agent runs;
  the Claude Code adapter keeps its own context system.
- Selected files go on the wire as-is — including a sensitive file the
  user explicitly selects; the sensitive-file deny list guards
  model-initiated tool reads, not explicit user selection.
- The configuration filename (`maxcode.json`) and record shapes are API
  design decisions the spec leaves open; a later version can migrate.
- Init does not create the state directory or a git repository; a
  project's runtime store still initializes lazily on first use under
  `--state-dir`.
- Shell integration (completions, PATH edits) is out of scope by B1's
  "no silent shell configuration" clause; that stays a manual user step.
