# Review-outcome learning Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Record an outcome per 055 review finding (fixed / withdrawn / stood / late), send review metrics in 054's nightly crew batch, and give the operator a weekly brief (CLI, API, Home card). Nothing edits review instructions.

**Architecture:** One read-and-record module `review_gh/learn.py` (outcomes, conversations, metrics) on two new tables (migration 42), called by 055's flow when a conversation ends and by the PR watcher on merge; `review_gh/brief.py` builds the weekly brief from those rows for `review_cli.py`, `web/review_learning_api.py` and a Home card.

**Tech Stack:** Python 3.12, sqlite, FastAPI, pytest; React + TanStack Query (web-ui).

**Spec:** `docs/superpowers/specs/2026-11-04-review-outcome-learning-design.md`

## Global Constraints

- Migration version 42 (041 is #179's).
- Metric names through `scorecard.metric_name`, prefix `review.`.
- Only `review_outcomes` and `review_conversations` are written; never a prompt, persona, checklist or protocol file.
- Recording never raises into the review flow or the PR watcher (log and go on).
- No GitHub call for late detection: local `git diff --name-only` only.

## Review Focus

1. A finding answered `disagree`, followed up, then fixed with a `delta`: must be `fixed`, not `withdrawn` (last answer wins) — Task 1 test.
2. A git diff that fails (SHA not local): finding not late, `late_basis='unknown'` — Task 1 test.
3. A conversation recorded at approve and again at merge: one row per finding, `ended='merged'`, no duplicates — Task 2 test.
4. A day with no findings: no rate metrics sent (no division by zero) — Task 2 test.
5. An approve that sweeps an unanswered finding: `withdrawn` — Task 1 test.

---

### Task 1: Outcomes recorded (migration 42, `review_gh/learn.py`)

**Files:**
- Modify: `switchboard/src/switchboard/core/migrations.py` (append version 42)
- Create: `switchboard/src/switchboard/review_gh/learn.py`
- Test: `switchboard/tests/test_review_learn.py`

**Interfaces:**
- Produces: `file_kind(path: str | None) -> str`; `classify(f: Finding, late: bool) -> tuple[str, str]` (outcome, resolution); `async record(core, config, slug: str, number: int, ended: str, *, git=None) -> int` (rows written; `git(repo_path, a, b) -> set[str] | None`, default local `git diff --name-only`); tables `review_outcomes(slug, number, n, task_id, outcome, resolution, late, late_basis, severity, file_kind, source, path, text, round, reviewer_agent, reviewer_runtime, reviewer_account, fallback, ended, pr_url, recorded_at, PK(slug,number,n))` and `review_conversations(slug, number, task_id, rounds, ended, reviewer_runtime, review_tokens, merged, pr_url, recorded_at, PK(slug,number))`.

- [ ] Step 1: tests: `file_kind` table per spec D5; `classify` for delta→fixed, disagree→withdrawn, accepted unanswered→withdrawn, open→stood, late+fixed→late/fixed, late+withdrawn→withdrawn; `record` on a Core with seeded rounds/findings/agents and a fake `git` returns the right outcome per finding, `late_basis='unknown'` when `git` returns None, runtime/account/fallback from the round's reviewer.
- [ ] Step 2: run, see them fail.
- [ ] Step 3: migration 42 and `learn.py`. Review tokens = `spend.task_rows(core, review agent ids).tokens` summed.
- [ ] Step 4: run `uv run pytest tests/test_review_learn.py tests/test_migrations*.py -q`, pass.
- [ ] Step 5: commit.

### Task 2: Wired in, and the nightly metrics

**Files:**
- Modify: `review_gh/flow.py` (`_post`: after the round row, when state is `approved`, `capped`, or flagged `done`, `await learn.record(..., ended)`), `prwatch/poller.py` (`_ended`, merged: `await learn.record(..., "merged")`, guarded), `review_gh/learn.py` (`metrics(core, day) -> dict[str, float]`), `jobs/crew_jobs.py` (`sent |= learn.metrics(core, day)`)
- Test: `tests/test_review_learn_metrics.py`

**Interfaces:**
- Produces: `metrics(core, day: date) -> dict[str, float]` with names per spec D6.

- [ ] Step 1: tests: seeded rows recorded on a day → `review.findings`, `fp_rate`, `miss_rate`, `rounds_per_pr`, `tokens_per_merged_pr`, and `.claude`/`.codex` variants; admission events → `review.admission.bounced.review`, `.review.codex`, `review.admission.outcome.review.flagged`; empty day → no rate keys; re-record at merge keeps one row per finding; `report_scorecard` with the fake crew carries `switchboard.review.fp_rate`.
- [ ] Step 2–4: fail, implement, pass (`tests/test_review_learn_metrics.py tests/test_crew_jobs.py tests/test_review_gh_flow.py`).
- [ ] Step 5: commit.

### Task 3: The weekly brief (CLI, API, Home card)

**Files:**
- Create: `review_gh/brief.py`, `review_cli.py`, `web/review_learning_api.py`, `web-ui/src/api/reviewLearning.ts`, `web-ui/src/components/ReviewLearningCard.tsx` (+ test)
- Modify: `cli.py`, `web/api.py`, `web-ui/src/pages/Home.tsx`, `web-ui/openapi.json`, `web-ui/src/api/schema.d.ts`
- Test: `tests/test_review_brief.py`

**Interfaces:**
- Produces: `week_bounds(week: str | None, now) -> tuple[str, datetime, datetime]` (`YYYY-Www`); `build(core, week: str | None = None) -> dict` (`week`, `counts`, `runtimes: {rt: {findings, fp_rate, miss_rate, rounds_per_pr, tokens_per_merged_pr}}`, `withdrawn: [pattern]`, `late: [pattern]`, pattern = `{pattern, count, examples: [{pr_url, n, text}]}`); `markdown(brief) -> str`; `switchboard review learn [--week] [--json] [--out]`; `GET /api/review/learning?week=` → `ReviewLearningOut`.

- [ ] Step 1: tests: brief groups withdrawn/late by "severity on file_kind", top 5, 3 examples with PR links; markdown has the "Instruction changes come only as crew rule proposals you approve." line; `--out` writes the file; bad `--week` exits 2; API returns the brief.
- [ ] Step 2–4: fail, implement, pass; regenerate openapi.json and schema.d.ts; vitest for the card.
- [ ] Step 5: commit.

### Task 4: E2E world and docs

**Files:**
- Create: `tests/e2e/test_review_learning_world.py`
- Modify: `switchboard/README.md`, `switchboard/HOW-IT-WORKS.md`, `switchboard/config.example` (none needed)

- [ ] Step 1: world on 055's harness: round 1 two findings (#1 on `app/login.py`, #2 on `app/util.py`); builder: delta #1 (touches login.py only), disagree #2; recheck accepts both; round 2 raises #3 on `app/util.py` (unchanged) → builder delta → approve. Assert #1 fixed, #2 withdrawn, #3 late; metrics fp_rate 1/3, miss_rate 1/3, rounds_per_pr 3; `report_scorecard` → fake crew holds them; brief lists #2 and #3 with the PR link; rule files byte-identical, no `protocol_reviews` rows.
- [ ] Step 2: run with neighbours (055, 029, 054, 056, crew adapter) and ruff.
- [ ] Step 3: README + HOW-IT-WORKS section; commit.
