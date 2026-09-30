# INFRA-519 candidate notes: `project_teams` bound states and member columns (INFRA-400 slice 5, state A)

Base: `origin/main` a931a986 (INFRA-514 slice 2 state A merged). The
slice plan and inventory are in `docs/infra-400-diagnosis.md` section
1.5 and the slice-5 row of section 2. This candidate does not edit that
file, so it cannot conflict with the other slices' PRs. The diagnosis
row should be updated at merge time using the text under "Diagnosis
update" at the end of this file.

## Outcome

One naming layer, `src/hermes_orchestrator/project_team_names.py`, is
now the only place in `src` that spells a `project_teams` half-bound
state or a member column:

- **States.** `BUILDER_BOUND = "builder_bound"` and
  `REVIEWER_BOUND = "reviewer_bound"` are the canonical names.
  `canonical_team_state()` maps the stored legacy spellings
  `fable_bound` / `sol_bound` to them. `team_state_spellings()` expands
  canonical states into every stored spelling for a SQL `IN`.
  `LIVE_TEAM_STATES` (both spellings of every live state) and
  `is_live_team_state()` replace the three copies of the live-state
  tuple (`project_teams._LIVE_TEAM_STATES`, which had no callers,
  `reviewer_seats._LIVE_TEAM_STATES` and
  `project_decommission.LIVE_TEAM_STATES`, which is still re-exported for
  `project_registry`).
- **Minted spelling.** `MINTED_BOUND_STATES` is the single constant
  writers go through (`minted_team_state()`). In state A it still maps to
  `fable_bound` / `sol_bound`. The five writer sites in
  `project_teams.py` (`bind_fable`, `bind_sol`, `_rotate_fable_member`,
  and both branches of `_replace_reviewer_in`) now call
  `_state_with_builder` / `_state_with_reviewer`, which return `ready` or
  the minted half-bound spelling.
- **Columns.** `TeamColumns` holds the eight physical column names
  (`BUILDER_CELL_ID = "fable_cell_id"` through
  `REVIEWER_PROVIDER = "sol_provider"`). All SQL outside the layer names
  a member column through it: `project_teams.py` (`_record`, every
  UPDATE, the reserve INSERT, and the new shared `_INSERT_FULL_TEAM`
  used by rotation and reviewer replacement), `reviewer_seats.py`,
  `builder_seats.py`, `project_decommission.py`, `sol_task_reconcile.py`,
  `codex_merger.py` (`ThreadReferences` count) and
  `remote/profile_rollout.py`. Raw-row readers outside `project_teams.py`
  select the column under a role-named alias (`AS session_id`,
  `AS builder_cell_id`, ...), so a later physical rename changes only the
  constant.
- **Python API unchanged.** `ProjectTeam` field names
  (`fable_cell_id`, `sol_thread_id`, ...), `ProjectTeamService` method
  names and keyword arguments (`bind_fable`, `resolve(fable_cell_id=...)`)
  are not durable identifiers. They are left alone so INFRA-513
  (profiles), `role_reconcile` and `profile_rollout` keep a stable reader
  API. Renaming them is slice 8 (display/Python names).

**Pattern guard.**
`tests/test_project_team_names.py::test_no_raw_team_state_or_column_literal_outside_the_layer`
parses every `src/**/*.py`. It fails on any non-docstring string literal
naming `fable_bound`, `sol_bound`, `builder_bound`, `reviewer_bound` or
one of the eight member columns anywhere outside `project_team_names.py`.
That covers a new raw comparison (`team.state == "sol_bound"`), a new
raw writer, and new raw SQL.
`test_the_guard_catches_a_new_raw_comparison` proves the guard fires.

## Migration decision: none in state A

Schema, CHECK constraint and rows are unchanged. No migration file ships.

- State A writes only the legacy spellings, and migration 0058's CHECK
  already admits them. Nothing state A does needs a wider CHECK.
- Readers accepting the role spellings is a code-only change. The live
  `state IN (...)` lists now also carry `builder_bound` /
  `reviewer_bound`, which match nothing until something writes them.
- A column rename cannot be "read in both spellings" (a SELECT of a
  missing column fails). So the state-A form of the column rename is the
  mapping layer, and the physical names stay as they are.
