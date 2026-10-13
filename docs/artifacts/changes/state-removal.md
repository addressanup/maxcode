# State removal

2026-05, installation/diagnostics D1, work in progress.

P3 requires that uninstallation let the user retain or remove task data
and credentials independently, preserve unintegrated work by default, and
handle active processes explicitly. `harness state remove` is the data-side
of that contract; the package mechanism owns the binary itself.

## What is implemented

- `harness state remove` previews the removal: task count, owned files,
  retained workspaces, pre-migration backups, lock files, foreign files,
  installed service units and credential profiles — with `blockers`
  naming every reason the apply would refuse. The preview never writes.
- `harness state remove --apply` re-verifies under held locks and then
  deletes only runtime-owned content: `state.sqlite3` and its sidecars,
  `state.pre-*.sqlite3` backups, `*.lock` files and stale backup
  temporaries, plus `workspaces/` children when `--remove-workspaces`
  was passed. Foreign files are never touched; when they remain, the
  directory is kept and they are reported under `foreign`.
- Blockers refuse with exit 11 (`Conflict`): unsettled tasks
  (`active_runs`), a held or unverifiable lock (`lock_held`,
  `lock_unverifiable`), retained workspaces without the flag
  (`retained_workspaces`), an installed queue-service unit that would
  recreate state (`service_installed`), a state file this binary cannot
  read (`state_incompatible`), and an unreadable credential index when
  `--credentials` was requested (`credential_index_unreadable`).
- Apply acquires every existing `*.lock` before deleting and refuses if
  a lock file appeared after the probe — a supervisor that started
  between preview and deletion is live work, not a stale lease.
- `--credentials` removes each credential profile through the store that
  holds it (keychain, secret service or file store), then the profile
  index and empty store directories — independently of whether the
  state directory existed. Credentials are otherwise untouched.
- `service_installed` reports `null` when the platform's service
  manager cannot be queried; the install-path check alone cannot prove
  a unit file's absence there, so `null` is the honest middle state.

## Verified

- Preview on a populated directory lists tasks, files and blockers and
  writes nothing.
- Apply on a settled state removes the database, sidecars and backups
  and removes the empty directory.
- A queued task and a held `queue-service.lock` each block apply; the
  state survives both refusals.
- A foreign file in the state directory survives apply and is reported;
  the directory is kept.
- Retained workspaces block apply until `--remove-workspaces`; the
  flag removes them and the directory.
- A `file`-store credential profile survives a default apply and is
  removed by `--credentials` along with the index and store directory.
- CLI preview and apply responses schema-validate; a blocked apply
  exits 11.

## Honest limits

- Removal covers the state directory and the credential store only —
  project `maxcode.json` files, Git checkouts and exported bundles are
  the user's own files and are never touched.
- A lock file created in the tiny window between the apply-time glob
  and the unlink is possible in principle; the re-glob immediately
  before deletion makes it a refusal, and a still-later creator fails
  honestly opening a missing state file.
- `service_installed: null` (manager unreachable) is non-blocking; a
  unit file that exists while its manager is down cannot be proven.
- Signed update verification remains the open D1 piece; this slice is
  removal only.
