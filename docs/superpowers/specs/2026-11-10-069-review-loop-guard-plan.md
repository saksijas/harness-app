# 069 Review loop guard Implementation Plan

**Goal:** Core declines a re-review's non-blocking findings on code unchanged since the first reviewed head (F1), records each decline, and lists it on the task card with Reopen. Behind `review.loop_guard` (off).

**Spec:** `docs/superpowers/specs/2026-11-10-069-review-loop-guard-design.md`

## Global constraints

- Default off: with it off nothing is recorded or changed.
- Never declined: Critical, the protected classes, no path, repeats, changed code, a changed caller.
- No migration, no model call. Fence shared-file edits with `# 069 Task <n>`.

## Tasks

### Task 1: E2E first (`tests/e2e/test_069_review_loop_guard.py`)

Ways it can fail, written before the code:
1. a finding on unchanged code reaches the builder (notebook summary, 055) on a re-review;
2. a Critical, a protected-class, a repeat, a changed-line or a changed-caller finding is declined;
3. the first review is judged (no F1 yet), or a review at F1 itself;
4. a decline leaves no event, or its line is not in the verdict's transaction;
5. the card does not list it, or renders it as HTML;
6. Reopen writes on a refusal (unknown id, twice), or does not wake the orchestrator;
7. with the setting off anything changes.

Scenarios (ComposeWorld, artifact `069_review_loop_guard`): a first review then a re-review with one finding per rule; the card and Reopen; off = today.

### Task 2: `compose/review_guard.py` and the setting

`config.ReviewSettings.loop_guard`; diff parse, `judge`, `record_tx`, `declines`, `reopen`. `review_gh.flow.reviewed_head` shared with `_post`.

### Task 3: the hooks

`agents.ComposeAgentHandler.handle_tool` and `review_pipeline.on_review_idle` (plus `review_pipeline.summary_of`).

### Task 4: card and Reopen

`web/cards.py` (`declines`), `web/review_guard_api.py` (Reopen), `web/api.py` registration; `openapi.json`, `schema.d.ts`; `TaskCard.tsx` with a vitest.

### Task 5: docs

HOW-IT-WORKS 5r paragraph, `switchboard/README.md`, config example, followups README status.

## Tests to run

`uv run sb-test touched` (the touched tier: the new E2E, the card's vitest, ruff, tsc).