- Shipping the rebuild now would put a table rebuild and a schema bump on
  the critical path with no reader or writer that needs it. It would also
  make rolling this candidate back a schema rollback: a checkout behind
  the live schema cannot be activated.

**What state B needs (not in this candidate).**

1. **B1, CHECK widening.** Rebuild `project_teams` with the CHECK
   admitting all nine values (the seven current ones plus
   `builder_bound` and `reviewer_bound`). Number it one past main's
   maximum migration at that time (main is at 0133 today; the live db is
   at 133). Copy every row unchanged, recreate
   `one_live_team_per_project`, rehearse on a `.backup` of live state
   with row counts and a content checksum, and ship the inverse (a
   rebuild back to 0058's CHECK that refuses to run while any role-named
   row exists). Ship B1 on its own, while writers still mint the legacy
   spelling. Rolling back B1 is then the inverse migration with zero
   role-named rows present.
2. **B2, flip.** Set `MINTED_BOUND_STATES` to the identity mapping. This
   is code-only. Rolling B2 back to A or B1 is safe because every
   state-A reader accepts role-named rows (proven below).
3. **Physical column rename (optional).** Rename the columns only if
   operator-facing SQL needs it. That needs its own rebuild plus
   inverse, because a binary cannot read a column it does not know. The
   mapping layer keeps the code change to the eight constants.
   Recommendation: do not rename the physical columns. The columns are
   internal, and the role-named SELECT aliases already hide them from
   every reader outside `project_teams.py`.

## Review contract (docs/review-contract.md)

**Entry points.** `ProjectTeamService.reserve / bind_fable / bind_sol /
resolve / replace_reviewer_member` (driven by `runtime.reconcile_project_teams`,
`review_intake`, `cli` reviewer-seat and `sol_task_reconcile`);
`project_decommission.project_is_decommissioned` and
`decommission_project`; `reviewer_seats.builder_session_ids` /
`builder_profile_aliases` (duo-check and Builder-seat guards);
`ProfileRolloutService.snapshot` (`GET /api/profile-rollout`, the
console profiles page).

`duo_check.py`, `role_reconcile.py` (`roles status`), `review_intake.py`,
`cli.py` and `dashboard_sources.py` never read a `project_teams` state
value or name a member column in SQL. `review_intake` and `cli` use
`ProjectTeam` attributes and `resolve(sol_thread_id=...)` keywords, which
are unchanged. Templates (`profile_rollout.html`, `projects.html`,
`project_detail.html`, `project_archive.html`) render the stored `state`
as display text. It is not canonicalized, so the rendered text keeps its
stored spelling.

**State change.** None beyond before: the same rows, in the same
transactions, with the same legacy spellings.

**Identity and revision checks.** Every CAS still compares
`state = <the stored value just read>`, so a row in either spelling
matches its own CAS. The live-state membership checks (`project_is_decommissioned`,
the `decommission_project` NOT_LIVE and other-live checks,
`_reprove_sol_task`, `project_registry` listings, and the builder
session/alias reads) now use both spellings.

**Replay/rollback.** No row is rewritten. Rolling A back to main is the
ordinary rollback because nothing state A writes differs. Rolling B back
to A is safe, as proven by the role-spelling cases below and the live-copy
rehearsal.

| Case | Test (`tests/test_project_team_names.py`) |
| --- | --- |
| Normal success: writers mint the legacy spelling | `test_bind_writes_the_minted_spelling`, `test_state_a_mints_the_legacy_spelling` |
| Schema still refuses the role spelling (why B1 must precede B2) | `test_the_live_check_admits_only_the_minted_spelling` |
| Duplicate/replay: `reserve` converges on a half-bound team in either spelling, `resolve` refuses it | `test_reserve_and_resolve_read_a_builder_bound_team[legacy/role]` |
| Follow-on transition from either spelling to `ready` | `test_bind_sol_completes_a_builder_bound_team[...]`, `test_bind_fable_completes_a_reviewer_bound_team[...]`, `test_replace_reviewer_member_binds_a_builder_bound_team[...]` |
| Successor generation minted in the legacy spelling whatever the predecessor carried | `test_replace_reviewer_member_successor_is_minted_in_the_legacy_spelling[...]` |
| Decommission readers treat either spelling as live | `test_decommission_readers_treat_either_spelling_as_live[...]` |
| Builder-seat identity reads (duo-check guard) | `test_builder_seat_reads_the_team_member_in_either_spelling[...]` |
| Profile rollout read shows the duo | `test_profile_rollout_shows_the_duo_in_either_spelling[...]` |
| Guard | `test_no_raw_team_state_or_column_literal_outside_the_layer`, `test_the_guard_catches_a_new_raw_comparison` |

