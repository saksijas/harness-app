# INFRA-527 candidate notes: mint the role-named `reviewer_task` spellings (INFRA-400 slice 6, state B)

Base: `origin/main` at `a00d3887`, which carries state A (INFRA-520,
merged as `31a2b326`, activated at gen 240). The slice plan is
`docs/infra-400-diagnosis.md` section 2, slice-6 row; state A's design
and reader inventory are in `docs/infra-520-candidate-notes.md`.

## Outcome

`events.MINTED_REVIEWER_TASK_EVENTS`, `MINTED_REVIEWER_TASK_AGGREGATES`
and `MINTED_REVIEWER_TASK_EXTERNAL_CLOSE_KINDS` now map every canonical
value to itself, so every writer mints the role-named spelling:
`reviewer_task_reconcile.{completed,refused,retry_pending}`,
`reviewer_task.{retired,retire_refused,retirement_intended}`, aggregate
types `reviewer_task_reconcile` / `reviewer_task` /
`reviewer_task_retirement`, and `ExternalClose.kind` `reviewer_task`.
Nothing else in `src/` changed. No reader changed: the `canonical_*`
helpers and `is_reviewer_task_external_close_kind` already accepted both
spellings in state A. No existing row, event or sealed decommission
receipt is rewritten. The dual-spelling write window for this slice ends
with this merge; readers keep accepting both forever.

## No migration

