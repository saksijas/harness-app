# INFRA-517 candidate notes: correction source names (INFRA-400 slice 3)

Scope: `lead_corrections.source` values `codex_review` / `claude_review`
become role-named. This candidate ships **state A only** (readers accept
both spellings; writers still mint the legacy ones); the state B flip is
a separate, later candidate. See `docs/infra-400-diagnosis.md` section
1.4 and slice plan row 3, and `INFRA-514`'s rules for every slice.

## 1. The minted spelling: `review`, not `reviewer_review`

The issue text's example (`reviewer_review`) is not what this candidate
mints. The chosen spelling is `review`, for three reasons:

1. **Matches the naming of the role-neutral siblings that already
   exist** alongside it in the same column: `ci_failure`,
   `qa_rejection`, `graph_same_scope`. None of those repeats its own
   kind in its name (`qa_rejection`, not `qa_rejection_rejection`);
   `reviewer_review` would be the only source label in the column that
   does.
2. **It is the spelling `docs/infra-400-diagnosis.md`'s slice plan
   (row 3) already names** for this slice: "Correction source label
   from the adapter: `review` (role) for new rows... the runtime goes
   into the payload, not the label." There is exactly one reviewer
   role now (not one per merger runtime), so `review` says what the
   correction is (a reviewer correction) without also trying to encode
   which adapter produced it -- that distinction, if ever needed again,
   belongs in the row's payload, not its identity label.
3. **A live test fixture already anticipates it.** Independent of this
   candidate, `tests/test_work_context.py:129` seeds a `lead_corrections`
   row with `source = 'review'`. `work_context` never filters by
   `source` (confirmed below), so that value was inert either way, but
   it is corroborating evidence the codebase already converged on this
   spelling before this slice existed.

`REVIEW_SOURCE = "review"` (`src/hermes_orchestrator/reviews.py`) is the
one clearly-named constant. The state B flip is exactly two literals:
`ReviewService._correction_source`'s two `return` statements change from
`CODEX_REVIEW_SOURCE`/`CLAUDE_REVIEW_SOURCE` to `REVIEW_SOURCE`.

## 2. What shipped (state A)

- `REVIEW_SOURCE = "review"`, and `REVIEW_CORRECTION_SOURCES` extended
  to `(CODEX_REVIEW_SOURCE, CLAUDE_REVIEW_SOURCE, REVIEW_SOURCE)` --
  the existing cross-label lookup `ReviewService._find_review_
  correction_in` / `_deliver_review_correction_in` (INFRA-393 critique
  M6) already loops this tuple, so extending it is the entire reader
  change for the DB-scoped dedup path; **no second lookup was added**.
- `canonical_review_source(source: str) -> str` (new, module-level in
  `reviews.py`): the single canonicalizing helper for any OTHER reader
  that needs to recognize a `lead_corrections` row as a reviewer
  correction regardless of spelling. Returns `REVIEW_SOURCE` for any
  value in `REVIEW_CORRECTION_SOURCES`, and the input unchanged for
  everything else (`ci_failure`, `qa_rejection`, `graph_same_scope`,
  and the two operator clarification labels below).
- `ReviewService._correction_source` is **unchanged in behavior**: it
  still returns only `codex_review` / `claude_review`. Nothing in this
  candidate writes `review`.
- No migration. `lead_corrections.source` carries no CHECK constraint
  (migration `0009_legacy_channel_upgrade.sql`, plain `TEXT NOT NULL`),
  so no schema change is needed to accept the new spelling.

## 3. Every reader found (grep, `codex_review` / `claude_review` /
`source =` / `source IN` / correction source filters)

| Reader | File | Compares `source`? | Change needed |
| --- | --- | --- | --- |
| Cross-label correction lookup | `reviews.py::_find_review_correction_in`, `_deliver_review_correction_in` | yes, loops `REVIEW_CORRECTION_SOURCES` | tuple extended (only change) |
| Correction source mint | `reviews.py::_correction_source` | writes the literal | none (state A) |
| Default param | `lead_outbox.py::deliver` / `deliver_in` (`source: str = "codex_review"`) | default only; every real caller passes `source` explicitly (verified: `reviews.py`, `graph_same_scope.py`) | none |
| `lead_outbox.find_in` / `deliver_in` dedup key | `lead_outbox.py` | filters by the exact `source` value passed in (parameterized SQL) | none; already spelling-agnostic |
| `work_context` pending corrections | `work_context.py:691` | **no** -- selects all `state = 'pending'` regardless of `source` | none |
| `ci_window.py` | correction_json / CI repair bindings | **no** -- a different mechanism (`ci_merge_ledger.correction_json`), not `lead_corrections.source` | none |
| `hermes_tools.py` (`pending_corrections`/`fetch_correction`/`ack_correction`) | routes by `correction_id`, never `source` | **no** | none |
| Dashboards (`dashboard_sources.py`, `remote/dashboard_mockup.py`, `remote/views.py`) | no `lead_corrections.source` filter found; `dashboard_sources.py`'s one `source` column read is `profile_capacity_observations.source` (capacity provenance, unrelated -- kept per diagnosis section 0) | **no** | none |
| `task_evidence.py:1180` | formats `f"Correction from {row['source']} {state}"` | display text only, echoes the value verbatim | none |
| `graph_same_scope.py` | its own `SOURCE` constant, a different correction kind | **no**, distinct kind | none |
| Prompts | grep found no `codex_review`/`claude_review` in `prompts/` | n/a | none |