The role-spelled rows are planted with `PRAGMA ignore_check_constraints`
on a separate connection. That stands in for a row a B binary writes
after B1. With main's `src` restored, `...decommission...[role]`,
`...builder_seat...[role]` and the guard test fail (3 failures), and the
rest pass. The `project_teams.py` paths pass on main too, because they
never compared the half-bound states. Their role cases are regression
cover for the CAS-on-stored-spelling invariant.

Skipped: competing mutation (unchanged CAS; the stored value is compared
exactly), interrupted external action (no external effect changed),
stale input (no new identity input).

`tests/test_project_decommission_sol_fence.py::test_only_the_known_sol_thread_writers_touch_sol_thread_id`
statically finds the writers of `sol_thread_id`. It now also recognizes
the `_INSERT_FULL_TEAM` / `{_C.REVIEWER_THREAD_ID}` spellings, and it
still finds exactly `bind_sol`, `_replace_reviewer_in` and
`_rotate_fable_member`.

## Rehearsal on a copy of live state (read-only)

`sqlite3 "file:~/.local/share/hermes-orchestrator/state.db?mode=ro" ".backup <scratch>/state.db"`
gives schema 133 and 18 `project_teams` rows (2 `ready`, 3 `sol_bound`,
11 `superseded`, 2 `retired`). A probe script computed, per project,
`live_team`, `ready_team`, `ready_projects`, `project_is_decommissioned`,
`builder_session_ids` and `builder_profile_aliases`, plus a sha256 over
every row. The rows sha256 was `c36cfd05...2d4166`.

- Candidate `src` versus main `src` on the copy: **byte-identical
  output**.
- The three `sol_bound` rows were restated to `reviewer_bound` on a
  second copy, simulating a B2 writer. The candidate's output equals its
  output on the original, modulo the spelling. Main's `src` on that copy
  reports `harness-runtime-environments` (a live `reviewer_bound` team
  beside a retired generation) as **decommissioned**, which is exactly
  the rollback hazard state A removes.

## Tests run (focused, foreground, one run at a time)

- `test_project_team_names.py`, `test_project_teams.py`,
  `test_project_teams_reviewer_member.py`, `test_project_decommission*.py`
  (5 files), `test_project_registry.py`, `test_builder_seats.py`,
  `test_duo_check.py`, `test_role_reconcile.py`,
  `test_roles_status_review_seat.py`, `test_sol_task_reconcile.py`,
  `test_db.py`, `remote/test_profile_rollout.py`,
  `remote/test_project_console.py`: **466 passed**.
- `test_codex_merger.py`, `test_runtime.py`, `test_reviewer_seat_flip.py`:
  428 passed and 2 failed, and both failures reproduce with main's `src`
  (a931a986):
  `test_codex_merger.py::test_ponytail_guard_binds_nowhere_but_the_managed_sol_boundary`
  (`claude.py` imports `codex_ponytail_guard`) and
  `test_reviewer_seat_flip.py::test_candidate_ready_exits_one_for_a_real_seat_handoff_failure`
  (already listed as pre-existing in the diagnosis).
- `ruff check` on every changed `.py` file passes. Only the two new files
  were `ruff format`ted.

## Diagnosis update (apply to `docs/infra-400-diagnosis.md` at merge)

Slice-5 row, Migration column: "none for state A (reader layer
`project_team_names`); B1 = CHECK-widening rebuild + inverse, shipped
alone before the B2 flip; physical column rename optional and not
recommended". Section 1.5: add "`project_team_names` is the only spelling
site (INFRA-519)".
