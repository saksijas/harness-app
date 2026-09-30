# INFRA-549 candidate notes: narrow the reviewer-fix path policy

Operator decision (2026-09-25): a Reviewer may fix a migration or pricing
finding itself when the exact fix is stated with no choice left open, it is
within the 3-file / 50-line reviewer-fix budget, it changes logic rather
than database structure, and focused tests prove it. Still always returned
to the Builder: database-structure (DDL) changes, public API, generated
artifacts, broad consumer changes, and anything needing a choice between
approaches. Verification is the Reviewer's focused tests; the ~50-minute
full PR2 rehearsal against a copy of production is not rerun before merge
— it runs after merge, and any failure is fixed forward (optimistic-CI
rule). This is a path-policy and prompt-text change only: no lifecycle
state, migration, or external effect.

## What changed

1. `src/hermes_orchestrator/reviewer_fix.py` `_EXCLUDED_CATEGORIES`:
   - Dropped the `pricing/economics` category entirely (was
     `(?i:pricing|economics|billing)`, matched on path text). Pricing
     *logic* files are now ordinary source and go through the same
     mechanical-fix budget as anything else.
   - Narrowed `schema/migration` from
     `(^|/)(migrations?|schemas?)(/|$)|\.sql$` to
     `(^|/)migrations?(/|$)|\.sql$` — dropped the bare `schemas?`
     directory match. A `schema/` or `schemas/` directory that is not
     itself under the (already separately excluded) `public API
     surface` pattern (`(^|/)schemas/`) is now ordinary source; only an
     actual migrations directory (`migrations/`, `prisma/migrations/**`,
     etc.) or a `.sql` file anywhere still counts as database structure.
   - `generated artifact` and `public API surface` patterns are
     unchanged.
   - Updated the module docstring (top-of-file INFRA-194 policy
     narration) to match: it no longer lists `pricing/economics` as
     excluded, and states the schema/migration exclusion is
     database-structure only.

2. **Prompt text** (`prompts/claude-merger.md` and
   `prompts/codex-merger.md`): both carried the same excluded-category
   sentence ("...schema or migration, public API, generated-artifact,
   pricing or economics, or broad consumer change..."). Both were updated
   to the operator's wording — a stated, choice-free pricing or migration
   *logic* fix stays eligible; the returned list is now
   judgment-bearing/architectural/database-structure (DDL)/public
   API/generated-artifact/broad-consumer, plus anything needing a choice
   between approaches; and a line states focused tests are the whole
   verification, with the post-merge PR2 rehearsal / fixed-forward rule
   named explicitly.

   **Finding**: the issue names only `prompts/codex-merger.md` as
   rendering the Claude Reviewer contract, but
   `seat_packages._RUNTIME_PROMPT_FILES[("merger", "claude-code")]`
   resolves `prompts/claude-merger.md` for a Claude Reviewer seat (see
   `src/hermes_orchestrator/seat_packages.py:82`); `codex-merger.md` is
   what a codex-runtime merger seat resolves
   (`_PROMPT_FILES["merger"]`). Both files carried the identical sentence
   (`claude-merger.md` ~lines 27-34, `codex-merger.md` ~lines 42-49), so
   both needed the edit — confirmed by grep before editing.

3. **Tests**:
   - `tests/test_reviewer_fix.py`: updated the excluded-path
     parametrizations (dropped `schema/accounts.yml` and
     `src/hermes_orchestrator/pricing.py`/`docs/billing_notes.md` as
     *excluded* cases; added `prisma/migrations/0002_init.sql` and a
     bare `db/manual_change.sql` as still-excluded schema/migration
     cases). Added
     `test_now_eligible_paths_are_not_categorically_excluded`, proving
     `src/pricing/quote.ts`, `src/hermes_orchestrator/pricing.py`,
     `docs/billing_notes.md`, `src/jobs/backfill_prices.py` (a
     data-migration script outside any migrations directory), and
     `schema/accounts.yml` (a `schema/` directory that is not a
     migrations directory) all now pass staged eligibility.
   - `tests/test_merger_prompt.py`: updated
     `test_prompt_states_the_forward_implementation_first_contract`'s
     pinned clauses to the new wording.
   - `tests/test_seat_packages.py`: added
     `test_claude_reviewer_launch_text_states_the_infra_549_reviewer_fix_scope`,
     which ships the real `prompts/claude-merger.md` into the seat's
     resolved prompt root (the same pattern `_ship_review_contract`
     already uses) and asserts the bound Claude-code merger seat's
     rendered `instructions` carry the new wording and no longer carry
     "pricing or economics".

   `tests/test_merger_prompt.py::test_prompt_is_one_operational_paragraph`
   fails on unmodified `main` (asserts 3 blank-line-separated paragraphs,
   finds 5) — confirmed by running it on HEAD before making any edit here.
   Unrelated pre-existing failure; this change does not add or remove any
   paragraph break, so the failure is identical before and after.

## Before / after path policy

| Path example | Before | After |
| --- | --- | --- |
| `migrations/0099_x.sql` | schema/migration (excluded) | schema/migration (excluded) |
| `prisma/migrations/0002_init.sql` | schema/migration (excluded) | schema/migration (excluded) |
| `db/manual_change.sql` (bare `.sql`, no migrations dir) | schema/migration (excluded) | schema/migration (excluded) |
| `schema/accounts.yml` | schema/migration (excluded) | eligible (ordinary source) |
| `schemas/review-verdict.json` | public API surface (excluded) | public API surface (excluded, unchanged) |
| `src/hermes_orchestrator/pricing.py` | pricing/economics (excluded) | eligible (ordinary source) |
| `docs/billing_notes.md` | pricing/economics (excluded) | eligible (ordinary source) |
| `src/pricing/quote.ts` | pricing/economics (excluded, matched `pricing`) | eligible |
| `src/jobs/backfill_prices.py` (data-migration logic, no migrations dir) | eligible (unchanged) | eligible (unchanged) |
| `generated/client.py` | generated artifact (excluded) | generated artifact (excluded, unchanged) |

## Live check

The first PR2 reviewer-fix on a pricing-logic or migration-logic file
(e.g. a stated, choice-free correction to `src/**/pricing*.py` or a
data-migration script outside a migrations directory) should now succeed
where it previously refused with `"...is categorically excluded from
reviewer fixes (pricing/economics)..."`, and should produce the normal
`ACCEPT_WITH_REVIEWER_FIX` receipt (durable `reviewer_fixes` row in
`recorded` state, manifest written under the project's manifest root) —
watch for that receipt on the next such candidate as confirmation this
lands correctly against live state.
