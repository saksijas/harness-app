# INFRA-526 candidate notes: `project_teams` CHECK widening and the minting flip (INFRA-400 slice 5, state B)

Base: `feature/infra-526` off state A (INFRA-519, merged). The slice
plan is `docs/infra-400-diagnosis.md` section 2, slice-5 row. This
candidate ships migration 0135 (the CHECK-widening rebuild) and the
`MINTED_BOUND_STATES` flip together, in one candidate, not as separate
B1/B2 candidates -- see "Deviation from the state-A plan" below.

## Outcome

Migration 0135 rebuilds `project_teams` (SQLite cannot `ALTER` a CHECK
in place, so this is the standard create/INSERT-SELECT/DROP/RENAME
rebuild, migration 0109's pattern) so the `state` CHECK admits
`builder_bound` / `reviewer_bound` alongside the seven values migration
0058 already allowed. Every column, default and row is preserved
verbatim, and `one_live_team_per_project` is recreated unchanged.
`project_team_names.MINTED_BOUND_STATES` now maps
`BUILDER_BOUND -> "builder_bound"` / `REVIEWER_BOUND -> "reviewer_bound"`
(the identity mapping), so `ProjectTeamService.bind_fable` /
`bind_sol` and the rotation/reviewer-replacement writers mint the
role-named spelling directly. No reader changed: `canonical_team_state`,
`is_live_team_state` and `LIVE_TEAM_STATES` already accepted the
role-named spelling from state A (INFRA-519).

## Review contract (docs/review-contract.md)

### 1. For each changed operation

**Migration 0135 (schema rebuild).**

- **Entry point.** `Database.open`'s migration runner: it applies every
  `migrations/*.sql` file whose version exceeds the database's current
  `schema_migrations` max, in order, each in its own transaction. 0135
  is the first version above 134 in this candidate.
- **State change.** One transaction: `project_teams` is rebuilt onto
  `project_teams_0135` with the widened CHECK, every row copied by
  `INSERT ... SELECT` column-for-column, the old table dropped, the
  scratch table renamed back to `project_teams`,
  `one_live_team_per_project` recreated, and
  `schema_migrations(135, ...)` inserted -- all inside the same
  `BEGIN IMMEDIATE` / `COMMIT`.
- **Identity and revision checks.** The migration runner's own gate:
  `schema_migrations`'s stored `version` column, compared against each
  migration file's numeric prefix. It runs a version only once.
- **Retry and recovery.** Idempotent via `schema_version`: a second
  `Database.open` on an already-135 database finds no migration file
  above 135 and runs nothing. A crash mid-transaction leaves SQLite's
  own rollback journal to restore the pre-135 table; `BEGIN IMMEDIATE`
  means no other writer can observe a half-rebuilt table.
- **Refusal behavior.** None at the migration layer itself (a
  rebuild-and-copy of an already-valid table cannot violate the new,
  wider CHECK). The CHECK it installs is the refusal surface for the
  writers below.

**The minting flip (`MINTED_BOUND_STATES` / `minted_team_state`,
reached through `ProjectTeamService.bind_fable` / `bind_sol` /
`_rotate_fable_member` / `replace_reviewer_member`).**

- **Entry point.** The five `project_teams.py` writer sites (unchanged
  call sites from state A), which all resolve the state to store through
  `_state_with_builder` / `_state_with_reviewer` -> `minted_team_state`.
- **State change.** Same rows, same transactions as state A. Only the
  stored `state` string differs: `builder_bound` / `reviewer_bound`
  instead of `fable_bound` / `sol_bound`.
- **Identity and revision checks.** Unchanged from state A: every writer
  compares the row it read (`project_key`, `generation`, and the stored
  `state` it CAS'd on) before writing; a row in either spelling still
  matches its own CAS because the comparison is against the exact value
  just read, never a hardcoded literal.
- **Retry and recovery.** Unchanged from state A: replay of the same
  bind call re-reads the current row and CASes on it; a stale
  `expected_generation` still refuses with `StaleTeamMember`.
- **Refusal behavior.** The migration 0135 CHECK is what makes the
  minted value acceptable in the first place -- if 0135 had not applied
  (schema still 134), the INSERT would refuse with
  `sqlite3.IntegrityError` (proved by
  `test_the_live_check_admits_the_minted_spelling` and, pre-526, by
  state A's `test_the_live_check_admits_only_the_minted_spelling`). A
  genuinely unknown state string is still refused post-135; zero writes,
  same as before.

### 2. Applicable cases, chosen per operation

| Case | Test |
| --- | --- |
| Normal success: writers mint the role-named spelling | `test_bind_writes_the_minted_spelling` |
| Migration preserves every row, every state, verbatim | `tests/test_db.py::test_migration_0135_widens_check_and_preserves_rows` |
| Refusal: CHECK admits the nine valid values, rejects an unknown one | `test_the_live_check_admits_the_minted_spelling`, and the same assertion again inside the migration test |
| Replay: migration runner is idempotent via `schema_version` | `test_migration_0135_widens_check_and_preserves_rows` (`Database.open` applied once through `_apply_through`, then again through the real runner; `schema_version() == 135` and every row unchanged) |
| Readers accept both spellings, planted directly (upgrade, and rows written before/after a revert) | `test_reserve_and_resolve_read_a_builder_bound_team[legacy/role]`, `test_bind_sol_completes_a_builder_bound_team[...]`, `test_bind_fable_completes_a_reviewer_bound_team[...]`, `test_replace_reviewer_member_binds_a_builder_bound_team[...]`, `test_decommission_readers_treat_either_spelling_as_live[...]`, `test_builder_seat_reads_the_team_member_in_either_spelling[...]`, `test_profile_rollout_shows_the_duo_in_either_spelling[...]` |
| Forward-revert rollback: a reverted `MINTED_BOUND_STATES` still writes and reads correctly on a schema-135 database | `test_forward_revert_still_writes_and_reads_both_spellings` |
| Guard: no raw state/column literal escapes the naming layer | `test_no_raw_team_state_or_column_literal_outside_the_layer`, `test_the_guard_catches_a_new_raw_comparison` |

Skipped, with reasons:

- **Competing mutation.** Unchanged from state A: every writer's CAS
  compares the exact stored value, in whatever spelling, so two
  connections racing on the same row still resolve to exactly one
  winner regardless of which spelling either side happens to read or
  write. State A already covers this invariant end to end; this
  candidate changes only which spelling is minted, not the compare.
- **Interrupted external action.** No external effect (push, merge,
  launch) follows a project-team bind or the migration; both are pure
  durable-state operations.
- **Stale input.** No new identity input is introduced. The existing
  `expected_generation` staleness check is state A's, unchanged here.

### Rollback

Rollback is a **forward revert**, not an inverse migration. Once 0135
applies, the live schema is 135. A state-A binary (migrations max 134)
is refused outright by the schema gate:
`activation.py`'s `checkout_migration_max(...) != live_schema` check
(around `activation.py:657-663`) and `reconcile.py`'s
`schema_version_mismatch` finding (around `reconcile.py:481-497`) --
such a binary can never even attach to this database, so "roll back to
a state-A binary" is not an available recovery for a schema already at
135.

The supported rollback instead reverts only
`project_team_names.MINTED_BOUND_STATES` to its state-A (legacy-spelling)
mapping and keeps migration 0135. The resulting binary is at migration
max 135 -- passes the schema gate -- and writes `fable_bound` /
`sol_bound` again. This is safe because the widened CHECK 0135 installed
accepts both the legacy and the role-named spellings, and no reader
changed between state A and state B: `canonical_team_state` /
`is_live_team_state` / `LIVE_TEAM_STATES` already treated the
role-named spelling as live before this candidate. So a forward-reverted
binary reads every role-named row a not-yet-reverted state-B binary
minted, exactly as proved by
`test_forward_revert_still_writes_and_reads_both_spellings`.

### Deviation from the state-A plan

`docs/infra-519-candidate-notes.md:81-94` planned B1 (the CHECK
widening, shipped alone, with an inverse rebuild migration, while
writers still minted the legacy spelling) and B2 (the flip, as its own
candidate) as two separate steps, specifically so B1's rollback could be
"the inverse migration with zero role-named rows present." This
candidate ships both in one step instead.

That combination is safe, and the inverse migration described there
turns out to be unnecessary, because the rollback this table actually
needs is the forward revert above: once any candidate bumps the live
schema to 135, a state-A *binary* is refused by the schema gate
regardless of whether B1 and B2 ship separately or together -- the
inverse rebuild B1 alone would have shipped only mattered if some
recovery path needed to get the live schema back to 134, and none does,
because the widened CHECK is a strict superset (it accepts every row a
pre-135 binary could have written, plus two more values) and no reader
distinguishes 134 from 135. Combining B1 and B2 removes an intermediate
state (CHECK widened, writers still minting the legacy spelling) that
added a rebuild-and-an-inverse-rebuild's worth of migration risk without
buying a rollback path that forward-revert doesn't already provide more
cheaply.
