# Migration rollback support

2026-05, installation/diagnostics D1, work in progress.

Runtime format migrations only go forward. Without a recovery artifact, an
upgrade is irreversible: after `state.sqlite3` advances to a new
`runtime_format`, older binaries refuse it and there is nothing to restore.
`TaskStore` now writes a consistent pre-migration copy before any upgrade
runs, and the format-fencing error names the file to restore.

## What is implemented

- `_pre_migration_backup` runs at the head of every writable `TaskStore`
  open, before `SessionStore` touches the file. It probes the database
  read-only and copies it when a migration is about to run: stored
  `runtime_format` below the current `RUNTIME_FORMAT`, or a harness
  application file whose session `user_version` is stale. Fresh files,
  current files, foreign files and newer formats skip the copy.
- The copy uses the SQLite backup API, so the image is a consistent
  committed snapshot including WAL contents — never a byte copy of a live
  file. It lands beside the state file as `state.pre-format-N.sqlite3`
  (or `state.pre-version-N.sqlite3` for a session-schema-only upgrade),
  chmod 0600 inside the mode-0700 state directory.
- Publication is atomic and non-clobbering: the copy is written to a
  per-process temporary name and published with `os.link`, so a
  concurrent opener either sees the first writer's file or fails to
  publish and keeps the existing one. The earliest backup for a source
  format is therefore always the one kept.
- Migrations themselves were already atomic — every version step commits
  inside one `BEGIN IMMEDIATE` transaction, so a failed migration rolls
  back to the pre-upgrade file state. The backup covers the successful
  upgrade the operator wants to undo, not partial writes.
- A stored format newer than the running binary raises an
  `IncompatibleStore` that names the restore procedure: "Stop every
  harness process and copy state.pre-format-N.sqlite3 over
  state.sqlite3 to roll back." This applies to writable opens and
  read-only opens (the read-only check now distinguishes newer formats
  from merely stale ones).
- `doctor` reports `permissions.state_directory.pre_migration_backups`
  as the sorted list of backup filenames present, so the recovery
  surface is discoverable without reading the directory.

## Verified

- Format-5 downgrade fixtures reopen writable, write
  `state.pre-format-5.sqlite3` (mode 0600, version 5 image with the
  pre-migration schema), and migrate to 14 — the backup keeps exactly
  the tasks present before the upgrade.
- A second upgrade cycle never overwrites the earlier backup.
- Current-format reopens and read-only opens write no backup.
- A stored format 999 is rejected with the restore hint naming the
  backup file on both writable and read-only opens; without a backup on
  disk the error carries no filename.
- Doctor output schema-validates with the new field.

## Honest limits

- Rollback is a file restore, not a command. There is no
  `harness rollback` verb; the error message documents the manual copy,
  which is the safe form while processes may hold the state file.
- Restoring a backup discards everything recorded after the upgrade —
  runs, artifacts, terminals. The backup is a snapshot, not a merge.
- Backups accumulate until the operator removes them; `purge` does not
  touch them. Signed updates and removal/uninstall remain open in D1.
- The backup probes and restores only `state.sqlite3`. Content outside
  the database (workspaces, spool files) is not part of the format and
  is unaffected by rollback.
