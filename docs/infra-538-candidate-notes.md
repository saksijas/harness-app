# INFRA-538 candidate notes: rename migration-env markers to `.builder-*`

Base: `main` at `a7191112`.

## Outcome

The two migration-environment marker files are renamed:
`.fable-isolated-worktree` → `.builder-isolated-worktree`
(`ISOLATION_MARKER`) and `.fable-provision-record` →
`.builder-provision-record` (`PROVISION_RECORD`), both in
`src/hermes_orchestrator/migration_env.py`. Every write now writes only
the new name. There is no long-lived dual read: the old spelling
appears in exactly one place in code, a private `_LEGACY_*` constant
pair consulted only by the one-shot migration helper
`_migrate_legacy_marker`.

## Entry point

The two real production read sites each call the migration helper
before reading:

- `require_isolated_worktree(worktree, slug=...)` — the gate's
  isolation check (`migration_gate.py`).
- `load_provision_record(config)` (and `require_provision_record`,
  which calls it) — the gate's provision-record check.

## State change

The migration helper's only state change is a filesystem rename inside
the worktree/repo directory being read: `os.replace(old, new)` when the
old-name file exists and the new-name file does not. No database row,
no other file, and no content is touched — the renamed file's bytes are
unchanged. A pre-existing worktree or rehearsal that still carries an
old-name marker is rewritten to the new name the first time it is read,
never lost.

## Replay

Once a marker has been renamed, a second read of the same worktree/repo
is a no-op: the old-name file no longer exists, so the helper returns
immediately, and only the new-name file is ever consulted or written
again.

## Both present

If both the old- and new-name files exist (e.g. a marker written by a
newer checkout to the new name, with the old-name file surviving from
before), the helper keeps the new-name file untouched and removes the
old-name file. The new-name file's content always wins; the old-name
file's content is never read or merged in.

## Refusal

None. The rename is a pure filesystem operation with no new failure
mode: an absent old-name file is a no-op, and an unreadable/unwritable
worktree directory already fails the surrounding read (missing marker,
permission error) exactly as before the rename.
