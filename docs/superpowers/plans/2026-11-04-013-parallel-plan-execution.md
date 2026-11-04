# 013 Parallel plan execution: implementation plan

> For agentic workers: build task by task, TDD (the test first, watch it fail, then the code). Light checks only: each task's own tests, the neighbouring suites named in the task, ruff. No full suite, no CI.

**Spec:** [2026-11-04-013-parallel-plan-execution-design.md](../specs/2026-11-04-013-parallel-plan-execution-design.md). **Branch:** `parallel013/s1` on `revlearn/s1` (#180). **Migration:** 43.

**Goal:** an approved composed plan with a `switchboard-tasks` block runs its tasks in parallel under Core: ready tasks start at once within `compose.max_parallel_builders`, capacity and crew's gate; a built task is pushed and opened as a stacked PR; approval starts its dependents; a squash merge restacks unpushed dependents with `--onto`; the orchestrator is woken only for failures, questions and the end.

**Architecture:** two new modules. `compose/plan_graph.py` is pure parsing and validation plus the `plan_tasks` rows (readers and `_tx` writers). `compose/plan_run.py` is the runner: bound per Core (`bind`, as `review_gh.flow`), called from the approval, the agent handler, the PR watcher and the daemon tick; each entry point never raises.

## Task 1: the plan block and its rows

Files: `compose/plan_graph.py` (new), `core/migrations.py` (43: `plan_tasks`), `compose/approval.py` (`record_plan_tx` records the rows), `compose/tools.py` (a malformed block refuses `request_plan_approval`), `config.py` (`compose.max_parallel_builders`), `core/knobs.py` (the knob). Tests: `tests/test_013_plan_graph.py`.

- `parse(text) -> list[Spec]`: one ```` ```switchboard-tasks ```` block, YAML list; ValueError with a plain reason for every rule in spec D1 and D2.
- `ready(rows)`: pending rows whose dependencies are all approved or merged; `base_of(spec, specs)`: the dependency with all others below it.
- `record_tx(core, task_id, specs, plan_commit)`: replace the task's rows; ValueError when any row is past `pending`.
- Neighbours: `test_compose_questions`, `test_knobs`, `test_migrations`.

## Task 2: the runner starts ready tasks, quietly

Files: `compose/plan_run.py` (new), `compose/kind.py` and `compose/approval.py` (approval kicks), `compose/wakes.py` (`met` and the approval line leave plan agents out; `answered` kicks), `compose/caps.py` (`_end_tx`: no wait, no idle while the plan runs), `compose/agents.py` (`on_idle`, `_end`: plan agents go to the runner, not the wait), `app.py` (bind, tick). Tests: `tests/test_013_plan_run.py`.

- `pump(task_id)`: room = min(cap − building, free slots), 0 without a Claude account or with crew's refusal; spawn each ready task (oldest key order) with `checkout_ref` = plan commit or the dependency's tip; one notebook line per new blocked reason.
- Neighbours: `test_compose_caps`, `test_compose_wake_classes`, `test_capacity`, `test_crew_link`.

## Task 3: built, approved, merged

Files: `compose/plan_run.py`, `compose/publish.py` (`_base_of` tree mode for plan heads), `compose/approval.py` (the landed plan check), `prwatch/poller.py` (approval and merge hooks), `prwatch/restack.py` (every PR on the merged head), `compose/finish.py` (a merged plan PR is not re-verified). Tests: `tests/test_013_plan_run.py`, `tests/test_013_restack.py` (git only).

- `on_built(agent)`: restack first when the base merged by squash; push to `sb/<task>-<key>`; open the PR on its base; watch it. Any refusal: `failed` and one `compose.plan_task_failed` wake.
- `on_approved(url)`, `on_merged(url, pr)`: state, then `pump`; the last one wakes `compose.plan_done` with the PR urls in stack order.
- `restack_onto(repo, worktree, new_base, old_base)`: `rebase --onto`, abort on conflict.
- Neighbours: `test_compose_pr_stack`, `test_compose_publish_gate`, e2e `test_compose_stacked_prs`.

## Task 4: shown on the task page and the agent page

Files: `web/models.py` (`PlanGraphOut`), `web/` route `GET /api/tasks/{id}/plan-tasks`, `web-ui/openapi.json` and `schema.d.ts` (regenerated), `web-ui/src/api/plan.ts`, `web-ui/src/components/PlanGraph.tsx`, `TaskDetail.tsx`, `AgentView.tsx`. Tests: `tests/test_013_plan_api.py`, `PlanGraph.test.tsx`.

## Task 5: measured

Files: `core/plan_stats.py` (new: wall, serial, tokens per merged PR), `core/spend.py` (`summary` gains `plans`), `core/scorecard.py` (three fields and metrics), `web/models.py` (Spend's plans). Tests: `tests/test_013_plan_stats.py`; neighbours `test_spend`, `test_spend_api`, `test_scorecard`.

## Task 6: the E2E world

`tests/e2e/test_013_parallel_plan.py`: a plan of 4 (B and C on A, D on B). A runs alone; approve A: B and C start within the cap of 2; A squash-merges: B and C are restacked when built; approve B: D starts; no capacity: nothing starts and one status line; no per-task orchestrator wakes; the end wakes once with every PR.

## Task 7: the orchestrator's rules and the docs

`compose/prompt.py` (one rule: the `switchboard-tasks` block), HOW-IT-WORKS, the plans README (migration 43), the README's composed-task section, the execution record.
