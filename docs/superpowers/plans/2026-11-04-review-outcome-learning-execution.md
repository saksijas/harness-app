# Review-outcome learning: execution record

Spec: `docs/superpowers/specs/2026-11-04-review-outcome-learning-design.md`.
Plan: `docs/superpowers/plans/2026-11-04-review-outcome-learning.md`.
Branch `revlearn/s1`, stacked on `graph042/s1` (#179 → #178 → #175).
Run natively (one session, task by task, TDD), 2026-11-04.

| Task | Commit | Tests (own) | Fix rounds |
|---|---|---|---|
| Spec and plan | f7e556fb | - | 0 |
| 1 Outcomes, migration 42 (`review_gh/learn.py`) | 88cb786c | `test_review_learn.py` 23 | 0 (ruff: unused unpack) |
| 2 Wired in (flow end, merge), nightly metrics | fe0cd5a1 | `test_review_learn_metrics.py` 3 | 0 |
| 3 Weekly brief: CLI, API, Home card | 607a95c9 | `test_review_brief.py` 5, `ReviewLearningCard.test.tsx` 2 | 1 (CLI test lacked `--config`) |
| 4 E2E world, README, HOW-IT-WORKS 5p | 213fb951 | `e2e/test_review_learning_world.py` 2 | 1 (the world's fake runtime has no Codex account: world on Claude) |
| Docs pins | 0021c94f | `test_docs_*` | 1 (schema 42, CLI reference, plans index) |

## Verification

- Own and neighbouring suites by name: review learning (unit, metrics, brief,
  E2E), 055 (`test_review_gh_*`, `e2e/test_review_conversation_world`), 029
  (`test_029_*`, `e2e/test_029_admission_check`), 054 (`test_scorecard*`,
  `test_protocol*`, `test_crew_jobs`, `e2e/test_protocol_world`), 056
  (`test_spend*`, `test_057_spend`, `e2e/test_spend_world`), crew adapter
  (`test_crew_*`, `e2e/test_crew_world`), 038 E2E, `test_openapi`,
  `test_migrations`, PR watcher (`e2e/test_p2_poller`, `test_p2_merge_next`,
  `test_pr_watcher_audit`): 290 + 5 + 19 + 14 passed.
- `test_docs_*`: 103 passed, 1 failed:
  `test_docs_m4r::test_the_commented_examples_load_with_the_documented_defaults`
  fails the same way on the base `graph042/s1` (not this branch).
- web-ui: `tsc --noEmit` clean; vitest `ReviewLearningCard`, `Home` 15 passed.
- ruff check on the changed files: clean. No full suite, no CI (as asked).

## Defaults chosen (spec decisions)

- D1: an approve that sweeps an unanswered finding counts `withdrawn`;
  withdrawn beats late; `resolution` keeps the underlying outcome.
- D2: late is file level, from local `git diff --name-only` (no GitHub call);
  git failing is `unknown`, never late. Operator findings count toward misses.
- D3: recorded at approved / capped / flagged approve, and again at merge.
- D6: per UTC day of recording; rates left out with nothing to divide.
- D7: the brief is an artifact (CLI, API, Home card, `--out` to a path the
  operator chooses), not a Core PR.

## Not live-checked

- A real merge on GitHub reaching `on_merged` through the PR watcher (the E2E
  world calls `flow.on_merged` directly; the poller's hook is covered only by
  its neighbouring suites passing).
- A real Codex reviewer: per-runtime splits are unit-tested; the E2E world
  runs on the fake Claude runtime.
- crew's real `metric put --batch` (the fake crew only).
- The Home card in a browser (vitest only).