Every minted value lands in a column with no CHECK or enum:
`events.event_type` / `events.aggregate_type` (plain `TEXT NOT NULL`,
migration 0001), `project_decommissions.external_json` (JSON text; the
only CHECK is on `state`), and `external_effects.operation`, which the
fence claim builds as `f"close_{kind}"` (plain `TEXT`). Checked against
the migration files and the live schema (read-only). The
`sol_task_reconciliations` / `sol_task_retirements` tables keep their
names (state A's decision); their CHECKs cover `phase` / `state` only.
`ExternalClose.kind`'s `Literal[...]` already includes `reviewer_task`.

So this candidate adds **no migration** and does not depend on
INFRA-526's 0135.

Fence identity is spelling-independent: `external_fence_target` maps
both kinds to `sol_thread:<ref>`, and `pending_external_close` matches on
`(adapter, target, state)`, never on `operation`. So the fence consults
in `project_teams.py` / `codex_merger.py`, which still pass
`SOL_TASK_EXTERNAL_CLOSE_KIND`, see a fence row that state B claimed.
The one visible difference is a fresh fence row's `operation` text
(`close_reviewer_task`), which `system_winddown.py` only puts into an
operator status string. State A's notes already flagged this.

## Review contract (docs/review-contract.md)

### 1. For each changed operation

The only change is which string the `minted_reviewer_task_*` helpers
return. It is reached through three writer entry points.

**`SolTaskReconcile.run` / `RetireDuplicateSolTask.run`
(`sol_task_reconcile.py`).**

- **Entry point.** Same as state A. The CLI verbs
  `sol-task-reconcile` / `sol-task-retire` are unchanged.
- **State change.** Same rows and transactions as state A. Only the
  journaled `event_type` / `aggregate_type` strings differ.
- **Identity checks.** Unchanged. The reconciliation and retirement rows
  are keyed by `operation_id` / `retirement_id` and the
  `(project_key, thread_id)` open index, never by event type.
- **Retry and recovery.** Unchanged. Replay finds its row by id, so an
  operation started under state A and resumed under B (or the reverse)
  can journal events of both spellings for one aggregate. Every reader
  canonicalizes them.
- **Refusal.** Unchanged. A refusal still refuses with zero writes and
  is now journaled as `reviewer_task*.refused` / `retire_refused`.

**`decommission_project` / `close_external` (`project_decommission.py`).**

- **Entry point.** Same as state A.
- **State change.** The committed receipt's reviewer item carries kind
  `reviewer_task`. The retirement-intended event and aggregate use the
  role name. The fence claim writes `operation = close_reviewer_task`.
- **Identity checks.** Unchanged. The fence target is spelling-independent
  (see above). `_find_external_item` matches kinds that the same replay
  loaded from the sealed receipt, so each receipt keeps whatever
  spelling it was sealed with.
- **Retry and recovery.** A receipt sealed under either spelling is
  replayed by `close_external` in either state. This is proven both
  ways below.
- **Refusal.** Unchanged (`ExternalCloseInFlight`, `DecommissionRefused`).

### 2. Cases chosen

All tests are in `tests/test_infra520_sol_task_event_types.py` unless
another file is named.

| Case | Test |
| --- | --- |
| Normal success: the tables mint role names | `test_owner_module_mints_exactly_the_state_b_role_named_spellings`, `test_minted_helpers_return_the_role_named_spelling_in_state_b` |
| Normal success through the real writers | `test_state_b_sol_task_reconcile_writes_role_named_rows`, `test_state_b_retire_duplicate_writes_a_role_named_row`, `test_state_b_decommission_writes_role_named_event_and_kind`; flipped pins in `test_sol_task_reconcile.py` (every event-type pin), `test_project_decommission.py` and `test_project_decommission_external.py` |
| B to A rollback: a reverted writer mints legacy again, and both spellings stay as written and canonicalize the same | `test_rollback_to_state_a_mints_legacy_rows_beside_state_b_rows` (`RetireDuplicateSolTask.run` in both states) |
| B to A rollback: a reverted reader settles a receipt that B sealed | `test_rollback_to_state_a_settles_a_receipt_state_b_sealed` (`close_external`) |
| Readers accept both spellings in both states | `test_task_evidence_reads_either_spelling_in_either_state` (`read_task_evidence`, 4 spellings × 2 states), `test_task_evidence_recognizes_either_sol_task_event_spelling` |
| State B settles an old sealed `sol_task` receipt | `test_state_b_close_external_still_settles_an_old_sealed_sol_task_receipt` (a real state-A writer seals it), `test_close_external_settles_an_injected_legacy_sol_task_kind_row` |
| The rollback simulation is faithful | `test_revert_to_state_a_restores_exactly_the_infra520_tables` |
| Fence identity is the same for both kinds | `test_external_fence_target_is_identical_for_both_kind_spellings`, `test_project_decommission_sol_fence.py` |
| Guard: no raw legacy literal outside `events.py` | `test_no_raw_sol_task_literal_outside_the_canonicalizing_helper`; also INFRA-519's `test_no_raw_team_state_or_column_literal_outside_the_layer` (green) |

The rollback is simulated by `_revert_to_state_a`, which monkeypatches
the three `MINTED_*` tables back to their state-A values (the inverted,
fixed `*_ALIASES` tables) and nothing else. That is exactly the code a
revert of this candidate changes. It does not exec an old checkout.

Skipped, with reasons:

- **Competing mutation.** The CAS and exclusivity checks key on ids and
  fence targets, never on spelling. That is unchanged from state A and
  covered there.
- **Interrupted external action.** The archive and close paths are
  unchanged. A crash between claim and settle replays through
  `close_external`, and the replay tests above cover the cross-spelling
  receipt.
- **Stale input.** This candidate adds no new identity input.

### Rollback

B to A is a **code-only revert** of the three table values in
`events.py`. There is no migration, and the schema max is unchanged at
134, so a state-A binary (`31a2b326` or later) passes the activation
schema gate and reads every role-named row, as proven above. Rollback
floor: once a role-named row exists, do not fall back to a checkout
older than `31a2b326`. Its readers match only `sol_task*`. Nothing
enforces this floor because the migrations match. INFRA-528 has the
same caveat.

## Not changed

- `docs/infra-400-diagnosis.md` slice-6 row. The adjacent slices
  (INFRA-526 / INFRA-528) edit the same table, so this candidate leaves
  the row alone to avoid a conflict. A follow-up can mark the row
  "state B done (INFRA-527)".
- Table names, `sol_thread:` fence prefix, CLI verbs: out of scope, as
  in state A.
- `tests/test_cli.py::test_project_decommission_recover_replays_pending_external_closes`
  now checks the kind `reviewer_task`. The test already fails on
  `origin/main` at its `channel_launch` assertion (line 45420), before
  it reaches that loop. It is not one of the 4 known test_cli failures,
  but it fails the same way on `a00d3887`.