Nothing outside `reviews.py`'s own triplet ever compares
`lead_corrections.source` against a literal review-runtime spelling.
Every other reader either ignores `source` entirely or treats it as
opaque display text, so they all "keep working" unmodified. Confirmed
by running `tests/test_work_context.py`, `tests/test_lead_outbox.py`,
`tests/test_hermes_tools.py`, `tests/test_ci_window.py`,
`tests/test_dashboard_sources.py`, `tests/test_dashboard_wiring.py`.

## 4. The two operator-written clarification labels

`codex_review_clarification` / `codex_review_clarification_followup`
(1 row each, live db) are hand-written by an operator; no code writes
or reads them (diagnosis section 1.4). `canonical_review_source` passes
both through unchanged (they are not in `REVIEW_CORRECTION_SOURCES`),
and no code path anywhere compares `source` against these two literals,
so this rename cannot start misclassifying or breaking them. Covered by
`test_canonical_review_source_passes_through_every_non_reviewer_source`
in `tests/test_reviews.py`.

## 5. Rollback safety (B->A)

**Direction proven safe -- state B's writes rolled back to state A.**
`test_state_a_readers_dedup_a_row_minted_under_the_future_spelling`
(`tests/test_reviews.py`) patches the minted spelling to the new value
(monkeypatches `ReviewService._correction_source` to return
`REVIEW_SOURCE`, standing in for the one-line state B flip), delivers a
`corrections_required` verdict through the real entry point
(`ReviewService.complete_review`) so a `lead_corrections` row is
written with `source = "review"`, then removes the patch -- leaving
every method under test exactly this candidate's shipped state-A code
-- and replays the SAME verdict. The state-A `_find_review_correction_in`
/ `_deliver_review_correction_in`, unmodified, still find the `"review"`
row and dedup onto it: one row, one `lead_correction.queued` event, one
notification, no duplicate.

**Why the other direction is the unsafe one (and why state A avoids
it).** An OLD, pre-INFRA-517 binary's `REVIEW_CORRECTION_SOURCES` has
only the two legacy entries. If it read a FRESH `"review"` row (which
only exists once state B has actually started minting it), its lookup
loop would never try `"review"`, miss the existing row, and deliver a
duplicate correction for the same candidate -- the exact defect class
INFRA-393 critique M6 already fixed once for a runtime flip. State A
(this slice) never exposes any binary to that failure, because state A
never mints `"review"` in the first place; only the later state B
candidate does, at which point every binary in the fleet has already
picked up state A's readers (or the flip is refused). This is the same
asymmetry `docs/infra-400-diagnosis.md`'s general rollback rule states:
ship reader-accepts-both before flipping what is written, so B->A is
safe and A is never exposed to unrecognized new rows.

## 6. Tests

All through real entry points, none through a helper the production
path never calls:

- `tests/test_reviews.py`:
  - `test_correction_source_never_mints_the_role_named_spelling` --
    `_correction_source` state A output space excludes `REVIEW_SOURCE`.
  - `test_canonical_review_source_normalizes_every_accepted_spelling`
    (parametrized: `codex_review`, `claude_review`, `review`).
  - `test_canonical_review_source_passes_through_every_non_reviewer_source`
    (parametrized: `ci_failure`, `qa_rejection`, `graph_same_scope`, and
    the two operator clarification labels).
  - `test_state_a_readers_dedup_a_row_minted_under_the_future_spelling`
    -- the B->A rollback proof (section 5), through
    `ReviewService.complete_review`.
  - Full file: 158 passed (`uv run pytest tests/test_reviews.py -q`).
- Reader regression sweep (unmodified behavior, real entry points):
  `tests/test_lead_outbox.py`, `tests/test_work_context.py`,
  `tests/test_hermes_tools.py` (correction registration/fetch/ack/
  pending intents), `tests/test_ci_window.py`,
  `tests/test_dashboard_sources.py`, `tests/test_dashboard_wiring.py`.

## 7. Pre-existing failures observed (not caused by this candidate)

`reviews.py` and `tests/test_reviews.py` are the only files this
candidate touches; none of the following failures exercises
`lead_corrections.source`, `_correction_source`, or
`canonical_review_source`:

- `tests/test_reviewer_seat_flip.py::test_candidate_ready_exits_one_for_a_real_seat_handoff_failure`
  -- already listed as pre-existing in
  `docs/infra-400-diagnosis.md` section 3 ("Pre-existing failures on
  2cc7f9b3").
- `tests/test_dashboard_sources.py::test_work_graph_fact_edges_mark_prerequisite_release`
  -- fails in isolation too; exercises roadmap prerequisite-release
  edges in `project_work_graph.py`, unrelated to correction sources.
- `tests/test_intent_continuity.py` (6 failures, e.g.
  `test_september_13_stale_goal_sequence_cannot_resume_superseded_work`)
  -- exercise `control_operations` / `children.completed` refresh and
  goal-sequence continuity, no `lead_corrections` involvement.

## 8. Caveat

The rollback test proves the read-side dedup is spelling-agnostic once
a row exists under `"review"`; it does not itself flip state B (out of
scope for this candidate, and INFRA-514 asks for the flip as a separate
step). The state B candidate's whole diff should be the two-literal
change in `_correction_source` plus updating
`test_correction_source_reads_the_projects_configured_merger_runtime`
and `test_correction_source_defaults_to_codex_review_with_no_resolver_wired`
(and this candidate's
`test_correction_source_never_mints_the_role_named_spelling`, which
must then assert the opposite).
