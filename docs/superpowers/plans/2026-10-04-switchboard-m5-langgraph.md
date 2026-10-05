# Switchboard M5 (LangGraph Workflow Execution) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Tasks in the same wave run in parallel (one subagent each, separate worktrees off the M5 integration branch); read "Dependency graph and waves" and "Shared files" before dispatching.

**Goal:** Delivery (M4, with M4L's Linear intake) and stack-review (M4b) workflows can run on LangGraph inside the existing daemon, with the SQLite checkpointer in its own file, while Core stays authoritative: graph nodes call the same M4 performers, wait on Core-recorded outcomes through one interrupt node bridged to the durable questions, and a restart at any point (after dispatch, after push, after PR, after an answer, before the checkpoint) causes no duplicate run, push, PR or notice. The executor and graph version are fixed per workflow at admission; Python stays the default; LangGraph is used for new admissions only when the operator chooses it and the startup acceptance checks pass.

**Architecture:** `DeliveryEngine` (M4 Task 11a) keeps the `WorkflowGuard`, answers, failure questions, recovery and every performer; the body of `advance` moves behind a per-workflow `WorkflowExecutor` (`workflow/executors.py`): `PythonExecutor` is M4's loop moved verbatim, `LangGraphExecutor` (`workflow/graph/executor.py`) runs a compiled `StateGraph` whose nodes are the recipe's phases (`deliver/1`, `review_stack/1` in `workflow/graph/spec.py`), each executing at most one Core action through `engine.perform(view, engine.decide_for(view))`, routed after every node by Core's rows (`load_view` + `decide_for`), with the recipe's edges as a divergence alarm. Every wait goes to `await_outcome`, which calls `interrupt()` with an ids-only payload; a kick resumes the thread only when Core's wait key changed. Checkpoints live in `<state dir>/graph-checkpoints.sqlite` (`AsyncSqliteSaver`, strict msgpack serializer, `durability="sync"`), never authoritative: M4's operation identities (step rows, `runs.step_id`, `candidates.step_id`, validation attempts, publication `op_key`s, `deliver_tx`'s notice row) make every replayed node a no-op or an adoption. A Core table `graph_threads` maps workflows to threads and records the position for the API, dashboard and doctor. Startup acceptance (imports, exact pins, licences, tracing off, checkpoint integrity, an interrupt/resume self-test) gates LangGraph; `switchboard backup` copies both SQLite files with the online backup API.

**Tech Stack:** Python 3.13, asyncio, sqlite3, `langgraph==1.0.10` (MIT), `langgraph-checkpoint==4.0.1` (MIT), `langgraph-checkpoint-sqlite` (MIT, newest 3.x compatible with checkpoint 4.0.1; pinned exactly by Task 1), `aiosqlite` (transitive), FastAPI (async routes), pydantic v2, React + TypeScript + Vite + TanStack Query + openapi-typescript, vitest, Playwright, pytest.

**Spec:** `docs/superpowers/specs/2026-10-04-switchboard-m5-langgraph-design.md` (decisions E1-E24 under "Decisions made unattended — review"). Builds on the M4 plan `docs/superpowers/plans/2026-10-04-switchboard-m4-delivery.md`, the M4L plan (branch `switchboard-m4l-plan`, `docs/superpowers/plans/2026-10-04-switchboard-m4l-linear-intake.md`) and the M4b plan `docs/superpowers/plans/2026-10-04-switchboard-m4b-stack-review.md`.

**Code on disk this plan was written against:** branch `switchboard-m5-plan` off `switchboard-m4b-plan` (`d5d77f5`, docs only), and the M4 build branch `switchboard-m4` at `ceeab3d` (M4 wave 1 merged: `workflow/records.py`, `workflow/transitions.py`, `workflow/outputs.py`, `workflow/gitops.py`, `workflow/validation.py`, `workflow/body.py`, `workflow/github_pr.py`, `workflow/prompting.py`, `workflow/questions.py`, `core/runs.py` with `WorkflowGuard`/`start_step`, `core/migrations.py` with version 4, `config.py` with `DeliverySettings`). The M4 engine (`workflow/engine.py`, Task 11a), `agent_steps.py` (11b), `intake.py` (12), `core_steps.py` (14), `publication.py` (15), the API (17) and the E2E harness (18) are referenced by the names the M4 plan gives them; M4L's and M4b's code by their plans' names (`kinds.kind_for`, `StackKind`, `StackWorld`, `stack.intake.start_stack_review`, the M4L `World` subclass). **M5 is executed only after M4, M4L and M4b are merged. Where the merged code names or shapes something differently from this plan, the code wins**: keep the intent, adapt the call, and record each adaptation in the M5 execution record. `path:line` references are given only for files that exist on `switchboard-m4` today; everything else is referenced by function name.

## Global Constraints

- **Never delete anything**: files, tables, columns, rows, branches, worktrees, checkpoints, checkpoint files, backups, scratch dirs, settings, events. A graph thread that cannot be read is superseded by a new generation (`wf_…:g2`); its rows stay. A checkpoint file the operator replaces is moved aside (renamed with a stamp), never removed. Unused code is marked `UNUSED` and stays.
- **Additive migration**: one new entry in `core/migrations.py` whose version is one more than the last version on the base branch (expected 7: M4 4, M4L 5, M4b 6; Task 2 asserts it from `MIGRATIONS`). `store.SCHEMA` stays frozen. Pre-M5 rows read `executor = 'python'` (M4's column default) and `executor_version = NULL`.
- **Core stays authoritative.** Graph state holds ids only and is never read to decide an action: every node and the router load the view from Core (`records.load_view`) and ask `engine.decide_for(view)`. A checkpoint that is missing, older or newer than Core changes nothing that Core has recorded.
- **Core is the only writer of `switchboard.db`**, and SQLite (Core's connection) never leaves the event-loop thread (M4 rule). The checkpointer writes only its own file through its own `aiosqlite` connection. **Every graph node and the router are `async def`** (LangGraph runs sync callables in a thread pool, which would touch `core.conn` from a thread); a test enforces it. No LangGraph `RetryPolicy`, parallel branches, `Send` or subgraphs.
- **One Core action per node execution; checkpoints with `durability="sync"`.** Nodes catch `transitions.Conflict` (route again) and every other `Exception` (`engine.fail_unexpected`, which raises a failure question); only `BaseException` (shutdown cancellation, `SimulatedCrash` in tests) leaves a node unfinished.
- **Answers never travel through the graph.** Resume values are `{"cause": "kick"}`; Core validates and applies every answer (`DeliveryEngine.answer`: `questions.validate`, `answer_tx`, `apply_plan_tx`) before any kick.
- **Pinned executor.** `workflows.executor` and `executor_version` are written by `admit_tx` and never change, except the operator's one-way repair to Python (`set_executor_tx`). A workflow pinned to an unavailable executor or graph version waits with the reason; it is never run by another executor or graph version automatically.
- **MIT library only; no telemetry; no servers.** Only `langgraph`, `langgraph-checkpoint`, `langgraph-checkpoint-sqlite` are direct dependencies; `langgraph-api`, `langgraph-runtime-*`, `langgraph-cli`, `langgraph-storage` must not be installed; no `langchain*`, `langsmith` or `langgraph_sdk` import anywhere in `switchboard/`; `LANGSMITH_TRACING`/`LANGCHAIN_TRACING_V2` are forced false before the first import; all LangGraph imports are lazy and confined to `workflow/graph/`.
- **The M3/M4 security rulings must not regress**: nothing here touches runtime policy, git pinning, the check-worker, gh scoping or publication; M5 calls the M4 performers unchanged.
- **Tests (AGENTS.md):** failure modes first, failing tests before code, E2E as the main mechanism, no unit tests after code. The M5 scenario files are committed first as `xfail(strict=True)` stubs (Task 0). Fakes only at external boundaries (M4's FakeRuntime, scripted Codex app-server, fake `gh`, bare remote, check runner, clock; M4L's `FakeLinear`). Crashes are simulated in-process with `SimulatedCrash(BaseException)` hooks followed by `World.restart()`. Each M5 scenario writes a deterministic `tests/e2e/artifacts/m5_*.e2e.json`; under `SWITCHBOARD_E2E_EXECUTOR=langgraph` every M4/M4L/M4b scenario must reproduce its committed artifact byte for byte and writes a companion `artifacts/m5_graph/<name>.graph.e2e.json`. No live service in any test; the M5 harness fails a test on any non-loopback socket connection.
- **Frontend:** `web-ui/` conventions (typed `api/client.ts`, TanStack Query hooks in `api/queries.ts`, `openapi.json` + `schema.d.ts` regenerated with `uv run switchboard openapi --out web-ui/openapi.json && (cd web-ui && npm run gen:api)`, vitest + testing-library). `npm run build` and `npm test` stay green.
- **Shared-file edits are small and fenced**: `# M5 Task <n>` ... `# end M5 Task <n>` (TypeScript `// M5 Task <n>`). A task touches a shared file only where the "Shared files" table says.
- **Commit trailer** (blank line first): `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>`. Commands run from `switchboard/`: `uv run pytest -q`; `uv run ruff check . && uv run ruff format --check .`; frontend from `switchboard/web-ui/`: `npm test && npm run build`.

## Review Focus

1. **A duplicate effect after a restart.** A second run for one step, a second candidate, a second push or PR, a second "PR opened" notice, a second Linear write-back or a second build run after an answer, caused by a node replayed from an older checkpoint. Expected: every replayed node re-decides from Core and either does nothing or adopts the identity M4 persisted before dispatch (spec §4.2); the crash points R1-R9 each have an E2E world. Pinned in Tasks 3, 7 and 8; exercised by Task 13.
2. **The graph acting on its own state.** A node or the router reading `GraphState` to choose an action, an answer reaching a node through `Command(resume=…)`, a stale or refused answer resuming the graph, a forged resume opening a step, a checkpoint newer than Core driving anything. Expected: ids-only state, Core-read routing, resume only on a changed wait key, divergence recorded and Core followed. Pinned in Tasks 7 and 8; exercised by Tasks 14 and 15.
3. **Executor pinning.** A Python workflow touched by the graph executor, a LangGraph workflow silently run by Python, a workflow moved to another graph version after an upgrade, admission choosing LangGraph when acceptance failed, or refusing a delivery because LangGraph is unavailable. Expected: the choice in `admit_tx`'s compare-and-set with its reason, `ExecutorNotBuilt`/`ExecutorUnavailable` as waiting reasons, the one-way repair. Pinned in Tasks 2, 3 and 8; exercised by Task 14.
4. **Concurrency and threads.** Two invocations of one thread, a sync node touching `core.conn` from a worker thread, the checkpointer's writes blocking Core or the reverse, a capacity wait writing a checkpoint every tick. Expected: the per-workflow lock around `executor.run`, `async def` everywhere (tested), separate files and connections, the same-wait no-op and the capacity pre-check. Pinned in Tasks 4, 7 and 8; exercised by Task 14.
5. **Dependencies and data at rest.** An Elastic-licensed or server distribution installed, LangSmith tracing or keys present, a pickle in a checkpoint, a checkpoint file readable by workers, a backup taken with `cp` of a WAL database, a backup containing the gh token. Expected: the licence guard and forbidden list, tracing forced off and checked, the strict serializer, 0600 files in the 0700 state dir, the online backup API, the gh dir and accounts excluded. Pinned in Tasks 1, 4, 5 and 6; exercised by Task 15.
6. **M4/M4L/M4b regressions.** Moving `advance`'s loop changing a Python workflow's behaviour; the kind seam bypassed under LangGraph; an artifact that differs between executors. Expected: `PythonExecutor.run` is M4's loop moved verbatim, every M4/M4L/M4b artifact unchanged after Task 3 and byte-identical under LangGraph after Task 12.

---

## File Structure

Create (backend, under `switchboard/src/switchboard/`):
- `workflow/executors.py` - `WorkflowExecutor` protocol, `EXECUTORS` (lazy), `ExecutorNotBuilt`, `ExecutorUnavailable`, `PythonExecutor`, `ExecutorChoice`, `choose_for_admission`.
- `workflow/graph/__init__.py` - package marker (empty; importing it imports no LangGraph module).
- `workflow/graph/deps.py` - `PINS`, `FORBIDDEN_DISTS`, `LICENCE_ALLOW`, `force_tracing_off`, `tracing_problems`, `installed_problems`, `require_langgraph`.
- `workflow/graph/checkpoints.py` - `strict_serde`, `checkpoint_path`, `CheckpointStore` (`open`, `close`, `saver`, `quick_check`, `size`, `backup_to`), `CheckpointProblem`.
- `workflow/graph/acceptance.py` - `Check`, `Acceptance`, `run_acceptance`, `selftest`, `doctor_checks`.
- `workflow/graph/spec.py` - `GraphSpec`, `edges_from_recipe`, `DELIVER_V1`, `STACK_V1`, `GRAPHS`, `CURRENT`, `node_for`, `TERMINAL_STATUSES`.
- `workflow/graph/state.py` - `GraphState`, `check_primitive`, `initial_state`, `refs`, `wait_key`, `wait_payload`, `position_from`.
- `workflow/graph/build.py` - `compile_graph(spec, engine, saver)` with the phase nodes, `await_outcome`, the router and the divergence alarm.
- `workflow/graph/executor.py` - `LangGraphExecutor` (`start`, `stop`, `run`, `describe`, `history`, `capacity_blocked`), `RECURSION_LIMIT`.
- `workflow/graph/observe.py` - `executor_out(engine, wf)`, `graph_out(engine, wf_id)`, `executor_status(engine)`.
- `backup_cli.py` - `switchboard backup` (`add_parsers`, `take_backup`, `Manifest`).
- `workflow_cli.py` - `switchboard workflow executor <wf_id> python` (`add_parsers`).
- `web/executor_api.py` - `executor_router(engine) -> APIRouter` (`GET /api/executor`, `GET /api/workflows/{id}/graph`).

Modify (backend; every edit fenced): `pyproject.toml` + `uv.lock` (T1), `core/migrations.py` (T2), `config.py` (`DeliverySettings.executor`, `.graph_checkpoints`; T2), `workflow/records.py` (`Workflow.executor_version`, `GraphThread`, readers; T2), `workflow/transitions.py` (`admit_tx(executor=, executor_version=)`, `set_executor_tx`, graph thread writers; T2), `workflow/engine.py` (`decide_for`, `perform`, `fail_unexpected`, `executor_for`, `advance` delegation, `start_waiting_step` pre-check hook, `recover`/`stop` executor lifecycle; T3, T8), `workflow/intake.py` (`admit_delivery` executor choice; T3), `workflow/stack/intake.py` (`start_stack_review`/`rerun_stack_review` executor choice; T3), `app.py` (executor lifecycle in the lifespan; `build()` keyword `saver_factory`; T8), `doctor.py` (graph checks; T5), `cli.py` (two `add_parsers` calls; T6, T8), `web/models.py` (`ExecutorOut`, `DeliveryOut.executor`, graph models; T9), `web/workflow_api.py` (fill `DeliveryOut.executor`; T9), `web/api.py` (include `executor_router`; T9), the M4b stack-review read model (`web/stack_api.py` `review_out`: `executor`; T9).

Create (frontend, under `switchboard/web-ui/src/`): `components/ExecutorChip.tsx`, `components/GraphPanel.tsx`, `components/ExecutorSettings.tsx` and their tests; `web-ui/e2e/m5.spec.ts`, `web-ui/playwright.m5.config.ts`. Modify: `api/types.ts`, `api/queries.ts`, `api/schema.d.ts` + `openapi.json` (regenerated), `pages/TaskDetail.tsx` (chip + panel), `pages/StackReviewPage.tsx` (chip), `pages/Settings.tsx` (executor section), `package.json` (one script).

Create (tests, under `switchboard/tests/`): `test_dependency_licences.py`, `test_langgraph_contract.py`, `test_migration_m5.py`, `test_executors.py`, `test_graph_checkpoints.py`, `test_graph_acceptance.py`, `test_backup_cli.py`, `test_graph_spec.py`, `test_graph_build.py`, `test_graph_executor.py`, `test_workflow_cli.py`, `test_api_executor.py`, `test_docs_m5.py`, `fakes/crash.py` (`SimulatedCrash`, `CrashingSaver`, `crash_once`); `e2e/m5_harness.py` (the M5 additions to `World`: executor, crash hooks, socket guard, companion artifacts), `e2e/test_m5_parity_smoke.py`, `e2e/test_m5_restart_points.py`, `e2e/test_m5_executor_pinning.py`, `e2e/test_m5_questions.py`, `e2e/test_m5_checkpoints.py`, `e2e/test_m5_capacity.py`, `e2e/test_m5_stack_graph.py`, `e2e/m5_server.py`, their `artifacts/m5_*.e2e.json` and `artifacts/m5_graph/*.graph.e2e.json`; `live/test_m5_live.py` (opt-in). Modify: `tests/e2e/m4_harness.py` (fenced: `World(executor=…)`, the env default, `write_artifact`'s executor rule, the companion writer hook), `tests/test_doctor.py`.

Docs: `docs/superpowers/specs/2026-10-01-switchboard-roadmap.md` (M5 as built), `docs/superpowers/plans/README.md`, `docs/superpowers/plans/2026-10-04-switchboard-m5-langgraph-execution.md`, `switchboard/README.md` (Workflow executor), `switchboard/deploy/README.md` (dependencies, offline install, backup and recovery, upgrade order, doctor lines), `switchboard/config.example/switchboard.yaml` (`delivery.executor`, `delivery.graph_checkpoints`).

## Task index

- Task 0: M5 E2E scenario stubs (`xfail`) (wave 0)
- Task 1: Dependencies, pins, licence guard and the LangGraph contract (wave 0)
- Task 2: Migration, configuration, records and transitions (wave 0)
- Task 3: The executor seam: `PythonExecutor`, `decide_for`/`perform`, admission choice (wave 1)
- Task 4: The checkpoint store: separate file, strict serializer, integrity, online backup (wave 1)
- Task 5: Startup acceptance checks and doctor lines (wave 2)
- Task 6: `switchboard backup` (wave 2)
- Task 7: Graph specs, state and the compiled graphs (wave 2)
- Task 8: `LangGraphExecutor`, app wiring, the capacity pre-check and the repair command (wave 3)
- Task 9: API: executor read models and the graph endpoint (wave 4)
- Task 10: M5 E2E harness: executor switch, crash hooks, socket guard, companion artifacts (wave 4)
- Task 11: Dashboard: executor chip, graph panel, settings (wave 5)
- Task 12: E2E parity: M4, M4L and M4b scenarios under LangGraph (wave 5)
- Task 13: E2E restart points R1-R9 (wave 5)
- Task 14: E2E executor pinning, question bridge and capacity (wave 5)
- Task 15: E2E checkpoints, backup/restore and the stack-review graph (wave 5)
- Task 16: Browser flow: the graph on the task page (wave 6)
- Task 17: Docs, config example, roadmap and execution record (wave 6, last)

## Dependency graph and waves

```text
wave 0   T0 (stubs)      T1 (deps)      T2 (migration, records, transitions)
                           │   │          │
wave 1               T4 ◄─ T1 T2          T3 ◄─ T2
                       │                    │
wave 2   T5 ◄─ T1 T4     T6 ◄─ T2 T4        T7 ◄─ T1 T3 T4
            │                                │
wave 3   T8 ◄─ T3 T5 T7  (executor, app wiring, pre-check, repair CLI)
            │
wave 4   T9 ◄─ T8        T10 ◄─ T0 T8
            │              │
wave 5   T11 ◄─ T9       T12 T13 ◄─ T10        T14 ◄─ T9 T10      T15 ◄─ T6 T10
            │
wave 6   T16 ◄─ T10 T11 (and the wave 5 E2E green)
         T17 ◄─ everything (last)
```

| wave | tasks (parallel) | merge order inside the wave | gate before the next wave |
|---|---|---|---|
| 0 | T0, T1, T2 | T0 first (stubs before code), then T1, T2 | `uv run pytest -q` green (stubs `xfail`); every `m4_*`/`m4l_*`/`m4b_*` artifact unchanged |
| 1 | T3, T4 | T3 then T4 | full suite green; every M4/M4L/M4b artifact unchanged (`git diff --stat tests/e2e/artifacts` empty) |
| 2 | T5, T6, T7 | T7, then T5, T6 | full suite green |
| 3 | T8 | — | full suite green; `SWITCHBOARD_E2E_EXECUTOR=langgraph uv run pytest tests/e2e/test_m4_harness_smoke.py -q` green |
| 4 | T9, T10 | T10 then T9 | full suite green; `npm test` green; OpenAPI regenerated |
| 5 | T11, T12, T13, T14, T15 | any (each E2E task owns its files; harness additions appended in fenced blocks) | every `m5_*.e2e.json` and `m5_graph/*.graph.e2e.json` committed and stable on two consecutive runs; the parity pass green; no `xfail` left in `tests/e2e/test_m5_*.py` |
| 6 | T16, then T17 | T16 then T17 | the final verification in Task 17 |

Each task's subagent works on its own branch from the merged result of the previous wave and merges back with `git merge --no-ff`; a conflict outside a fenced block means a task strayed from the table below and is fixed by the task that strayed.

## Shared files (who edits what)

Every edit in a shared file is fenced `# M5 Task <n>` / `# end M5 Task <n>`.

| file | Task (wave): region |
|---|---|
| `pyproject.toml`, `uv.lock` | T1 (0): three dependencies |
| `core/migrations.py` | T2 (0): appends the M5 version |
| `config.py` | T2 (0): two `DeliverySettings` fields and a validator |
| `workflow/records.py` | T2 (0): `Workflow.executor_version` (defaulted last field), `GraphThread`, `graph_thread`, `accepted_output_ids` (appended) |
| `workflow/transitions.py` | T2 (0): `admit_tx` keywords; appended `set_executor_tx`, `ensure_graph_thread_tx`, `reset_graph_thread_tx`, `record_graph_position_tx`, `mark_diverged_tx` and wrappers |
| `workflow/engine.py` | T3 (1): `decide_for`, `perform`, `fail_unexpected`, `executors`, `executor_for`, `advance` delegation, `stop`; T8 (3): `start_executors`, `start_waiting_step` pre-check, `saver_factory` attribute |
| `workflow/intake.py` | T3 (1): `admit_delivery` passes `choose_for_admission(...)` to `admit_tx` |
| `workflow/stack/intake.py` | T3 (1): the same in `start_stack_review` and `rerun_stack_review` |
| `app.py` | T8 (3): `build(saver_factory=None)`; lifespan `await engine.start_executors()` before `engine.recover()`; nothing else |
| `doctor.py` | T5 (2): appends the graph checks to `run_checks` |
| `cli.py` | T6 (2): `backup_cli.add_parsers(sub)`; T8 (3): `workflow_cli.add_parsers(sub)` |
| `web/models.py` | T9 (4): `ExecutorOut`, `GraphNodeOut`, `GraphOut`, `ExecutorStatusOut`; `DeliveryOut.executor` (defaulted) |
| `web/workflow_api.py`, `web/stack_api.py`, `web/api.py` | T9 (4) only |
| `tests/e2e/m4_harness.py` | T10 (4): `World.__init__` `executor` keyword and env default, `write_artifact` executor rule and companion hook |
| `tests/e2e/m5_harness.py` | T10 (4) creates; T12-T15 (5) append helpers at the end only |
| `tests/e2e/test_m5_*.py` | T0 (0) creates each as an `xfail` stub; T12 (`parity_smoke`), T13 (`restart_points`), T14 (`executor_pinning`, `questions`, `capacity`), T15 (`checkpoints`, `stack_graph`) replace the stub bodies of their own files only |
| `tests/test_doctor.py` | T5 (2) only |
| `web-ui/src/**` | T11 (5) only; T16 (6): `e2e/m5.spec.ts`, `playwright.m5.config.ts`, `package.json` script |

---

### Task 0: M5 E2E scenario stubs (`xfail`)

**Files:**
- Create: `switchboard/tests/e2e/test_m5_parity_smoke.py`, `test_m5_restart_points.py`, `test_m5_executor_pinning.py`, `test_m5_questions.py`, `test_m5_checkpoints.py`, `test_m5_capacity.py`, `test_m5_stack_graph.py`

Written before any M5 code (AGENTS.md: E2E first; the same rule M4's plan review I15 set). Each stub carries, in this order: the module docstring with the scenario's failure modes (from spec §11 and Tasks 12-15 below); one test function per world, decorated `@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task <n>")`; a body that lists the scenario's steps as comments, one per assertion the green task makes, ending in `pytest.fail("not built yet")`; and `ARTIFACT_KEYS` naming the artifact and its top-level keys.

- [ ] **Step 1: Write the seven stubs.** Example (the others follow the same shape with the steps of Tasks 12-15):

```python
# switchboard/tests/e2e/test_m5_restart_points.py (stub; Task 13 replaces the body)
"""Restart points under LangGraph (spec §4.3, §11.2 scenario 1; B5, B9).

Failure modes: a second agent run for one step after a crash between
start_step and the step's CAS (R1); a second output or next step after a crash
between acceptance and the checkpoint (R2); a second candidate (R3); a second
push after a crash between the push and its receipt (R4); a second push or no
PR after a crash between the push receipt and the PR (R5); a second PR after a
crash between gh pr create and its receipt (R6); a second "PR opened" notice or
an open task after a crash after deliver_tx (R7); two build runs after a crash
between an applied answer and the graph's resumption (R8); a lost node write
replaying an effect (R9). Every world must end delivered with exactly one run
per step attempt, one push update, one PR and one notice."""

import pytest

ARTIFACT_KEYS = ("m5_restart_points", ("points",))
POINTS = ("R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9")


@pytest.mark.parametrize("point", POINTS)
@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 13")
def test_m5_restart_point(tmp_path, monkeypatch, point):
    # World(executor="langgraph"); arm the crash hook for `point`
    # run the delivery until the hook fires; World.restart()
    # finish the delivery (Agents act as in m4_delivery)
    # assert runs started per step attempt == 1, candidates == 1
    # assert bare-remote reflog for sb/<task> has exactly one update
    # assert fake gh PR list length == 1; "PR opened" rows == 1
    # assert graph_threads.diverged == 0; outbound connections == []
    # record the point's facts; the last point writes the artifact
    pytest.fail("not built yet")
```

- [ ] **Step 2: Run** `cd switchboard && uv run pytest tests/e2e/test_m5_*.py -q` → every test reports `xfail` (strict, so an accidental pass fails the suite).

- [ ] **Step 3: Commit**

```bash
git add switchboard/tests/e2e/test_m5_*.py
git commit -m "test(switchboard): M5 E2E scenario stubs (xfail)

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 1: Dependencies, pins, licence guard and the LangGraph contract

**Files:**
- Modify: `switchboard/pyproject.toml`, `switchboard/uv.lock`
- Create: `switchboard/src/switchboard/workflow/graph/__init__.py`, `switchboard/src/switchboard/workflow/graph/deps.py`
- Test: `switchboard/tests/test_dependency_licences.py`, `switchboard/tests/test_langgraph_contract.py`

**Interfaces:**
- Produces (`workflow/graph/deps.py`): `PINS: dict[str, str]`, `DIRECT = ("langgraph", "langgraph-checkpoint", "langgraph-checkpoint-sqlite")`, `FORBIDDEN_DISTS: tuple[str, ...]`, `FORBIDDEN_PREFIXES = ("langgraph-runtime",)`, `LICENCE_ALLOW: frozenset[str]`, `TRACING_VARS`, `KEY_VARS`, `force_tracing_off(env=os.environ) -> None`, `tracing_problems(env) -> list[str]`, `installed_problems(dists=importlib.metadata) -> list[str]` (pins, direct licences, forbidden distributions), `licence_of(dist) -> str`, `require_langgraph() -> None` (sets `LANGGRAPH_STRICT_MSGPACK=true` and tracing off, then imports the four modules M5 uses; raises `ImportError` with the module name).

This task tests a library in isolation (AGENTS.md: write down every way it can fail, then the code). The ways M5's use of LangGraph can fail, each a contract test:
1. an interrupted node is not re-run from its start on resume (M5 assumes it is, and keeps nodes side-effect free before `interrupt`);
2. `aget_state` of an interrupted thread does not expose `interrupts` with our payload, or `next` is not `("await_outcome",)`;
3. `Command(resume=…)` on a thread with no pending interrupt silently re-runs a finished node;
4. `durability="sync"` does not persist the checkpoint before the next node starts (a node that raises `BaseException` after a previous node completed loses that node's checkpoint);
5. a `BaseException` raised in a node leaves the previous checkpoint with `next` = that node (so `ainvoke(None)` replays it);
6. a sync node runs on the event loop thread (M5 assumes it would run in a worker thread and forbids sync nodes) - the test documents the actual thread;
7. the strict serializer accepts a `pickle` payload, or refuses LangGraph's own `Interrupt`/`Command` types;
8. an async conditional-edge function is not awaited on the loop thread;
9. two `ainvoke` calls on one thread interleave (M5 relies on its own lock; the test shows LangGraph does not serialise them, documenting why the lock is required);
10. importing `langgraph` sends a network request or enables tracing by default.

- [ ] **Step 1: Pin the versions.** Add to `[project] dependencies` (fenced comment `# M5 Task 1`):

```toml
  # M5 Task 1: LangGraph library execution (MIT). Exact pins: the checkpoint
  # format and the strict msgpack allowlist belong to langgraph-checkpoint.
  "langgraph==1.0.10",
  "langgraph-checkpoint==4.0.1",
  "langgraph-checkpoint-sqlite==<resolved in this step>",
  # end M5 Task 1
```

Resolve `langgraph-checkpoint-sqlite` to the newest 3.x release whose metadata accepts `langgraph-checkpoint==4.0.1` (`uv pip compile` with the two pins above, or read the candidate's `Requires-Dist`); confirm its `License-Expression`/classifier is MIT; write the exact version into `pyproject.toml` and `deps.PINS`; run `uv lock`. Record the version, the transitive set (`uv tree --package langgraph --package langgraph-checkpoint-sqlite`) and each licence in the execution record. If no 3.x release accepts checkpoint 4.0.1, step `langgraph-checkpoint` down to the newest version both `langgraph==1.0.10` and a 3.x sqlite saver accept, update `PINS`, and record why.

- [ ] **Step 2: Write the failing tests**

```python
# switchboard/tests/test_dependency_licences.py
"""Only MIT LangGraph pieces, permissive transitive licences, no servers, no
LangChain imports, no tracing (spec §6, E13)."""

import ast
import importlib.metadata as md
import re
from pathlib import Path

from switchboard.workflow.graph import deps

SRC = Path(__file__).resolve().parents[1] / "src" / "switchboard"


def _requirements(dist: str, seen: set[str]) -> None:
    name = dist.lower().replace("_", "-")
    if name in seen:
        return
    seen.add(name)
    for req in md.requires(name) or []:
        if "extra ==" in req:
            continue
        _requirements(re.split(r"[ ;<>=!~\[(]", req, maxsplit=1)[0], seen)


def test_direct_pins_are_installed_exactly():
    for name, version in deps.PINS.items():
        assert md.version(name) == version, name


def test_direct_dependencies_are_mit():
    for name in deps.DIRECT:
        assert deps.licence_of(md.distribution(name)) == "MIT", name


def test_every_runtime_dependency_has_an_allowed_licence():
    seen: set[str] = set()
    _requirements("switchboard", seen)
    bad = {}
    for name in sorted(seen - {"switchboard"}):
        lic = deps.licence_of(md.distribution(name))
        if not any(part.strip() in deps.LICENCE_ALLOW
                   for part in re.split(r"\bOR\b|/", lic)):
            bad[name] = lic
    assert bad == {}


def test_no_forbidden_distribution_is_installed():
    assert deps.installed_problems() == []
    names = {d.metadata["Name"].lower() for d in md.distributions()}
    assert not names & set(deps.FORBIDDEN_DISTS)
    assert not [n for n in names if n.startswith(deps.FORBIDDEN_PREFIXES)]


def test_no_langchain_langsmith_or_sdk_imports():
    banned = ("langchain", "langsmith", "langgraph_sdk", "langgraph_api")
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                     else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            for n in names:
                assert not n.startswith(banned), f"{path}: {n}"


def test_langgraph_is_imported_only_inside_workflow_graph():
    for path in SRC.rglob("*.py"):
        if "workflow/graph" in path.as_posix():
            continue
        text = path.read_text()
        assert "import langgraph" not in text and "from langgraph" not in text, path


def test_tracing_is_forced_off():
    env = {"LANGSMITH_TRACING": "true", "LANGCHAIN_TRACING_V2": "true"}
    deps.force_tracing_off(env)
    assert env["LANGSMITH_TRACING"] == "false" and env["LANGCHAIN_TRACING_V2"] == "false"
    assert deps.tracing_problems(env) == []
    assert deps.tracing_problems({**env, "LANGSMITH_API_KEY": "x"}) == [
        "LANGSMITH_API_KEY is set in the daemon's environment"]
```

```python
# switchboard/tests/test_langgraph_contract.py
"""The LangGraph behaviour M5 relies on (spec §2-§5), pinned against the exact
versions in deps.PINS. If an upgrade breaks one of these, M5's replay and
resume reasoning no longer holds: do not upgrade without re-running the parity
pass (Task 12)."""

import asyncio
import threading
from typing import TypedDict

import aiosqlite
import pytest

from switchboard.workflow.graph import deps

deps.require_langgraph()

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402
from langgraph.types import Command, interrupt  # noqa: E402

from switchboard.workflow.graph.checkpoints import strict_serde  # noqa: E402  (Task 4)


class S(TypedDict, total=False):
    n: int
    seen: str


class Boom(BaseException):
    pass


async def _saver(conn):
    saver = AsyncSqliteSaver(conn, serde=strict_serde())
    await saver.setup()
    return saver


async def _graph(conn, entered, *, crash_in_b=False):
    async def a(state):
        entered.append("a")
        return {"n": state.get("n", 0) + 1}

    async def b(state):
        entered.append("b")
        if crash_in_b:
            raise Boom()
        got = interrupt({"key": ["k"], "question_id": "q_1"})
        return {"seen": got["cause"]}

    g = StateGraph(S)
    g.add_node("a", a)
    g.add_node("b", b)
    g.add_edge(START, "a")
    g.add_edge("a", "b")
    g.add_edge("b", END)
    return g.compile(checkpointer=await _saver(conn))


CFG = {"configurable": {"thread_id": "t"}}


async def test_interrupt_reports_payload_and_resume_reruns_the_node_from_its_start():
    entered: list[str] = []
    async with aiosqlite.connect(":memory:") as conn:
        g = await _graph(conn, entered)
        await g.ainvoke({"n": 0}, CFG, durability="sync")
        snap = await g.aget_state(CFG)
        assert snap.next == ("b",)
        assert [i.value for i in snap.interrupts] == [{"key": ["k"], "question_id": "q_1"}]
        out = await g.ainvoke(Command(resume={"cause": "kick"}), CFG, durability="sync")
        assert out["seen"] == "kick"
        assert entered == ["a", "b", "b"]  # failure mode 1: re-run from the start
        done = await g.aget_state(CFG)
        assert done.next == () and done.interrupts == ()


async def test_a_base_exception_leaves_the_node_pending_and_none_replays_it():
    entered: list[str] = []
    async with aiosqlite.connect(":memory:") as conn:
        g = await _graph(conn, entered, crash_in_b=True)
        with pytest.raises(Boom):
            await g.ainvoke({"n": 0}, CFG, durability="sync")
        snap = await g.aget_state(CFG)
        assert snap.values["n"] == 1  # failure mode 4: a's checkpoint is durable
        assert snap.next == ("b",)  # failure mode 5
        g2 = await _graph(conn, entered)  # "after the restart": no crash
        await g2.ainvoke(None, CFG, durability="sync")
        assert entered == ["a", "b", "b"]


async def test_resume_without_a_pending_interrupt_does_not_rerun_finished_nodes():
    entered: list[str] = []
    async with aiosqlite.connect(":memory:") as conn:
        g = await _graph(conn, entered)
        await g.ainvoke({"n": 0}, CFG, durability="sync")
        await g.ainvoke(Command(resume={"cause": "kick"}), CFG, durability="sync")
        before = list(entered)
        try:  # failure mode 3: either refused or a no-op, never a re-run of a or b
            await g.ainvoke(Command(resume={"cause": "again"}), CFG, durability="sync")
        except Exception:
            pass
        assert entered == before


async def test_sync_nodes_run_off_the_loop_thread_and_async_routers_on_it():
    loop_thread = threading.get_ident()
    where: dict[str, int] = {}

    def sync_node(state):
        where["sync"] = threading.get_ident()
        return {"n": 1}

    async def route(state):
        where["route"] = threading.get_ident()
        return END

    g = StateGraph(S)
    g.add_node("s", sync_node)
    g.add_edge(START, "s")
    g.add_conditional_edges("s", route, [END])
    await g.compile().ainvoke({"n": 0})
    assert where["route"] == loop_thread  # failure mode 8
    # failure mode 6, documented: the sync node ran in a worker thread, which is
    # why M5 forbids sync nodes (they would touch Core's connection off-loop).
    assert where["sync"] != loop_thread


async def test_concurrent_invocations_of_one_thread_are_not_serialised_by_langgraph():
    gate = asyncio.Event()
    entered: list[str] = []

    async def slow(state):
        entered.append("slow")
        await gate.wait()
        return {"n": state.get("n", 0) + 1}

    g = StateGraph(S)
    g.add_node("slow", slow)
    g.add_edge(START, "slow")
    g.add_edge("slow", END)
    async with aiosqlite.connect(":memory:") as conn:
        app = g.compile(checkpointer=await _saver(conn))
        t1 = asyncio.create_task(app.ainvoke({"n": 0}, CFG, durability="sync"))
        t2 = asyncio.create_task(app.ainvoke({"n": 0}, CFG, durability="sync"))
        await asyncio.sleep(0.05)
        assert entered == ["slow", "slow"]  # failure mode 9: M5's lock is required
        gate.set()
        await asyncio.gather(t1, t2, return_exceptions=True)


def test_strict_serde_refuses_pickle_and_round_trips_langgraph_types():
    import pickle

    from langgraph.types import Interrupt

    serde = strict_serde()
    with pytest.raises(NotImplementedError):
        serde.loads_typed(("pickle", pickle.dumps(object())))  # failure mode 7
    value = {"i": Interrupt(value={"key": ["k"]}, id="x"), "c": Command(resume={"cause": "k"})}
    assert serde.loads_typed(serde.dumps_typed(value))["i"].value == {"key": ["k"]}


def test_import_enables_no_tracing(monkeypatch):
    monkeypatch.delenv("LANGSMITH_TRACING", raising=False)
    deps.require_langgraph()
    import os

    assert os.environ["LANGSMITH_TRACING"] == "false"  # failure mode 10
    assert os.environ["LANGGRAPH_STRICT_MSGPACK"] == "true"
```

(The contract test imports `strict_serde` from Task 4; until Task 4 merges, `test_langgraph_contract.py` defines a local fallback `strict_serde = lambda: JsonPlusSerializer(pickle_fallback=False, allowed_json_modules=None, allowed_msgpack_modules=None)` behind `try/except ImportError`, marked `UNUSED` once Task 4 lands.)

- [ ] **Step 3: Run to verify failure**

Run: `cd switchboard && uv run pytest tests/test_dependency_licences.py tests/test_langgraph_contract.py -q`
Expected: FAIL (`ModuleNotFoundError: switchboard.workflow.graph`).

- [ ] **Step 4: Implement `deps.py`**

```python
# switchboard/src/switchboard/workflow/graph/deps.py
"""LangGraph dependency rules (M5 spec §6). Importing this module imports no
LangGraph code; `require_langgraph()` does, lazily, after forcing tracing off
and the strict msgpack mode on."""

from __future__ import annotations

import importlib
import importlib.metadata as md
import os
from collections.abc import MutableMapping

PINS: dict[str, str] = {
    "langgraph": "1.0.10",
    "langgraph-checkpoint": "4.0.1",
    "langgraph-checkpoint-sqlite": "<the version Step 1 resolved>",
}
DIRECT = tuple(PINS)
FORBIDDEN_DISTS = ("langgraph-api", "langgraph-cli", "langgraph-storage",
                   "langgraph-runtime-inmem")
FORBIDDEN_PREFIXES = ("langgraph-runtime",)
LICENCE_ALLOW = frozenset({
    "MIT", "MIT License", "BSD", "BSD License", "BSD-2-Clause", "BSD-3-Clause",
    "Apache-2.0", "Apache Software License", "Apache License 2.0", "ISC",
    "PSF-2.0", "Python Software Foundation License", "MPL-2.0",
    "Mozilla Public License 2.0 (MPL 2.0)",
})
TRACING_VARS = ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING")
KEY_VARS = ("LANGSMITH_API_KEY", "LANGCHAIN_API_KEY", "LANGSMITH_ENDPOINT",
            "LANGCHAIN_ENDPOINT")
MODULES = ("langgraph.graph", "langgraph.types", "langgraph.checkpoint.serde.jsonplus",
           "langgraph.checkpoint.sqlite.aio")


def licence_of(dist: md.Distribution) -> str:
    meta = dist.metadata
    if expr := meta.get("License-Expression"):
        return expr.strip()
    classifiers = [c.split("::")[-1].strip() for c in meta.get_all("Classifier") or []
                   if c.startswith("License ::")]
    if classifiers:
        return " OR ".join(classifiers)
    return (meta.get("License") or "UNKNOWN").strip().splitlines()[0][:80]


def force_tracing_off(env: MutableMapping[str, str] = os.environ) -> None:
    for name in TRACING_VARS:
        env[name] = "false"
    env["LANGGRAPH_STRICT_MSGPACK"] = "true"


def tracing_problems(env: MutableMapping[str, str] = os.environ) -> list[str]:
    out = [f"{n}={env[n]} enables tracing" for n in TRACING_VARS
           if env.get(n, "false").strip().lower() not in ("", "0", "false", "no")]
    out += [f"{n} is set in the daemon's environment" for n in KEY_VARS if env.get(n)]
    return out


def installed_problems(dists=md) -> list[str]:
    out: list[str] = []
    for name, want in PINS.items():
        try:
            have = dists.version(name)
        except dists.PackageNotFoundError:
            out.append(f"{name} is not installed (want {want})")
            continue
        if have != want:
            out.append(f"{name} {have} is installed; this build pins {want}")
        elif licence_of(dists.distribution(name)) != "MIT":
            out.append(f"{name} is not MIT-licensed "
                       f"({licence_of(dists.distribution(name))})")
    for d in dists.distributions():
        n = (d.metadata["Name"] or "").lower()
        if n in FORBIDDEN_DISTS or n.startswith(FORBIDDEN_PREFIXES):
            out.append(f"{n} is installed; Switchboard runs LangGraph as a library "
                       "only (no server, no Elastic-licensed parts)")
    return out


def require_langgraph() -> None:
    force_tracing_off()
    for module in MODULES:
        try:
            importlib.import_module(module)
        except ImportError as exc:
            raise ImportError(f"{module}: {exc}") from exc
```

- [ ] **Step 5: Run tests**

Run: `cd switchboard && uv sync && uv run pytest tests/test_dependency_licences.py tests/test_langgraph_contract.py -q && uv run pytest -q`
Expected: PASS. If a contract test fails against the pinned version, do not weaken it: record the actual behaviour, adjust the spec section that relied on it (and Tasks 7-8), and say so in the execution record.

- [ ] **Step 6: Commit**

```bash
git add switchboard/pyproject.toml switchboard/uv.lock switchboard/src/switchboard/workflow/graph/__init__.py switchboard/src/switchboard/workflow/graph/deps.py switchboard/tests/test_dependency_licences.py switchboard/tests/test_langgraph_contract.py
git commit -m "feat(switchboard): M5 LangGraph dependencies, licence guard and library contract

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 2: Migration, configuration, records and transitions

**Files:**
- Modify: `switchboard/src/switchboard/core/migrations.py`, `switchboard/src/switchboard/config.py`, `switchboard/src/switchboard/workflow/records.py`, `switchboard/src/switchboard/workflow/transitions.py`
- Test: `switchboard/tests/test_migration_m5.py`

**Interfaces:**
- Consumes: `core/migrations.py` `MIGRATIONS`/`LATEST_VERSION` (`:16`, `:199`), `transitions.admit_tx` (`transitions.py:122`), `transitions._in_tx`, `_touch`, `Conflict`, `_wrap` (`:548`), `records.Workflow` (`records.py:47`), `records._decode`/`_one`, `DeliverySettings` (`config.py:140`).
- Produces:
  - migration entry (version `MIGRATIONS[-1][0] + 1` at the time of writing; Task 2's test asserts the number equals the previous last + 1);
  - `DeliverySettings.executor: Literal["python", "langgraph"] = "python"`, `DeliverySettings.graph_checkpoints: Path | None = None` (absolute when set);
  - `records.Workflow.executor_version: str | None = None` (last field, defaulted: `from_row` splats every column), `records.GraphThread` (`workflow_id, thread_id, graph, generation, position, invocations, diverged, created_at, updated_at`), `records.graph_thread(core, wf_id) -> GraphThread | None`, `records.accepted_output_ids(core, wf_id) -> dict[str, str]` (latest accepted output id per `kind`, plus `"approved_plan"` from the workflow);
  - `transitions.admit_tx(..., executor: str = "python", executor_version: str | None = None, executor_reason: str = "default")`, `set_executor_tx(core, wf_id, *, to, by) -> None`, `ensure_graph_thread_tx(core, wf_id, *, graph) -> GraphThread`, `reset_graph_thread_tx(core, wf_id, *, error) -> GraphThread`, `record_graph_position_tx(core, wf_id, position: dict) -> None`, `mark_diverged_tx(core, wf_id, *, src, dst, step_id, action) -> None`, and one-transaction wrappers through `_wrap` (`set_executor`, `ensure_graph_thread`, `reset_graph_thread`, `record_graph_position`, `mark_diverged`).

Failure modes to pin: (1) a pre-M5 database migrates with every workflow `executor = 'python'`, `executor_version = NULL`, and `Workflow.from_row` reads both old and new rows; (2) `admit_tx` writes the executor in the same compare-and-set as `draft → active` (a lost race writes nothing) and the `workflow.admitted` event carries `executor`, `executor_version`, `executor_reason`; (3) `admit_tx` refuses an unknown executor (`ValueError`) and `langgraph` without a version; (4) `set_executor_tx` moves only `langgraph → python` (CAS; a Python workflow or `to="langgraph"` is `ValueError`; a repeated call is `Conflict`) and writes `workflow.executor_changed`; (5) `ensure_graph_thread_tx` is idempotent (one row, one `graph.thread_created` event) and only for a LangGraph workflow; (6) `reset_graph_thread_tx` bumps the generation, sets `thread_id = "<wf>:g<n>"`, keeps the old thread id in the event, never deletes; (7) `record_graph_position_tx` refuses non-JSON-primitive positions; (8) `mark_diverged_tx` increments the counter and writes `graph.diverged`; (9) `graph_checkpoints` must be absolute; `executor` refuses other values.

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_migration_m5.py
import sqlite3

import pytest
from pydantic import ValidationError

from switchboard.config import DeliverySettings
from switchboard.core import migrations
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.workflow import records, transitions
from tests.workflow_fixtures import draft_workflow  # M4 Task 11b fixture helper


def test_the_m5_version_follows_the_previous_last():
    versions = [v for v, _ in migrations.MIGRATIONS]
    assert versions[-1] == versions[-2] + 1
    assert "graph_threads" in " ".join(migrations.MIGRATIONS[-1][1])


def test_pre_m5_workflows_read_python(tmp_path):
    db = tmp_path / "s.db"
    conn = connect(db)
    migrations.migrate(conn, migrations.MIGRATIONS[:-1])  # stop before M5
    core = Core(conn)
    wf_id = draft_workflow(core)  # inserts a draft workflow at the M4/M4b schema
    migrations.migrate(conn, migrations.MIGRATIONS)
    wf = records.get_workflow(core, wf_id)
    assert (wf.executor, wf.executor_version) == ("python", None)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(graph_threads)")]
    assert cols[:3] == ["workflow_id", "thread_id", "graph"]


def test_admit_writes_the_executor_in_the_same_cas(world):
    wf_id = draft_workflow(world.core)
    with world.core.tx():
        transitions.admit_tx(world.core, wf_id, by="operator", via="api", start_sha="a" * 40,
                             message_id=None, executor="langgraph",
                             executor_version="deliver/1", executor_reason="setting")
    wf = records.get_workflow(world.core, wf_id)
    assert (wf.status, wf.executor, wf.executor_version) == ("active", "langgraph", "deliver/1")
    ev = [e for e in world.core.events_for("workflow", wf_id) if e["kind"] == "workflow.admitted"]
    assert ev[-1]["data"]["executor"] == "langgraph"
    assert ev[-1]["data"]["executor_reason"] == "setting"
    with pytest.raises(transitions.Conflict), world.core.tx():  # already active
        transitions.admit_tx(world.core, wf_id, by="operator", via="api", start_sha="a" * 40,
                             message_id=None)


@pytest.mark.parametrize("executor, version", [("rust", None), ("langgraph", None)])
def test_admit_refuses_bad_executors(world, executor, version):
    wf_id = draft_workflow(world.core)
    with pytest.raises(ValueError), world.core.tx():
        transitions.admit_tx(world.core, wf_id, by="operator", via="api", start_sha="a" * 40,
                             message_id=None, executor=executor, executor_version=version)
    assert records.get_workflow(world.core, wf_id).status == "draft"


def test_set_executor_is_one_way(world):
    wf_id = draft_workflow(world.core)
    with world.core.tx():
        transitions.admit_tx(world.core, wf_id, by="operator", via="api", start_sha="a" * 40,
                             message_id=None, executor="langgraph", executor_version="deliver/1")
    transitions.set_executor(world.core, wf_id, to="python", by="operator")
    wf = records.get_workflow(world.core, wf_id)
    assert (wf.executor, wf.executor_version) == ("python", None)
    with pytest.raises(transitions.Conflict):
        transitions.set_executor(world.core, wf_id, to="python", by="operator")
    with pytest.raises(ValueError):
        transitions.set_executor(world.core, wf_id, to="langgraph", by="operator")


def test_graph_thread_rows(world):
    wf_id = draft_workflow(world.core)
    with world.core.tx():
        transitions.admit_tx(world.core, wf_id, by="operator", via="api", start_sha="a" * 40,
                             message_id=None, executor="langgraph", executor_version="deliver/1")
    t1 = transitions.ensure_graph_thread(world.core, wf_id, graph="deliver/1")
    t2 = transitions.ensure_graph_thread(world.core, wf_id, graph="deliver/1")
    assert t1 == t2 and t1.thread_id == wf_id and t1.generation == 1
    t3 = transitions.reset_graph_thread(world.core, wf_id, error="corrupt row")
    assert (t3.thread_id, t3.generation) == (f"{wf_id}:g2", 2)
    transitions.record_graph_position(world.core, wf_id, {"node": "plan", "next": ["plan"]})
    assert records.graph_thread(world.core, wf_id).invocations == 1
    with pytest.raises(TypeError):
        transitions.record_graph_position(world.core, wf_id, {"bad": object()})
    transitions.mark_diverged(world.core, wf_id, src="review", dst="plan", step_id="st_x",
                              action="StartAgentStep")
    assert records.graph_thread(world.core, wf_id).diverged == 1
    kinds = [e["kind"] for e in world.core.events_for("workflow", wf_id)]
    assert kinds.count("graph.thread_created") == 1
    assert "graph.thread_reset" in kinds and "graph.diverged" in kinds


def test_settings():
    assert DeliverySettings().executor == "python"
    with pytest.raises(ValidationError):
        DeliverySettings(executor="rust")
    with pytest.raises(ValidationError):
        DeliverySettings(graph_checkpoints="relative.sqlite")
```

(`draft_workflow(core) -> str` is a small helper this task appends to `tests/workflow_fixtures.py` in its own fenced block if M4's fixture module has none: a task row plus `transitions.create_workflow_tx` in one transaction. `world` is M4 Task 11b's fixture.)

- [ ] **Step 2: Run to verify failure**

Run: `cd switchboard && uv run pytest tests/test_migration_m5.py -q`
Expected: FAIL (no `graph_threads`, `admit_tx() got an unexpected keyword argument 'executor'`).

- [ ] **Step 3: Implement**

Migration (appended to `MIGRATIONS`, fenced):

```python
    # M5 Task 2: LangGraph executor (spec §8). Additive: one column, one table,
    # one index. workflows.executor already exists (migration 4, 'python').
    (
        7,  # the previous last version + 1 (test_the_m5_version_follows_the_previous_last)
        [
            "ALTER TABLE workflows ADD COLUMN executor_version TEXT",
            "CREATE TABLE graph_threads ("
            " workflow_id TEXT PRIMARY KEY REFERENCES workflows(id),"
            " thread_id TEXT NOT NULL UNIQUE,"
            " graph TEXT NOT NULL,"
            " generation INTEGER NOT NULL DEFAULT 1,"
            " position_json TEXT NOT NULL DEFAULT '{}',"
            " invocations INTEGER NOT NULL DEFAULT 0,"
            " diverged INTEGER NOT NULL DEFAULT 0,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE INDEX workflows_executor ON workflows(executor, status)",
        ],
    ),
    # end M5 Task 2
```

Configuration (`DeliverySettings`, fenced, after `validation_log_dir`):

```python
    # M5 Task 2: the executor for newly admitted workflows (spec §7.1, E10)
    # and the checkpoint file (None: <db dir>/graph-checkpoints.sqlite).
    executor: Literal["python", "langgraph"] = "python"
    graph_checkpoints: Path | None = None

    @field_validator("graph_checkpoints")
    @classmethod
    def _graph_checkpoints_absolute(cls, v: Path | None) -> Path | None:
        if v is not None and not v.is_absolute():
            raise ValueError("delivery.graph_checkpoints must be an absolute path")
        return v
    # end M5 Task 2
```

Records (fenced; `executor_version` appended as the last `Workflow` field with default `None`):

```python
# M5 Task 2
@dataclass(frozen=True)
class GraphThread:
    workflow_id: str
    thread_id: str
    graph: str
    generation: int
    position: dict[str, Any]
    invocations: int
    diverged: int
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**_decode(row, json_cols={"position_json": "position"}))


def graph_thread(core: Core, wf_id: str) -> GraphThread | None:
    row = _one(core, "SELECT * FROM graph_threads WHERE workflow_id = ?", (wf_id,))
    return GraphThread.from_row(row) if row else None


def accepted_output_ids(core: Core, wf_id: str) -> dict[str, str]:
    """Latest accepted output id per kind (graph state's output references)."""
    out: dict[str, str] = {}
    for row in core.conn.execute(
        "SELECT o.kind, o.id FROM step_outputs o JOIN workflow_steps s ON s.id = o.step_id"
        " WHERE s.workflow_id = ? AND o.status = 'accepted' ORDER BY o.created_at, o.id",
        (wf_id,),
    ):
        out[row[0]] = row[1]
    wf = get_workflow(core, wf_id)
    if wf.approved_plan_id:
        out["approved_plan"] = wf.approved_plan_id
    return out
# end M5 Task 2
```

Transitions (`admit_tx` gains the three keywords, checked before the UPDATE; the UPDATE sets `executor = ?, executor_version = ?` with the rest; the event gains the three fields). Appended helpers:

```python
# M5 Task 2
EXECUTORS = ("python", "langgraph")


def _check_executor(executor: str, version: str | None) -> None:
    if executor not in EXECUTORS:
        raise ValueError(f"unknown executor {executor!r}")
    if (executor == "langgraph") != (version is not None):
        raise ValueError("a langgraph workflow needs a graph version; python has none")


def set_executor_tx(core: Core, wf_id: str, *, to: str, by: str) -> None:
    """The operator's one-way repair (spec §7.4): langgraph -> python only."""
    _in_tx(core)
    if to != "python":
        raise ValueError("a workflow can only be moved to the python executor")
    cur = core.conn.execute(
        "UPDATE workflows SET executor = 'python', executor_version = NULL, updated_at = ?"
        " WHERE id = ? AND executor = 'langgraph'", (core.now(), wf_id))
    if cur.rowcount != 1:
        raise Conflict(f"workflow {wf_id} is not on the langgraph executor")
    core._event("workflow", wf_id, "workflow.executor_changed", to="python",
                frm="langgraph", by=by)


def _primitive(value: Any) -> bool:
    if value is None or isinstance(value, (str, int, float, bool)):
        return True
    if isinstance(value, list):
        return all(_primitive(v) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _primitive(v) for k, v in value.items())
    return False


def ensure_graph_thread_tx(core: Core, wf_id: str, *, graph: str) -> records.GraphThread:
    _in_tx(core)
    if (existing := records.graph_thread(core, wf_id)) is not None:
        return existing
    wf = records.get_workflow(core, wf_id)
    if wf.executor != "langgraph":
        raise ValueError(f"workflow {wf_id} runs on {wf.executor}, not langgraph")
    now = core.now()
    core.conn.execute(
        "INSERT INTO graph_threads (workflow_id, thread_id, graph, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?)", (wf_id, wf_id, graph, now, now))
    core._event("workflow", wf_id, "graph.thread_created", thread_id=wf_id, graph=graph)
    return records.graph_thread(core, wf_id)


def reset_graph_thread_tx(core: Core, wf_id: str, *, error: str) -> records.GraphThread:
    _in_tx(core)
    old = records.graph_thread(core, wf_id)
    if old is None:
        raise ValueError(f"workflow {wf_id} has no graph thread")
    gen = old.generation + 1
    new_id = f"{wf_id}:g{gen}"
    cur = core.conn.execute(
        "UPDATE graph_threads SET thread_id = ?, generation = ?, position_json = '{}',"
        " updated_at = ? WHERE workflow_id = ? AND generation = ?",
        (new_id, gen, core.now(), wf_id, old.generation))
    if cur.rowcount != 1:
        raise Conflict(f"graph thread of {wf_id} changed meanwhile")
    core._event("workflow", wf_id, "graph.thread_reset", old_thread_id=old.thread_id,
                thread_id=new_id, error=error[:500])
    return records.graph_thread(core, wf_id)


def record_graph_position_tx(core: Core, wf_id: str, position: dict[str, Any]) -> None:
    _in_tx(core)
    if not _primitive(position):
        raise TypeError("a graph position holds JSON primitives only")
    core.conn.execute(
        "UPDATE graph_threads SET position_json = ?, invocations = invocations + 1,"
        " updated_at = ? WHERE workflow_id = ?",
        (json.dumps(position, sort_keys=True), core.now(), wf_id))


def mark_diverged_tx(core: Core, wf_id: str, *, src: str, dst: str,
                     step_id: str | None, action: str) -> None:
    _in_tx(core)
    core.conn.execute(
        "UPDATE graph_threads SET diverged = diverged + 1, updated_at = ?"
        " WHERE workflow_id = ?", (core.now(), wf_id))
    core._event("workflow", wf_id, "graph.diverged", src=src, dst=dst, step_id=step_id,
                action=action)


set_executor = _wrap(set_executor_tx)
ensure_graph_thread = _wrap(ensure_graph_thread_tx)
reset_graph_thread = _wrap(reset_graph_thread_tx)
record_graph_position = _wrap(record_graph_position_tx)
mark_diverged = _wrap(mark_diverged_tx)
# end M5 Task 2
```

- [ ] **Step 4: Run tests**

Run: `cd switchboard && uv run pytest tests/test_migration_m5.py tests/test_workflow_records.py -q && uv run pytest -q`
Expected: PASS; `git diff --stat tests/e2e/artifacts` empty.

- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/core/migrations.py switchboard/src/switchboard/config.py switchboard/src/switchboard/workflow/records.py switchboard/src/switchboard/workflow/transitions.py switchboard/tests/test_migration_m5.py switchboard/tests/workflow_fixtures.py
git commit -m "feat(switchboard): M5 migration, executor settings, graph thread records and transitions

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 3: The executor seam: `PythonExecutor`, `decide_for`/`perform`, admission choice

**Files:**
- Create: `switchboard/src/switchboard/workflow/executors.py`
- Modify: `switchboard/src/switchboard/workflow/engine.py` (fenced `# M5 Task 3`), `switchboard/src/switchboard/workflow/intake.py` (`admit_delivery`), `switchboard/src/switchboard/workflow/stack/intake.py` (`start_stack_review`, `rerun_stack_review`)
- Test: `switchboard/tests/test_executors.py`

**Interfaces:**
- Consumes: M4 Task 11a (`DeliveryEngine`, `advance`, `_perform`, `_fail_unexpected`, `MAX_STEPS_PER_ADVANCE`, `_locks`, `_waiting`, `kick`, `stop`, `decide`, `Wait`), M4b Task 2 (`kinds.kind_for`, `KindNotBuilt`, the kind dispatch it put into `advance`), M4 Task 12 (`intake.admit_delivery`, which calls `transitions.admit_tx`), M4b Task 11 (`stack.intake.start_stack_review`, `rerun_stack_review`), Task 2 (`admit_tx(executor=…)`).
- Produces (`workflow/executors.py`):

```python
"""Workflow executors (M5 spec §1). DeliveryEngine owns the guard, answers,
failure questions, recovery and every performer; an executor only decides
when engine.perform is called. Executors are resolved lazily so a daemon whose
LangGraph import fails still runs every Python workflow."""

from __future__ import annotations

import importlib
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from switchboard.workflow import records, transitions

if TYPE_CHECKING:
    from switchboard.workflow.engine import DeliveryEngine

log = logging.getLogger(__name__)

EXECUTORS: dict[str, str] = {
    "python": "switchboard.workflow.executors:PythonExecutor",
    "langgraph": "switchboard.workflow.graph.executor:LangGraphExecutor",
}


class ExecutorNotBuilt(RuntimeError):
    """The workflow is pinned to an executor or graph version this daemon lacks."""


class ExecutorUnavailable(RuntimeError):
    """The executor exists but its startup acceptance failed."""


class WorkflowExecutor(Protocol):
    name: str

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def run(self, engine: DeliveryEngine, wf_id: str) -> None: ...
    def describe(self, engine: DeliveryEngine, wf: records.Workflow) -> dict[str, Any]: ...


def load(engine: DeliveryEngine, name: str) -> WorkflowExecutor:
    target = EXECUTORS.get(name)
    if target is None:
        raise ExecutorNotBuilt(f"unknown executor {name!r}")
    module, _, attr = target.partition(":")
    try:
        cls = getattr(importlib.import_module(module), attr)
    except (ImportError, AttributeError) as exc:
        raise ExecutorNotBuilt(f"the {name} executor is not available in this daemon:"
                               f" {exc}") from exc
    return cls(engine)


class PythonExecutor:
    """M4 Task 11a's advance loop, moved verbatim (only `decide(view)` became
    `engine.decide_for(view)`, which M4b had inlined)."""

    name = "python"

    def __init__(self, engine: DeliveryEngine) -> None:
        self.engine = engine

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def run(self, engine: DeliveryEngine, wf_id: str) -> None:
        from switchboard.workflow.engine import Wait

        for _ in range(engine.MAX_STEPS_PER_ADVANCE):
            view = records.load_view(engine.core, wf_id)
            action = engine.decide_for(view)
            if isinstance(action, Wait):
                engine._waiting[wf_id] = action.reason
                return
            engine._waiting.pop(wf_id, None)
            try:
                await engine.perform(view, action)
            except transitions.Conflict:
                continue
            except Exception as exc:
                log.exception("workflow %s: %s failed", wf_id, type(action).__name__)
                await engine.fail_unexpected(view, action, exc)
                return
        log.error("workflow %s did not settle after %d actions", wf_id,
                  engine.MAX_STEPS_PER_ADVANCE)

    def describe(self, engine: DeliveryEngine, wf: records.Workflow) -> dict[str, Any]:
        return {"name": "python", "version": None}


@dataclass(frozen=True)
class ExecutorChoice:
    executor: str
    version: str | None
    reason: str


def choose_for_admission(engine: DeliveryEngine, kind: str) -> ExecutorChoice:
    """Spec §7.2. Python unless the operator chose LangGraph and it passed its
    startup acceptance; never a refusal."""
    wanted = engine.config.settings.delivery.executor
    if wanted == "python":
        return ExecutorChoice("python", None, "setting")
    from switchboard.workflow.graph import spec as graph_spec  # no LangGraph import

    status = engine.executor_status.get("langgraph")
    if status is None or not status.passed:
        why = status.reason if status is not None else "not started"
        return ExecutorChoice("python", None, f"langgraph unavailable: {why}")
    version = graph_spec.CURRENT.get(kind)
    if version is None:
        return ExecutorChoice("python", None, f"langgraph has no graph for {kind}")
    return ExecutorChoice("langgraph", version, "setting")
```

- Produces (engine edits, fenced):

```python
# DeliveryEngine.__init__ (end)
        # M5 Task 3: executors are built lazily on first use; startup status per
        # executor (Task 5/8 fill "langgraph": an acceptance.Acceptance).
        self._executors: dict[str, Any] = {}
        self.executor_status: dict[str, Any] = {}
        # end M5 Task 3

# new methods
    # M5 Task 3
    def decide_for(self, view: WorkflowView) -> Action:
        kind = kinds.kind_for(self, view.workflow.kind)
        return kind.decide(view) if kind is not None else decide(view)

    async def perform(self, view: WorkflowView, action: Action) -> None:
        await self._perform(view, action)

    async def fail_unexpected(self, view: WorkflowView, action: Action,
                              exc: BaseException) -> None:
        await self._fail_unexpected(view, action, exc)

    def executor_for(self, wf: Workflow) -> WorkflowExecutor:
        name = wf.executor or "python"
        if name not in self._executors:
            self._executors[name] = executors.load(self, name)
        ex = self._executors[name]
        status = self.executor_status.get(name)
        if status is not None and not status.passed:
            raise executors.ExecutorUnavailable(
                f"the {name} executor is not available: {status.reason}")
        return ex
    # end M5 Task 3

# DeliveryEngine.advance: the body becomes
    async def advance(self, wf_id: str) -> None:
        lock = self._locks.setdefault(wf_id, asyncio.Lock())
        async with lock:
            # M5 Task 3: the loop moved to PythonExecutor.run; the lock stays here
            # so no executor ever runs one workflow twice at a time (spec §3.2).
            wf = records.get_workflow(self.core, wf_id)
            if wf.status in records.TERMINAL or wf.status == "draft":
                view = records.load_view(self.core, wf_id)
                if isinstance(action := self.decide_for(view), Wait):
                    self._waiting[wf_id] = action.reason
                    return
            try:
                executor = self.executor_for(wf)
            except (executors.ExecutorNotBuilt, executors.ExecutorUnavailable,
                    kinds.KindNotBuilt) as exc:
                self._waiting[wf_id] = str(exc)
                log.error("workflow %s: %s", wf_id, exc)
                return
            await executor.run(self, wf_id)
            # end M5 Task 3

# DeliveryEngine.stop (after cancelling the kicked tasks)
        for ex in self._executors.values():  # M5 Task 3
            await ex.stop()
```

(The terminal shortcut keeps M4's behaviour for a delivered/cancelled workflow: `decide` already returns `Wait(<status>)`, which both executors would reach; it avoids opening a graph thread for a finished workflow. M4b's `completed` status is in `records.TERMINAL` after M4b Task 1.)

- Admission: `admit_delivery` and `start_stack_review`/`rerun_stack_review` compute `choice = executors.choose_for_admission(engine, kind)` on the loop before their transaction and pass `executor=choice.executor, executor_version=choice.version, executor_reason=choice.reason` to `admit_tx` (fenced). M4L admits through `admit_delivery`, so it needs no edit.

Failure modes to pin: (1) every M4, M4L and M4b test and artifact is unchanged (the move is verbatim; `git diff --stat tests/e2e/artifacts` empty); (2) `advance` on a workflow pinned to an unknown executor or one whose status failed sets the waiting reason, returns, raises nothing, writes no row, and the step is not failed; (3) concurrent `advance` calls still run once at a time (M4's lock, now around `executor.run`); (4) `choose_for_admission`: setting `python` → python/"setting"; `langgraph` with no status or a failed status → python with the reason; `langgraph` passed → `langgraph`, `deliver/1` for `deliver` and `review_stack/1` for `review_stack`; (5) admission records the choice on the workflow and the `workflow.admitted` event, for a deliver task, a Linear-sourced deliver task (M4L `LinearSource`) and a stack review; (6) a draft created while the setting was `python` and admitted after it changed takes the new setting; (7) `decide_for` returns `StackKind.decide` for `review_stack` and `decide` for `deliver`.

- [ ] **Step 1: Write the failing tests** (`tests/test_executors.py`, M4's `world` fixture; a `FakeExecutor` registered with `monkeypatch.setitem(executors.EXECUTORS, "fake", "tests.test_executors:FakeExecutor")` and a workflow whose `executor` column is set to `fake` by raw SQL in one test; `engine.executor_status["langgraph"] = SimpleNamespace(passed=…, reason=…)` for the choice tests; one test per failure mode above; for (1), `test_python_executor_is_the_m4_loop` runs M4's `test_engine_core.py` scenarios through `advance` and asserts the same rows).
- [ ] **Step 2: Run to verify failure**: `cd switchboard && uv run pytest tests/test_executors.py -q` → FAIL (`ModuleNotFoundError: switchboard.workflow.executors`).
- [ ] **Step 3: Implement** as above.
- [ ] **Step 4: Run tests**: `cd switchboard && uv run pytest tests/test_executors.py tests/test_engine_core.py tests/test_engine_decide.py tests/test_workflow_kinds.py tests/test_intake.py -q && uv run pytest -q && git diff --stat tests/e2e/artifacts` → PASS, no artifact change.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/executors.py switchboard/src/switchboard/workflow/engine.py switchboard/src/switchboard/workflow/intake.py switchboard/src/switchboard/workflow/stack/intake.py switchboard/tests/test_executors.py
git commit -m "feat(switchboard): M5 executor seam: PythonExecutor, decide_for/perform, executor choice at admission

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 4: The checkpoint store: separate file, strict serializer, integrity, online backup

**Files:**
- Create: `switchboard/src/switchboard/workflow/graph/checkpoints.py`
- Test: `switchboard/tests/test_graph_checkpoints.py`

**Interfaces:**
- Consumes: Task 1 (`deps.require_langgraph`), Task 2 (`DeliverySettings.graph_checkpoints`), `Settings.db_path`.
- Produces:
  - `strict_serde()` → `JsonPlusSerializer(pickle_fallback=False, allowed_json_modules=None, allowed_msgpack_modules=None)`.
  - `checkpoint_path(settings) -> Path` (`delivery.graph_checkpoints` or `settings.db_path.parent / "graph-checkpoints.sqlite"`).
  - `class CheckpointProblem(RuntimeError)`.
  - `class CheckpointStore`: `@classmethod async open(cls, path, *, saver_factory=None) -> CheckpointStore` (creates the file 0600 if missing - `os.open(path, O_CREAT | O_EXCL | O_WRONLY, 0o600)` then close - refuses a symlink, a non-regular file, a file not owned by the daemon user, or a mode wider than 0600 with `CheckpointProblem` naming the fix; `aiosqlite.connect(path)`, `PRAGMA journal_mode=WAL`, `PRAGMA busy_timeout=5000`; `saver = (saver_factory or AsyncSqliteSaver)(conn, serde=strict_serde())`; `await saver.setup()`); `saver`; `path`; `async close()`; `async quick_check() -> str`; `size() -> int` (file + `-wal`); `async backup_to(dest: Path) -> None` (SQLite online backup through `aiosqlite`'s `backup`, destination created 0600).

Failure modes to pin: (1) the file is created 0600 in the state dir and never touched by Core's connection; (2) a symlink at the path, a directory, a file owned by another user (simulated with `os.stat` patched), or mode 0644 → `CheckpointProblem` and nothing opened; (3) a corrupt file (random bytes) → `open` raises `CheckpointProblem("…is not a SQLite database…; fix: stop the daemon, move it aside, start")`; (4) `quick_check` returns `ok` on a healthy store; (5) `backup_to` while a writer is mid-transaction produces a consistent copy that opens and lists the same checkpoints (WAL included), and a plain `shutil.copy` of the main file alone is shown to miss WAL content (documenting why `cp` is not a backup); (6) a Core transaction held open (`BEGIN IMMEDIATE` on `switchboard.db`) does not block a checkpoint write and vice versa (two files); (7) `saver_factory` lets tests wrap the real saver (Task 10's `CrashingSaver`).

- [ ] **Step 1: Write the failing tests** (`tests/test_graph_checkpoints.py`, `tmp_path` state dirs; for (5) a tiny compiled graph from Task 1's contract shape writes ten checkpoints across two connections while `backup_to` runs; for (6) a Core connection holds `BEGIN IMMEDIATE` while `saver.aput` completes within 1 s).
- [ ] **Step 2: Run to verify failure**: `cd switchboard && uv run pytest tests/test_graph_checkpoints.py -q` → FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement**

```python
# switchboard/src/switchboard/workflow/graph/checkpoints.py
"""The LangGraph checkpoint file (M5 spec §3): its own SQLite file next to
switchboard.db, its own aiosqlite connection, the strict serializer. Never
authoritative (spec §4): losing it costs a replay from Core, never an effect."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

from switchboard.workflow.graph import deps


class CheckpointProblem(RuntimeError):
    pass


def strict_serde() -> Any:
    deps.require_langgraph()
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    return JsonPlusSerializer(pickle_fallback=False, allowed_json_modules=None,
                              allowed_msgpack_modules=None)


def checkpoint_path(settings: Any) -> Path:
    configured = settings.delivery.graph_checkpoints
    return configured or settings.db_path.parent / "graph-checkpoints.sqlite"


def _check_file(path: Path) -> None:
    fix = f"fix: stop the daemon, move {path} aside (threads restart from Core), start"
    if path.is_symlink():
        raise CheckpointProblem(f"{path} is a symlink; {fix}")
    if not path.exists():
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise CheckpointProblem(f"{path} is not a regular file; {fix}")
    if st.st_uid != os.geteuid():
        raise CheckpointProblem(f"{path} is not owned by the daemon user; {fix}")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise CheckpointProblem(f"{path} is readable by others "
                                f"({oct(stat.S_IMODE(st.st_mode))}); fix: chmod 600 {path}")


class CheckpointStore:
    def __init__(self, path: Path, conn: Any, saver: Any) -> None:
        self.path, self.conn, self.saver = path, conn, saver

    @classmethod
    async def open(cls, path: Path, *, saver_factory: Any = None) -> CheckpointStore:
        deps.require_langgraph()
        import aiosqlite
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        _check_file(path)
        conn = await aiosqlite.connect(path)
        try:
            await conn.execute("PRAGMA journal_mode=WAL")
            await conn.execute("PRAGMA busy_timeout=5000")
            saver = (saver_factory or AsyncSqliteSaver)(conn, serde=strict_serde())
            await saver.setup()
        except Exception as exc:
            await conn.close()
            raise CheckpointProblem(
                f"{path} cannot be opened as a checkpoint store ({exc}); fix: stop the"
                f" daemon, move {path} aside (threads restart from Core), start") from exc
        return cls(path, conn, saver)

    async def close(self) -> None:
        await self.conn.close()

    async def quick_check(self) -> str:
        async with self.conn.execute("PRAGMA quick_check") as cur:
            row = await cur.fetchone()
        return str(row[0]) if row else "no answer"

    def size(self) -> int:
        wal = self.path.with_name(self.path.name + "-wal")
        return self.path.stat().st_size + (wal.stat().st_size if wal.exists() else 0)

    async def backup_to(self, dest: Path) -> None:
        import aiosqlite

        fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        async with aiosqlite.connect(dest) as target:
            await self.conn.backup(target)
```

(If the pinned `aiosqlite` lacks `Connection.backup`, run `sqlite3.connect(src).backup(sqlite3.connect(dest))` in `asyncio.to_thread` on fresh connections; both are the online backup API. Record which in the execution record.)

- [ ] **Step 4: Run tests**: `cd switchboard && uv run pytest tests/test_graph_checkpoints.py tests/test_langgraph_contract.py -q && uv run pytest -q` → PASS (the contract test now imports this `strict_serde`; mark its fallback `UNUSED`).
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/graph/checkpoints.py switchboard/tests/test_graph_checkpoints.py switchboard/tests/test_langgraph_contract.py
git commit -m "feat(switchboard): M5 checkpoint store: separate file, strict serializer, integrity and online backup

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 5: Startup acceptance checks and doctor lines

**Files:**
- Create: `switchboard/src/switchboard/workflow/graph/acceptance.py`
- Modify: `switchboard/src/switchboard/doctor.py` (fenced: `run_checks` appends `acceptance.doctor_checks(...)`), `switchboard/tests/test_doctor.py`
- Test: `switchboard/tests/test_graph_acceptance.py`

**Interfaces:**
- Consumes: Task 1 (`deps.installed_problems`, `tracing_problems`, `require_langgraph`), Task 4 (`CheckpointStore`, `checkpoint_path`, `strict_serde`, `CheckpointProblem`), Task 2 (`records.graph_thread`), the existing doctor `Check`/line shape (`doctor.run_checks`, `doctor.py:1034` on `switchboard-m4`; use its result type, not a new one).
- Produces:
  - `@dataclass(frozen=True) class Check: name: str; ok: bool; detail: str; fix: str = ""`.
  - `@dataclass(frozen=True) class Acceptance: checks: tuple[Check, ...]; at: str` with `passed` and `reason` (first failed `"<name>: <detail>"`) and `as_event() -> dict`.
  - `async def run_acceptance(path: Path, *, env=os.environ, dists=importlib.metadata, timeout=10.0, store_factory=CheckpointStore.open) -> tuple[Acceptance, CheckpointStore | None]` - the checks of spec §7.5 in order (`import`, `pins`, `licences`, `tracing`, `checkpoint file`, `self-test`); a failing `import` skips the rest (each "not run"); the store is returned open only when every check passed; the whole run is bounded by `timeout` (a timeout is a failed `self-test`).
  - `async def selftest() -> Check` - the probe graph of the contract test (interrupt payload, `next`, resume re-runs from the start, `durability="sync"`, pickle refused), on `aiosqlite.connect(":memory:")`.
  - `def doctor_checks(settings, core) -> list[<doctor result>]` - the lines of spec §9.3: `langgraph`, `langgraph tracing`, `graph checkpoints`, `executor`, `graph threads` (opening the store read-only in a fresh event loop; the doctor runs as root, so the owner check compares with the daemon user from settings, as the existing state-dir checks do).

Failure modes to pin: (1) all pass on the dev environment and the result's `as_event()` lists every check; (2) a version mismatch (patched `dists.version`) fails `pins` with "langgraph 1.0.9 is installed; this build pins 1.0.10" and the store is not opened; (3) a forbidden distribution (patched `dists.distributions` including `langgraph-api`) fails `licences`; (4) `LANGSMITH_API_KEY` in `env` fails `tracing` with the fix "remove it from /etc/switchboard/env"; (5) a corrupt checkpoint file fails `checkpoint file` with the move-aside fix; (6) `import` failing (patched `deps.require_langgraph` raising `ImportError`) marks the rest "not run" and `reason` names the module; (7) a self-test that hangs (patched) fails within `timeout`; (8) doctor prints PASS lines on a healthy state dir, FAIL with the fix for each broken case above, WARN `executor` when `delivery.executor: langgraph` but acceptance fails ("new deliveries use python: <reason>"), WARN `graph threads` naming a workflow with `diverged > 0`, FAIL naming a workflow pinned to a graph version not in `spec.GRAPHS` with "fix: switchboard workflow executor <wf> python".

- [ ] **Step 1: Write the failing tests** (`tests/test_graph_acceptance.py` one per failure mode 1-7; `tests/test_doctor.py` additions for 8 using its existing `by_name` helper).
- [ ] **Step 2: Run to verify failure**: `cd switchboard && uv run pytest tests/test_graph_acceptance.py -q` → FAIL.
- [ ] **Step 3: Implement** (≈ 220 lines). The `self-test` body is Task 1's `test_interrupt_reports_payload_and_resume_reruns_the_node_from_its_start` and `test_strict_serde_refuses_pickle_and_round_trips_langgraph_types` as one function returning a `Check` instead of asserting (each failed expectation becomes the `detail`).
- [ ] **Step 4: Run tests**: `cd switchboard && uv run pytest tests/test_graph_acceptance.py tests/test_doctor.py -q && uv run pytest -q` → PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/graph/acceptance.py switchboard/src/switchboard/doctor.py switchboard/tests/test_graph_acceptance.py switchboard/tests/test_doctor.py
git commit -m "feat(switchboard): M5 LangGraph startup acceptance and doctor lines

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 6: `switchboard backup`

**Files:**
- Create: `switchboard/src/switchboard/backup_cli.py`
- Modify: `switchboard/src/switchboard/cli.py` (fenced: `backup_cli.add_parsers(sub)`)
- Test: `switchboard/tests/test_backup_cli.py`

**Interfaces:**
- Consumes: `config.load_config` (as the other CLIs do: `--config` defaults to `$SWITCHBOARD_CONFIG`, else `/etc/switchboard`), `Settings.db_path`, `Settings.repos_file`, Task 4 (`checkpoint_path`), `migrations.schema_version`, Task 1 (`deps.PINS`).
- Produces: `add_parsers(sub)`; `take_backup(settings, out: Path, *, now) -> Path` (returns the backup directory); `@dataclass Manifest` written as `manifest.json`.

Behaviour (spec §9.1): `switchboard backup --config <dir> --out <dir>` creates `<out>/switchboard-backup-<YYYYMMDDTHHMMSSZ>/` with `os.mkdir(..., 0o700)` (an existing name gets `-2`, `-3`, … - never overwritten); copies the checkpoint file **first** and `switchboard.db` **second**, each with `sqlite3.connect(src, uri) .backup(sqlite3.connect(dest))` (the source opened `mode=ro` through a URI so the backup never writes the live file; a missing checkpoint file is recorded `absent`, not an error); copies `repos_file` when it lives in the state dir and the `publication/` directory as plain files (`shutil.copy2`, 0600); never copies the gh dir, the accounts root, `validation/` logs or anything outside the state dir; writes `manifest.json` (`switchboard_version`, `schema_version`, `langgraph_pins`, `files: [{name, bytes, sha256, order}]`, `taken_at`, `daemon_user`); prints the directory and one line per file. Exit 0; 2 with a one-line reason (no partial manifest) when `--out` is inside a worktree root or not writable.

Failure modes to pin: (1) the backup of a database being written concurrently (a thread inserting events in a loop) opens and passes `PRAGMA integrity_check`; (2) the checkpoint file is copied before Core's database (`order` in the manifest; the copy's newest checkpoint is no newer than Core's latest event time in a scripted run); (3) the backup dir is 0700 and its files 0600; (4) a second backup in the same second gets `-2`, the first untouched; (5) the gh dir and accounts are never copied (a planted `gh/hosts.yml` in the state dir is absent from the backup); (6) the live files' mtimes and bytes are unchanged by the backup (read-only source); (7) `--out` under a worktree root is refused with exit 2.

- [ ] **Step 1: Write the failing tests** (`tests/test_backup_cli.py`, `main(["backup", "--config", …, "--out", …])` against a temp config and state dir with a migrated Core DB and a checkpoint store from Task 4).
- [ ] **Step 2: Run to verify failure** → FAIL (`invalid choice: 'backup'`).
- [ ] **Step 3: Implement** (≈ 160 lines).
- [ ] **Step 4: Run tests**: `cd switchboard && uv run pytest tests/test_backup_cli.py -q && uv run pytest -q` → PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/backup_cli.py switchboard/src/switchboard/cli.py switchboard/tests/test_backup_cli.py
git commit -m "feat(switchboard): M5 switchboard backup: online SQLite backup of Core and checkpoints with a manifest

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 7: Graph specs, state and the compiled graphs

**Files:**
- Create: `switchboard/src/switchboard/workflow/graph/spec.py`, `state.py`, `build.py`
- Test: `switchboard/tests/test_graph_spec.py`, `switchboard/tests/test_graph_build.py`

**Interfaces:**
- Consumes: M4 Task 11a (`engine.RECIPE`, the action classes `StartAgentStep`, `ReadOutput`, `RaiseGate`, `RunCoreStep`, `StepRunEnded`, `RaiseFailure`, `Finish`, `Wait`), M4b (`stack.verdicts.next_step` or `StackKind`'s recipe; `STEP_KINDS` additions `stack_gate`, `review_pr`, `review_combined`), Task 3 (`engine.decide_for`, `perform`, `fail_unexpected`), Task 2 (`records.accepted_output_ids`, `transitions.mark_diverged`), Task 4 (`strict_serde` for test savers).
- Produces (`spec.py`, no LangGraph import):

```python
"""Graph specifications (M5 spec §2.5). A spec is data: the phase nodes and the
edges the recipe declares. Routing is Core's (build.route); the declared edges
are an alarm (§2.6). Shipped specs are never edited: a recipe change is a new
version in GRAPHS, and CURRENT names what new admissions get."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

START, END = "__start__", "__end__"
SPECIAL = ("await_outcome", "failure", "finish")
TERMINAL_STATUSES = frozenset({"delivered", "manual", "cancelled", "completed"})


@dataclass(frozen=True)
class GraphSpec:
    kind: str
    version: int
    phase_nodes: tuple[str, ...]
    edges: Mapping[str, frozenset[str]] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return f"{self.kind}/{self.version}"

    @property
    def nodes(self) -> tuple[str, ...]:
        return (*self.phase_nodes, *SPECIAL)

    def allowed(self, src: str, dst: str) -> bool:
        if src in (START, "await_outcome") or dst in (src, END, *SPECIAL):
            return True
        return dst in self.edges.get(src, frozenset())


def edges_from_recipe(recipe: Mapping[tuple[str, str], str | None]) -> dict[str, frozenset[str]]:
    out: dict[str, set[str]] = {}
    for (kind, _outcome), nxt in recipe.items():
        out.setdefault(kind, set())
        if nxt is not None:
            out[kind].add(nxt)
    return {k: frozenset(v) for k, v in out.items()}


# deliver/1 = M4 Task 11a's RECIPE, copied here as data so that a later edit of
# RECIPE cannot silently change a shipped graph (test_deliver_v1_matches_recipe).
DELIVER_V1 = GraphSpec(
    kind="deliver", version=1,
    phase_nodes=("plan", "plan_gate", "build", "freeze", "validate", "review", "publish"),
    edges={
        "plan": frozenset({"plan_gate"}),
        "plan_gate": frozenset({"build", "plan"}),
        "build": frozenset({"freeze"}),
        "freeze": frozenset({"validate", "build"}),
        "validate": frozenset({"review", "build"}),
        "review": frozenset({"publish", "build"}),
        "publish": frozenset(),
    },
)

STACK_V1 = GraphSpec(
    kind="review_stack", version=1,
    phase_nodes=("stack_gate", "review_pr", "review_combined"),
    edges={
        "stack_gate": frozenset({"review_pr"}),
        "review_pr": frozenset({"review_pr", "review_combined"}),
        "review_combined": frozenset(),
    },
)

GRAPHS: dict[str, GraphSpec] = {s.name: s for s in (DELIVER_V1, STACK_V1)}
CURRENT: dict[str, str] = {"deliver": DELIVER_V1.name, "review_stack": STACK_V1.name}
```

- Produces (`state.py`): `GraphState` (spec §2.4), `check_primitive(update: dict) -> dict` (raises `TypeError`), `initial_state(view, spec) -> GraphState`, `refs(core, view, *, last_node, action) -> dict` (the id fields of §2.4 from the view and `records.accepted_output_ids`), `wait_key(view, action) -> list` (`[reason, workflow status, open step id, its state, run id, run status, question id]`), `wait_payload(view, action) -> dict` (`{"key", "reason", "step_id", "run_id", "question_id"}`), `node_for(spec, view, action) -> str` (`Wait` → `END` for a terminal workflow, else `"await_outcome"`; `Finish` → `"finish"`; `RaiseFailure` → `"failure"`; any action naming a step → that step's kind, which must be in `spec.phase_nodes`, else `ValueError`), `position_from(snapshot) -> dict` (`node`, `next`, `interrupt` payload, `checkpoint_id`, `step_id`).
- Produces (`build.py`): `compile_graph(spec, engine, saver) -> CompiledStateGraph`:

```python
"""The compiled graphs (M5 spec §2). Every node and the router are async and
run on the event loop; every decision is read from Core."""

from __future__ import annotations

import logging
from typing import Any

from switchboard.workflow import records, transitions
from switchboard.workflow.graph import deps, state as st
from switchboard.workflow.graph.spec import END, START, GraphSpec

log = logging.getLogger(__name__)


def _phase_node(spec: GraphSpec, engine: Any, name: str):
    async def node(state: st.GraphState) -> dict:
        wf_id = state["workflow_id"]
        view = records.load_view(engine.core, wf_id)
        action = engine.decide_for(view)
        if st.node_for(spec, view, action) != name:
            return {"last_node": name}  # Core moved on: route again, do nothing
        try:
            await engine.perform(view, action)
        except transitions.Conflict:
            pass  # someone else moved it; the router re-reads Core
        except Exception as exc:  # never escape into LangGraph (spec §5.2)
            log.exception("workflow %s: node %s failed", wf_id, name)
            await engine.fail_unexpected(view, action, exc)
        after = records.load_view(engine.core, wf_id)
        return st.check_primitive(st.refs(engine.core, after, last_node=name, action=action))

    node.__name__ = f"node_{name}"
    return node


def _await_node(spec: GraphSpec, engine: Any):
    from langgraph.types import interrupt
    from switchboard.workflow.engine import Wait

    async def await_outcome(state: st.GraphState) -> dict:
        view = records.load_view(engine.core, state["workflow_id"])
        action = engine.decide_for(view)
        if not isinstance(action, Wait):
            return {"last_node": "await_outcome"}  # nothing to wait for any more
        # No side effect before interrupt(): this node re-runs from its start on
        # resume (contract test 1), and only re-reads Core.
        interrupt(st.wait_payload(view, action))
        return {"last_node": "await_outcome"}

    return await_outcome


def _router(spec: GraphSpec, engine: Any):
    async def route(state: st.GraphState) -> str:
        wf_id = state["workflow_id"]
        view = records.load_view(engine.core, wf_id)
        action = engine.decide_for(view)
        target = st.node_for(spec, view, action)
        src = state.get("last_node", START)
        if not spec.allowed(src, target):
            step = getattr(action, "step_id", None)
            log.error("workflow %s: graph %s diverged %s -> %s", wf_id, spec.name, src, target)
            transitions.mark_diverged(engine.core, wf_id, src=src, dst=target, step_id=step,
                                      action=type(action).__name__)
        return target  # Core decides; the declared edges only raise the alarm

    return route


def compile_graph(spec: GraphSpec, engine: Any, saver: Any) -> Any:
    deps.require_langgraph()
    from langgraph.graph import StateGraph

    g = StateGraph(st.GraphState)
    for name in spec.phase_nodes:
        g.add_node(name, _phase_node(spec, engine, name))
    g.add_node("failure", _phase_node(spec, engine, "failure"))
    g.add_node("finish", _phase_node(spec, engine, "finish"))
    g.add_node("await_outcome", _await_node(spec, engine))
    targets = [*spec.nodes, END]
    route = _router(spec, engine)
    g.add_conditional_edges(START, route, targets)
    for name in spec.nodes:
        g.add_conditional_edges(name, route, targets)
    return g.compile(checkpointer=saver)
```

Failure modes to pin: (1) `DELIVER_V1.edges == edges_from_recipe(engine.RECIPE)` (minus `None` targets) - an edit of M4's `RECIPE` without a new graph version fails here; (2) `STACK_V1` covers every transition `StackKind`'s recipe makes for stacks of 1-8 PRs (enumerated from M4b's `next_step`); (3) every node function and the router are coroutine functions (`inspect.iscoroutinefunction` over the compiled graph's node runnables, or over the factories' products); (4) a node whose action belongs to another node returns `{"last_node": …}` and calls nothing (a recording fake engine); (5) a node's `Conflict` is swallowed and its other exceptions reach `fail_unexpected` exactly once; a `BaseException` propagates; (6) `await_outcome` calls `interrupt` only when the action is a `Wait`, and with an ids-only payload; (7) the router follows Core to an undeclared target and records exactly one `graph.diverged`; (8) `check_primitive` refuses a non-primitive value; (9) `node_for` maps every action class of the decide table (M4 Task 11a) and M4b's kinds, and a terminal workflow's `Wait` to `END`; (10) with a fake engine whose `decide_for` walks a scripted list of views (plan → wait → gate → wait → build …), one `ainvoke` from `START` visits the nodes in recipe order and stops at `await_outcome` with the expected interrupt payload (in-memory saver from Task 4's `strict_serde`).

- [ ] **Step 1: Write the failing tests** (`tests/test_graph_spec.py` for 1, 2, 8, 9; `tests/test_graph_build.py` for 3-7 and 10, with a `ScriptedEngine` fake: `core` = a real `Core` with one workflow, `decide_for` returns scripted actions, `perform` records calls and applies scripted row changes through `transitions`).
- [ ] **Step 2: Run to verify failure** → FAIL (`ModuleNotFoundError: switchboard.workflow.graph.spec`).
- [ ] **Step 3: Implement** as above (`state.py` ≈ 120 lines).
- [ ] **Step 4: Run tests**: `cd switchboard && uv run pytest tests/test_graph_spec.py tests/test_graph_build.py -q && uv run pytest -q` → PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/graph/spec.py switchboard/src/switchboard/workflow/graph/state.py switchboard/src/switchboard/workflow/graph/build.py switchboard/tests/test_graph_spec.py switchboard/tests/test_graph_build.py
git commit -m "feat(switchboard): M5 deliver/1 and review_stack/1 graphs routed by Core rows

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 8: `LangGraphExecutor`, app wiring, the capacity pre-check and the repair command

**Files:**
- Create: `switchboard/src/switchboard/workflow/graph/executor.py`, `switchboard/src/switchboard/workflow_cli.py`
- Modify: `switchboard/src/switchboard/workflow/engine.py` (fenced `# M5 Task 8`: `start_executors`, `saver_factory`, `start_waiting_step` pre-check), `switchboard/src/switchboard/app.py` (fenced: `build(saver_factory=None)`, lifespan), `switchboard/src/switchboard/cli.py` (fenced: `workflow_cli.add_parsers(sub)`)
- Test: `switchboard/tests/test_graph_executor.py`, `switchboard/tests/test_workflow_cli.py`

**Interfaces:**
- Consumes: Tasks 2-7; M4 Task 11a (`start_waiting_step`, `waiting_reason`'s `capacity.select_account(...)` call, `_Waiting`), M4 Task 8 (`RunManager` global slot check used by `_start`; reuse its helper rather than re-deriving), `app.build` (`app.py:85` on `switchboard-m4`) and its lifespan (`app.py:239`).
- Produces (`graph/executor.py`):

```python
"""LangGraphExecutor (M5 spec §5.2). Runs inside DeliveryEngine.advance's
per-workflow lock. Resumes a parked thread only when Core's wait key changed;
replays a pending node after a crash; starts from START otherwise."""

from __future__ import annotations

import logging
from typing import Any

from switchboard.workflow import records, transitions
from switchboard.workflow.executors import ExecutorNotBuilt, ExecutorUnavailable
from switchboard.workflow.graph import spec as gspec, state as st

log = logging.getLogger(__name__)
RECURSION_LIMIT = 50  # 2 x M4's MAX_STEPS_PER_ADVANCE


class LangGraphExecutor:
    name = "langgraph"

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.store = None  # set by start_executors after acceptance passes
        self._compiled: dict[str, Any] = {}

    async def start(self) -> None:  # the store is opened by acceptance (Task 5)
        return None

    async def stop(self) -> None:
        if self.store is not None:
            await self.store.close()
            self.store = None

    def _graph(self, name: str) -> Any:
        spec = gspec.GRAPHS.get(name or "")
        if spec is None:
            raise ExecutorNotBuilt(f"graph {name} is not in this daemon")
        if self.store is None:
            raise ExecutorUnavailable("the checkpoint store is not open")
        if name not in self._compiled:
            from switchboard.workflow.graph.build import compile_graph
            self._compiled[name] = compile_graph(spec, self.engine, self.store.saver)
        return spec, self._compiled[name]

    async def run(self, engine: Any, wf_id: str) -> None:
        from langgraph.errors import GraphRecursionError
        from langgraph.types import Command
        from switchboard.workflow.engine import Wait

        core = engine.core
        wf = records.get_workflow(core, wf_id)
        spec, graph = self._graph(wf.executor_version)
        thread = transitions.ensure_graph_thread(core, wf_id, graph=spec.name)
        cfg = {"configurable": {"thread_id": thread.thread_id},
               "recursion_limit": RECURSION_LIMIT}
        try:
            snap = await graph.aget_state(cfg)
        except Exception as exc:  # unreadable checkpoint: a new generation (E6)
            log.exception("workflow %s: checkpoint of %s unreadable", wf_id, thread.thread_id)
            thread = transitions.reset_graph_thread(core, wf_id, error=repr(exc))
            cfg["configurable"]["thread_id"] = thread.thread_id
            snap = await graph.aget_state(cfg)
        view = records.load_view(core, wf_id)
        action = engine.decide_for(view)
        if snap.interrupts:
            parked = snap.interrupts[0].value or {}
            if isinstance(action, Wait) and st.wait_key(view, action) == parked.get("key"):
                engine._waiting[wf_id] = action.reason
                return  # nothing Core recorded changed: no resume, no checkpoint (E8)
            graph_input: Any = Command(resume={"cause": "kick"})
        elif snap.next:
            graph_input = None  # a node was pending at a crash: replay it
        else:
            graph_input = st.initial_state(view, spec)
        try:
            await graph.ainvoke(graph_input, cfg, durability="sync")
        except GraphRecursionError:
            log.error("workflow %s did not settle within %d graph steps", wf_id,
                      RECURSION_LIMIT)
        after = await graph.aget_state(cfg)
        transitions.record_graph_position(core, wf_id, st.position_from(after))
        final = engine.decide_for(records.load_view(core, wf_id))
        if isinstance(final, Wait):
            engine._waiting[wf_id] = final.reason
        else:
            engine._waiting.pop(wf_id, None)

    async def history(self, wf_id: str, limit: int = 50) -> list[dict]:
        thread = records.graph_thread(self.engine.core, wf_id)
        if thread is None or self.store is None:
            return []
        spec, graph = self._graph(thread.graph)
        cfg = {"configurable": {"thread_id": thread.thread_id}}
        return [st.position_from(s) async for s in graph.aget_state_history(cfg, limit=limit)]

    def describe(self, engine: Any, wf: records.Workflow) -> dict:
        thread = records.graph_thread(engine.core, wf.id)
        return {"name": "langgraph", "version": wf.executor_version,
                "thread": thread}

    def capacity_blocked(self, task: Any) -> Any:
        """Spec §5.3: a _Waiting when no account or global slot can take the
        open waiting_capacity step now; None to let M4's path try."""
        from switchboard.core import capacity
        from switchboard.core.runs import _Waiting

        engine = self.engine
        wf = records.workflow_for_task(engine.core, task.id)
        step = records.open_step(engine.core, wf.id) if wf else None
        if step is None or step.state != "waiting_capacity":
            return None
        runtime = engine.queued_runtime(task)  # M4 guard method (persona of the step)
        persona = engine.step_persona(wf, step)  # the persona M4's queued_runtime reads
        if not engine.manager.has_free_slot():  # M4 Task 8's global-slot helper
            return _Waiting(runtime, "slot")
        picked = capacity.select_account(
            engine.core, runtime, persona.preferred_accounts,
            skip_percent=engine.config.settings.usage_skip_percent,
            exclude=engine.builder_accounts(wf.id) if step.kind == "review" else frozenset())
        return None if picked.account is not None else _Waiting(runtime, "account")
```

(`engine.step_persona`, `manager.has_free_slot` and the `select_account(...).account` field stand for whatever M4 Tasks 8/11a named the persona lookup, the global-slot check and the selection result; use those names, add a thin fenced helper only if none is public, and record it. If `langgraph.errors.GraphRecursionError` moved in the pinned version, import it from where `langgraph` 1.0.10 defines it; the contract test in Task 1 can pin the import path.)

- Produces (engine, fenced `# M5 Task 8`):
  - `saver_factory` attribute (from `build()`; tests inject `CrashingSaver`).
  - `async start_executors()`: always runs `acceptance.run_acceptance(checkpoint_path(settings), store_factory=partial(CheckpointStore.open, saver_factory=self.saver_factory))` (bounded 10 s); records one `executor.acceptance` event; sets `executor_status["langgraph"]`; on success builds the `LangGraphExecutor` with the open store into `self._executors["langgraph"]`; on an `ImportError` of the whole graph package records a failed status with the reason. Never raises (a broken LangGraph never stops the daemon).
  - `start_waiting_step(task)`: when the task's workflow is LangGraph, ask `executor.capacity_blocked(task)` first and return its `_Waiting` without touching the step; otherwise M4's path unchanged.
- Produces (`app.py`, fenced): `build(..., saver_factory=None)` stores it on the engine; lifespan: `await engine.start_executors()` after `await manager.recover()` and before `engine.recover()`; `engine.stop()` (already awaited at shutdown) closes the store.
- Produces (`workflow_cli.py`): `switchboard workflow executor <wf_id> python [--config <dir>]` → `transitions.set_executor(core, wf_id, to="python", by="operator")` on the CLI's own Core connection (as `task add` does), printing "workflow <id> now runs on the python executor; the daemon picks it up on its next kick (within 10 s)"; exit 2 with the reason for a Python workflow, an unknown id or `to` other than `python`.

Failure modes to pin (real Core + `RunManager` + `FakeRuntime` through M4's `world` fixture with `delivery.executor: langgraph`, a real checkpoint store in `tmp_path`): (1) a LangGraph delivery reaches the plan gate with one plan run, one `graph_threads` row, the thread parked at `await_outcome` with the question id in its payload; (2) ten kicks with nothing changed write no checkpoint (`aget_state_history` length unchanged) and no Core row; (3) answering the gate resumes once and starts one build run; (4) a node pending at a simulated crash (a node raising `SimulatedCrash` once) is replayed by the next kick with `None` input and the effect happens once; (5) an unreadable checkpoint (the `checkpoints` row's blob overwritten with junk by raw SQL on the checkpoint file) → generation 2, the old rows still in the file, the workflow continues; (6) a Python workflow kicked in the same daemon never gets a `graph_threads` row and its rows match a Python-only run; (7) acceptance failing at startup: the LangGraph workflow's `waiting_reason` is "the langgraph executor is not available: …", no step failed, a new admission is Python with the reason; `workflow executor <wf> python` then lets it finish; (8) a capacity wait for a LangGraph review step: `start_waiting_step` returns `_Waiting` with no CAS and no checkpoint while the only Codex account cools; (9) `GraphRecursionError` is logged and the next kick continues; (10) `engine.stop()` closes the store and a rebuilt app reopens it.

- [ ] **Step 1: Write the failing tests** (`tests/test_graph_executor.py`, one per failure mode; `tests/test_workflow_cli.py` for the command's three refusals and its success).
- [ ] **Step 2: Run to verify failure** → FAIL.
- [ ] **Step 3: Implement** as above.
- [ ] **Step 4: Run tests**: `cd switchboard && uv run pytest tests/test_graph_executor.py tests/test_workflow_cli.py tests/test_executors.py tests/test_app.py -q && uv run pytest -q && SWITCHBOARD_E2E_EXECUTOR=langgraph uv run pytest tests/e2e/test_m4_harness_smoke.py -q` → PASS (the smoke test needs Task 10's env switch; until then run it with `World(..., delivery={"executor": "langgraph"})` in a scratch test and record the result).
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/graph/executor.py switchboard/src/switchboard/workflow_cli.py switchboard/src/switchboard/workflow/engine.py switchboard/src/switchboard/app.py switchboard/src/switchboard/cli.py switchboard/tests/test_graph_executor.py switchboard/tests/test_workflow_cli.py
git commit -m "feat(switchboard): M5 LangGraph executor: resume on Core changes, replay after crashes, repair to python

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 9: API: executor read models and the graph endpoint

**Files:**
- Create: `switchboard/src/switchboard/workflow/graph/observe.py`, `switchboard/src/switchboard/web/executor_api.py`
- Modify: `switchboard/src/switchboard/web/models.py`, `switchboard/src/switchboard/web/workflow_api.py` (fill `DeliveryOut.executor`), `switchboard/src/switchboard/web/stack_api.py` (`review_out` gains `executor`), `switchboard/src/switchboard/web/api.py` (`include_router(executor_router(engine))`), `switchboard/web-ui/openapi.json`, `switchboard/web-ui/src/api/schema.d.ts` (regenerated)
- Test: `switchboard/tests/test_api_executor.py`

**Interfaces:**
- Consumes: Task 8 (`engine._executors`, `executor_status`, `LangGraphExecutor.history`), Task 2 (`records.graph_thread`), Task 7 (`spec.GRAPHS`), M4 Task 17 (`DeliveryOut`, the function that builds it), M4b Task 12 (`review_out`).
- Produces (`web/models.py`, fenced):

```python
# M5 Task 9
class WaitingOnOut(BaseModel):
    reason: str
    step_id: str | None = None
    question_id: str | None = None


class ExecutorOut(BaseModel):
    name: Literal["python", "langgraph"]
    version: str | None = None          # "deliver/1"
    reason: str | None = None           # from workflow.admitted (why this executor)
    available: bool = True
    thread_id: str | None = None
    node: str | None = None
    next: list[str] = []
    waiting_on: WaitingOnOut | None = None
    invocations: int = 0
    diverged: int = 0
    updated_at: str | None = None


class GraphNodeOut(BaseModel):
    name: str
    kind: Literal["phase", "await", "failure", "finish"]
    edges: list[str]


class GraphPointOut(BaseModel):
    node: str | None
    step_id: str | None
    checkpoint_id: str | None
    next: list[str]


class GraphOut(BaseModel):
    graph: str
    nodes: list[GraphNodeOut]
    position: ExecutorOut
    history: list[GraphPointOut]        # newest first, at most 50


class AcceptanceCheckOut(BaseModel):
    name: str
    ok: bool
    detail: str
    fix: str = ""


class ExecutorStatusOut(BaseModel):
    setting: Literal["python", "langgraph"]
    new_admissions: Literal["python", "langgraph"]
    reason: str
    acceptance: list[AcceptanceCheckOut]
    checkpoint_bytes: int | None = None
# end M5 Task 9
```

`DeliveryOut.executor: ExecutorOut | None = None` (defaulted, so the M4 shape stays valid).

- Produces (`web/executor_api.py`): `executor_router(engine) -> APIRouter` with `GET /api/executor` → `ExecutorStatusOut` and `GET /api/workflows/{wf_id}/graph` → `GraphOut` (404 for an unknown workflow; for a Python workflow `graph` is `"python"`, `nodes` the recipe's phases from `DELIVER_V1`/`STACK_V1` for display, `history: []`). Both `async def`, behind `require_login` + `require_same_origin` like every M4 router.

Failure modes to pin: (1) a Python delivery's `delivery.executor` is `{name: python, version: null, reason: "setting"}` and no checkpoint is read (patch `LangGraphExecutor.history` to fail the test if called); (2) a LangGraph delivery at the plan gate shows `node: await_outcome`, `waiting_on.question_id` = the gate's id, `diverged: 0`; (3) `/graph` lists the seven phases and the three special nodes in order, with declared edges, and at most 50 history points; (4) an unavailable executor shows `available: false` and the reason; (5) `/api/executor` shows the setting, what new admissions get and why, and every acceptance check; (6) the OpenAPI document is regenerated and `tests/test_openapi.py` passes; (7) the routes refuse a cross-origin request like every other route.

- [ ] **Step 1: Write the failing tests** (`tests/test_api_executor.py`, M4's `world` fixture through `TestClient`).
- [ ] **Step 2: Run to verify failure** → FAIL.
- [ ] **Step 3: Implement** (`observe.py` ≈ 120 lines: `executor_out(engine, wf)`, `graph_out(engine, wf_id)`, `executor_status(engine)`), then `uv run switchboard openapi --out web-ui/openapi.json && (cd web-ui && npm run gen:api)`.
- [ ] **Step 4: Run tests**: `cd switchboard && uv run pytest tests/test_api_executor.py tests/test_openapi.py tests/test_api_workflow.py -q && uv run pytest -q && (cd web-ui && npm test && npm run build)` → PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/graph/observe.py switchboard/src/switchboard/web switchboard/web-ui/openapi.json switchboard/web-ui/src/api/schema.d.ts switchboard/tests/test_api_executor.py
git commit -m "feat(switchboard): M5 executor and graph read models in the API

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 10: M5 E2E harness: executor switch, crash hooks, socket guard, companion artifacts

**Files:**
- Create: `switchboard/tests/e2e/m5_harness.py`, `switchboard/tests/fakes/crash.py`
- Modify: `switchboard/tests/e2e/m4_harness.py` (fenced `# M5 Task 10`)
- Test: `switchboard/tests/e2e/test_m5_harness_smoke.py`

**Interfaces:**
- Consumes: M4 Task 18 (`World`, `World.start/restart/stop`, `Agents`, `write_artifact`, `Transcript` aliasing, `snapshot`), M4L/M4b harness subclasses (pass `**kw` to `World`), Task 8 (`build(saver_factory=…)`), Task 4 (`CheckpointStore`), the fake `gh` runner and `gitops.push_sha`.
- Produces (`tests/fakes/crash.py`):

```python
"""Simulated crashes for M5 E2E (spec §11, E19). A SimulatedCrash is a
BaseException: Switchboard's nodes and loops catch Exception only, so it ends
the kicked advance task exactly where a SIGKILL would have, with nothing after
it written. The test then calls World.restart()."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


class SimulatedCrash(BaseException):
    pass


class CrashArm:
    """One-shot: fires the first time `when()` is true at its hook, then disarms."""

    def __init__(self, where: str, when: Callable[[], bool] = lambda: True) -> None:
        self.where, self.when, self.fired = where, when, False

    def check(self, where: str) -> None:
        if not self.fired and where == self.where and self.when():
            self.fired = True
            raise SimulatedCrash(where)


def crashing_saver_factory(arm: CrashArm) -> Callable[..., Any]:
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    class CrashingSaver(AsyncSqliteSaver):
        async def aput(self, config, checkpoint, metadata, new_versions):
            arm.check("aput")  # before the checkpoint is written
            return await super().aput(config, checkpoint, metadata, new_versions)

        async def aput_writes(self, config, writes, task_id, task_path=""):
            arm.check("aput_writes")
            return await super().aput_writes(config, writes, task_id, task_path)

    return CrashingSaver
```

(Match `aput_writes`'s signature to the pinned `langgraph-checkpoint-sqlite`; the contract test of Task 1 can assert it.)

- Produces (`m4_harness.py`, fenced): `World.__init__(..., executor: str | None = None, crash: CrashArm | None = None)`: `executor or os.environ.get("SWITCHBOARD_E2E_EXECUTOR") or "python"` written into `delivery.executor`; `crash` armed for the app's `saver_factory` and kept across `restart()` (disarmed after firing); `World.executor`; `write_artifact(name)`: under `langgraph` the Core artifact is **always compared, never rewritten** (even with `SWITCHBOARD_UPDATE_ARTIFACTS=1`), and the companion is written through `m5_harness.write_companion(world, name)`.
- Produces (`m5_harness.py`): `install_socket_guard(monkeypatch) -> list[str]` (patches `socket.socket.connect`/`connect_ex` and `socket.create_connection`; loopback and `AF_UNIX` pass, anything else is recorded and refused with `OSError`); `arm(world, point) -> CrashArm` for R1-R9 (the hooks of the table below, installed with `monkeypatch` on the world's engine and modules); `crashed(world) -> bool`; `effects(world) -> dict` (`runs_per_step` (counts per step attempt), `candidates`, `remote_updates` (the bare remote's reflog entries for `sb/<task>`), `prs` (fake gh list length), `notices` ("PR opened" rows), `outputs_accepted`, `diverged`); `graph_trace(world) -> list` (from `graph_threads` and `aget_state_history`: distinct `(node, step alias, action)` in order); `write_companion(world, name)` → `tests/e2e/artifacts/m5_graph/<name>.graph.e2e.json` (`trace`, `interrupts` (question aliases and wait reasons), `diverged`, `outbound_connections`), compared unless `SWITCHBOARD_UPDATE_ARTIFACTS=1`.

Crash points (spec §4.3):

| point | hook | `when` |
|---|---|---|
| R1 | wrap `engine.manager.start_step`: call the original, then `arm.check("start_step")` | the step is `plan` |
| R2 | `CrashingSaver.aput` | the build step `succeeded` and a `freeze` step exists |
| R3 | `CrashingSaver.aput` | a candidate row exists |
| R4 | wrap `gitops.push_sha`: call the original (the remote moved), then check | always |
| R5 | wrap `github_pr.gh_login`: check before the original | the push op is `succeeded` |
| R6 | wrap the fake gh runner: after a `pr create` invocation returned, check | always |
| R7 | wrap `engine.finish_delivered`: check before the original | the workflow is `delivered` |
| R8 | `CrashingSaver.aput` | the plan gate question is answered and the build step is `pending` |
| R9 | `CrashingSaver.aput_writes` | a candidate row exists |

Failure modes to pin (the smoke test): (1) `World(executor="langgraph")` boots, the startup acceptance passes, a delivery reaches the plan gate, `graph_threads` has one row; (2) the socket guard records nothing during that run and refuses a deliberate `socket.create_connection(("192.0.2.1", 80))`; (3) an armed R3 crash fires once, `crashed(world)` is true, `World.restart()` reopens the same checkpoint file and the delivery continues; (4) two runs produce byte-identical artifacts and companions.

- [ ] **Step 1: Write the smoke test** (`tests/e2e/test_m5_harness_smoke.py`) → run red.
- [ ] **Step 2: Implement** (≈ 300 lines).
- [ ] **Step 3: Run twice**: `cd switchboard && SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest tests/e2e/test_m5_harness_smoke.py -q && uv run pytest tests/e2e/test_m5_harness_smoke.py -q && uv run pytest tests/e2e -q` → PASS; M4/M4L/M4b artifacts unchanged.
- [ ] **Step 4: Commit**

```bash
git add switchboard/tests/e2e/m5_harness.py switchboard/tests/fakes/crash.py switchboard/tests/e2e/m4_harness.py switchboard/tests/e2e/test_m5_harness_smoke.py switchboard/tests/e2e/artifacts/m5_harness_smoke.e2e.json switchboard/tests/e2e/artifacts/m5_graph
git commit -m "test(switchboard): M5 E2E harness: executor switch, crash points, socket guard, graph companions

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 11: Dashboard: executor chip, graph panel, settings

**Files:**
- Create: `switchboard/web-ui/src/components/ExecutorChip.tsx`, `GraphPanel.tsx`, `ExecutorSettings.tsx` and `*.test.tsx`
- Modify: `switchboard/web-ui/src/api/types.ts`, `api/queries.ts` (`useWorkflowGraph(wfId)`, `useExecutorStatus()`), `pages/TaskDetail.tsx` (chip in the timeline header; panel collapsed under it), `pages/StackReviewPage.tsx` (chip), `pages/Settings.tsx` (executor section)

Behaviour (spec §10): the chip reads `delivery.executor` (no extra request): "Python", or "LangGraph · deliver/1 · at review · waiting: agent working"; amber with a count when `diverged > 0`; red "LangGraph unavailable: <reason>" when `available` is false. The panel (collapsed by default; one `useWorkflowGraph` request when opened) lists the phases in recipe order with the current node highlighted (`aria-current="step"`), then `await_outcome` with its reason and question link, then the last ten history points; on a phone it is a vertical list with no horizontal scroll. Settings shows the setting, what new admissions get and why, and the acceptance table with each fix line as text. No `dangerouslySetInnerHTML`; agent or GitHub text is not shown here.

Failure modes to pin (vitest + testing-library with `mockApi`): (1) a Python delivery renders "Python" and makes no `/graph` request; (2) the panel highlights the current node and shows the waiting question link; (3) `diverged` shows the warning; (4) an unavailable executor renders the reason; (5) the settings table renders a failed check's fix; (6) at a 360 px viewport the panel does not widen the page (`scrollWidth <= clientWidth` in jsdom layout stubs is not reliable: assert the CSS class that stacks vertically and leave the real check to Task 16).

- [ ] **Step 1: Write the failing component tests** → `cd switchboard/web-ui && npm test` FAIL.
- [ ] **Step 2: Implement.**
- [ ] **Step 3: Run**: `npm test && npm run build` → PASS.
- [ ] **Step 4: Commit**

```bash
git add switchboard/web-ui/src
git commit -m "feat(switchboard): M5 dashboard executor chip, graph panel and executor settings

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 12: E2E parity: M4, M4L and M4b scenarios under LangGraph

**Files:**
- Modify (turn the stub green): `switchboard/tests/e2e/test_m5_parity_smoke.py`
- Create (generated, committed): `switchboard/tests/e2e/artifacts/m5_graph/*.graph.e2e.json` (one per M4/M4L/M4b scenario)
- Modify only if the parity pass exposes a bug: M5 code (never an M4/M4L/M4b artifact)

The parity pass (spec §11.1): `cd switchboard && SWITCHBOARD_E2E_EXECUTOR=langgraph uv run pytest tests/e2e/test_m4_*.py tests/e2e/test_m4l_*.py tests/e2e/test_m4b_*.py -q`. Every scenario must compare equal to its committed `m4_*`/`m4l_*`/`m4b_*` artifact (the harness never rewrites them under LangGraph) and write a stable companion. A difference is an M5 bug: find the node or kick that changed what Core recorded, fix M5, never the artifact. Python-specific assertions inside an M4 scenario (if any test reads `engine._waiting` or similar internals) are adapted in that scenario's file in a fenced block, and listed in the execution record.

`test_m5_parity_smoke.py` (in the default single-pass suite): runs M4's `test_m4_delivery` world function and M4b's correct-stack world (`test_m4b_stack_review`) with `executor="langgraph"` by importing their world-building helpers, and asserts both Core artifacts match and both companions show `diverged: 0` and `outbound_connections: []`.

Failure modes the pass exposes: a graph that starts a step twice on a duplicate `run_idle`; a resume that skips a follow-up for a rejected output; a capacity wait that orders the FIFO queue differently; an M4b `StackKind.finish` reached twice; an M4L write-back derived twice; Telegram texts in a different order; a restart scenario (M4 8, 9; M4b recovery; M4L resilience) that leaves a LangGraph thread parked on a stale wait.

- [ ] **Step 1: Replace the stub body**; run the parity pass red; fix M5 until green.
- [ ] **Step 2: Generate companions twice**: `SWITCHBOARD_UPDATE_ARTIFACTS=1 SWITCHBOARD_E2E_EXECUTOR=langgraph uv run pytest tests/e2e/test_m4_*.py tests/e2e/test_m4l_*.py tests/e2e/test_m4b_*.py -q` then the same without the update flag; `git diff --stat tests/e2e/artifacts` shows only `m5_graph/` files.
- [ ] **Step 3: Commit** (`test(switchboard): M5 parity: M4, M4L and M4b scenarios under LangGraph`).

---

### Task 13: E2E restart points R1-R9

**Files:**
- Modify (turn the stub green): `switchboard/tests/e2e/test_m5_restart_points.py`; create `artifacts/m5_restart_points.e2e.json`

For each point (Task 10's table): `World(tmp_path, monkeypatch, executor="langgraph")`, `m5_harness.arm(world, point)`, drive the delivery as `m4_delivery` does (plan → approve → build → validate → review approved → publish) until `crashed(world)`; `World.restart()`; drive the rest; then assert with `effects(world)`: one run per step attempt (R1: the plan run was resumed, `FakeRuntime.started` has one plan entry), one accepted output per step, one candidate, exactly one update of `sb/<task>` on the bare remote (R4: the push op `succeeded` with `adopted: true`), one PR (R6: `adopted: true`), one "PR opened" row and Telegram message (R7), one build run after the answer (R8), workflow `delivered`, task `done`, `diverged == 0`, `outbound_connections == []`. The artifact holds one entry per point: `{point, fired_at, runs_per_step, candidates, remote_updates, prs, notices, receipt_adopted, final}` (ids and SHAs aliased).

Failure modes: listed in the stub's docstring (Task 0).

- [ ] Steps as in Task 12 (replace the stub, run red, fix M5, generate twice, commit `test(switchboard): M5 E2E restart points with no duplicate effects`).

---

### Task 14: E2E executor pinning, question bridge and capacity

**Files:**
- Modify (turn the stubs green): `switchboard/tests/e2e/test_m5_executor_pinning.py`, `test_m5_questions.py`, `test_m5_capacity.py`; create their artifacts

Scenario 2 - **executor pinning** (`m5_executor_pinning`, B7, §7): world 1 starts with `delivery.executor: python`; admits A, drives it to its build; creates draft C; rewrites `switchboard.yaml` with `executor: langgraph` and `World.restart()`; admits B and starts C; restarts again while B's review runs; finishes all three: A's workflow `executor == "python"` with no `graph_threads` row; B and C `langgraph`, `deliver/1`, one thread each; one PR each; `workflow.admitted` events carry the reasons. World 2: B admitted under LangGraph, then the restart happens with `deps.require_langgraph` patched to raise `ImportError`: B's task detail shows `executor.available: false` and the reason, no step failed, no question raised; A (Python) finishes; a new D is admitted with `executor: python` and reason `langgraph unavailable: import: …`; `main(["workflow", "executor", B, "python", "--config", …])` → B finishes under Python with one PR and its graph thread kept.

Scenario 3 - **question bridge** (`m5_questions`, B6, §2.3): the plan gate parks the thread at `await_outcome` with the gate's question id; a stale approve (an older plan version after an operator edit) is 409 and the checkpoint count and position are unchanged; the orchestrator's `answer_question` on the gate is refused, unchanged; `world.engine._executors["langgraph"].run` called directly (a forged kick) with nothing changed is a no-op; Approve resumes and starts exactly one build run; later, the cap question under LangGraph: world A `one_more_cycle` → correction build; world B `manual` → workflow `manual`, task `draft`, the thread ends at `END`, `/queue` accepted; world C `cancel` → `END`, task `cancelled`.

Scenario 5 - **capacity** (`m5_capacity`, E8): the review step waits on a cooling Codex account; the clock advances three simulated hours in ten-minute ticks with the queue pump running: the checkpoint count does not change and no event is written for the step; the cooldown ends → the review starts on `codex-a`; one review run.

- [ ] Steps as in Task 12 (commit `test(switchboard): M5 E2E executor pinning, question bridge and capacity waits`).

---

### Task 15: E2E checkpoints, backup/restore and the stack-review graph

**Files:**
- Modify (turn the stubs green): `switchboard/tests/e2e/test_m5_checkpoints.py`, `test_m5_stack_graph.py`; create their artifacts

Scenario 4 - **checkpoints and backup** (`m5_checkpoints`, B8, §9): (a) stop mid-validation, rename the checkpoint file aside (`os.rename`, kept), start: acceptance creates a fresh file, the thread starts from `START`, every node until the open step does nothing, one candidate, one PR; (b) overwrite one thread's newest checkpoint blob with junk (raw SQL on the checkpoint file while stopped): generation 2 (`wf…:g2`), the old rows still in the file, one PR; (c) replace the whole file with random bytes: acceptance fails (`checkpoint file`), the LangGraph delivery waits with the move-aside fix, `switchboard doctor` prints the FAIL line (Task 5), `workflow executor <wf> python` → one PR; (d) `main(["backup", …])` while the delivery waits for review; continue to the PR; stop; move the live pair aside; restore the backup pair; start: the delivery re-runs review and publication from Core, the push is adopted (`ls-remote` shows the SHA), the PR is adopted (`gh pr list`), exactly one PR and one remote update in total; the manifest's sha256s match the restored files.

Scenario 6 - **stack review under LangGraph** (`m5_stack_graph`, B2): M4b's `StackWorld(executor="langgraph")` with the default three-PR stack plus an agent-config file in PR 12: `stack_gate` → allow → `review_pr` ×3 → `review_combined` → finish (`completed`, one "review ready" notice); a restart armed with `CrashingSaver.aput` when `review_pr` 2's output is accepted: one run per PR after the restart; the artifact equals M4b's facts for findings and records `forbidden_gh_calls: []`, `remote_refs_unchanged: true`, `diverged: 0`.

- [ ] Steps as in Task 12 (commit `test(switchboard): M5 E2E checkpoint loss, backup and restore, and the stack-review graph`).

---

### Task 16: Browser flow: the graph on the task page

**Files:**
- Create: `switchboard/tests/e2e/m5_server.py` (like `m4_server.py`: a `World(executor="langgraph")` behind the built dashboard, with M4's `/_test/agent/*` controls), `switchboard/web-ui/e2e/m5.spec.ts`, `switchboard/web-ui/playwright.m5.config.ts`
- Modify: `switchboard/web-ui/package.json` (`"e2e:m5": "npm run build && playwright test -c playwright.m5.config.ts"`)
- Create (generated, committed): `switchboard/tests/e2e/artifacts/m5_browser.e2e.json`; screenshot `m5-graph.png` and the trace in `web-ui/test-results/m5/` (git-ignored), listed in the execution record

Flow: create a delivery from the dashboard chat ("deliver: …"); plan; approve on the phone viewport; build; the task page (desktop) shows the chip "LangGraph · deliver/1"; open the panel: `review` highlighted after the build and validation, `await_outcome` "agent working"; screenshot `m5-graph.png`; Settings shows the acceptance table with every check passed; on the phone viewport the panel does not widen the page (`document.documentElement.scrollWidth <= innerWidth`); finish the review; the chip says "at finish" and the PR link is in "Ready to inspect". `POST /_test/finish` writes the artifact (visible texts per step).

- [ ] Steps as in M4 Task 24 (spec first, run red, fix, run twice with and without `SWITCHBOARD_UPDATE_ARTIFACTS=1`, then `npm run e2e` and `npm run e2e:m4` still green; commit `test(switchboard): M5 browser flow: the LangGraph position on the task page`).

---

### Task 17: Docs, config example, roadmap and execution record

**Files:**
- Modify: `switchboard/README.md` (Workflow executor: what LangGraph changes and what it does not, the setting, the acceptance checks, the repair command, `switchboard backup`), `switchboard/deploy/README.md` (dependencies and their licences; **offline install** with the wheelhouse commands of spec §6.3; **upgrade order**: `switchboard backup` first, then the code and environment, then restart, then `switchboard doctor`; **Backup and recovery**: what `switchboard backup` copies and excludes, the restore steps (stop, move aside, copy back, start), "any pair is restorable; checkpoints first"; the doctor lines `langgraph`, `langgraph tracing`, `graph checkpoints`, `executor`, `graph threads`; "remove `LANGSMITH_*`/`LANGCHAIN_*` from `/etc/switchboard/env`"), `switchboard/config.example/switchboard.yaml` (commented `delivery.executor` and `delivery.graph_checkpoints`)
- Modify: `docs/superpowers/specs/2026-10-01-switchboard-roadmap.md` (M5 as built), `docs/superpowers/plans/README.md` (the execution record link)
- Create: `docs/superpowers/plans/2026-10-04-switchboard-m5-langgraph-execution.md`, `switchboard/tests/test_docs_m5.py`, `switchboard/tests/live/test_m5_live.py` (opt-in `-m live`)

Docs guards (the failing tests):

```python
# switchboard/tests/test_docs_m5.py
from pathlib import Path

from switchboard.config import DeliverySettings
from switchboard.workflow.graph import deps

ROOT = Path(__file__).resolve().parents[1]


def test_config_example_documents_the_executor_keys():
    text = (ROOT / "config.example" / "switchboard.yaml").read_text()
    for key in ("executor:", "graph_checkpoints:"):
        assert key in text, key
    assert {"executor", "graph_checkpoints"} <= set(DeliverySettings.model_fields)


def test_deploy_readme_covers_backup_offline_install_and_doctor():
    text = (ROOT / "deploy" / "README.md").read_text()
    for needle in ("switchboard backup", "graph-checkpoints.sqlite", "move it aside",
                   "--find-links wheelhouse", "uv export --frozen", "langgraph tracing",
                   "graph checkpoints", "graph threads", "LANGSMITH_API_KEY",
                   "switchboard workflow executor", *deps.PINS.values()):
        assert needle in text, needle


def test_readme_names_the_default_and_the_repair():
    text = (ROOT / "README.md").read_text()
    for needle in ("delivery.executor", "python", "langgraph", "acceptance",
                   "switchboard workflow executor"):
        assert needle in text, needle
```

The live checklist (`tests/live/test_m5_live.py`, opt-in; results recorded in the execution record with real output, never invented): (a) on the host after the deploy, `switchboard doctor` shows `langgraph`, `langgraph tracing`, `graph checkpoints`, `executor`, `graph threads` all PASS; (b) `switchboard backup --out /var/backups/switchboard` against the real state dir, then `sqlite3 <copy> 'PRAGMA integrity_check'` on both files; (c) with `delivery.executor: langgraph`, one real delivery to a scratch repo, with `systemctl restart switchboard` while the review runs: one PR; (d) `systemctl kill -s KILL switchboard` during publication of a second scratch delivery, then start: one PR (the in-process crash simulation's real counterpart, E19).

Execution record (same shape as M3c/M4): branch and commits per wave, method, what was built per task, every adaptation to the merged M4/M4L/M4b names ("the code wins"), the resolved `langgraph-checkpoint-sqlite` pin and the transitive licence list, the parity pass result, review findings and the fix wave, the live checklist results, open items (the default executor, checkpoint pruning), and the post-implementation cleanup proposal (propose what to delete; delete only after approval).

- [ ] **Step 1: Write the failing docs guards**; `uv run pytest tests/test_docs_m5.py -q` → FAIL.
- [ ] **Step 2: Write the docs** (command-first, short).
- [ ] **Step 3: Final verification** (from `switchboard/`): `uv run pytest -q && uv run ruff check . && uv run ruff format --check .`; the parity pass `SWITCHBOARD_E2E_EXECUTOR=langgraph uv run pytest tests/e2e/test_m4_*.py tests/e2e/test_m4l_*.py tests/e2e/test_m4b_*.py -q`; `uv run pytest tests/e2e -q` twice (artifacts stable); `cd web-ui && npm test && npm run build && npm run e2e && npm run e2e:m4 && npm run e2e:m5`; `cd .. && uv run switchboard openapi --out /tmp/m5-openapi.json && diff /tmp/m5-openapi.json web-ui/openapi.json` (no output).
- [ ] **Step 4: Commit**

```bash
git add switchboard/README.md switchboard/deploy/README.md switchboard/config.example switchboard/tests/test_docs_m5.py switchboard/tests/live/test_m5_live.py docs/superpowers/specs/2026-10-01-switchboard-roadmap.md docs/superpowers/plans/README.md docs/superpowers/plans/2026-10-04-switchboard-m5-langgraph-execution.md
git commit -m "docs(switchboard): M5 executor docs, backup and recovery, roadmap and execution record

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

## Spec points found inexact against the code, and how this plan resolves them

1. **The M4 engine is not on disk yet** (`switchboard-m4` at `ceeab3d` has no `workflow/engine.py`). The plan names M4 Task 11a's interfaces (`advance`, `_perform`, `_fail_unexpected`, `MAX_STEPS_PER_ADVANCE`, `_locks`, `_waiting`, `RECIPE`, the action classes) and M5 starts only after M4, M4L and M4b merge; differences are adapted and recorded ("the code wins").
2. **M4b inlined its kind dispatch in `advance`**; both executors need it, so Task 3 extracts it as `decide_for` (same behaviour, fenced).
3. **`create_workflow_tx` writes no executor** (`transitions.py:70`; the column defaults to `'python'`), and the roadmap wants the executor fixed at admission: Task 2 writes it in `admit_tx`'s compare-and-set, not at creation.
4. **`Workflow.from_row` splats every column** (`records.py:70`): `executor_version` is added as a defaulted last field in the same commit as the migration (the M4 plan's point 2, again).
5. **The queue pump retries every 10 s** (`app.py:42` `TICK_SECONDS`, `runs.py:781` `pump_queue` → `start_waiting_step`): a naive graph resume per tick would write checkpoints every 10 s for a capacity wait; Task 8 adds the wait-key no-op and the capacity pre-check (E8).
6. **LangGraph runs sync nodes in a thread pool** (pinned by Task 1's contract test): with M4's "SQLite never leaves the loop" rule, every node and the router must be `async def` (E23).
7. **There is no backup procedure in the deploy README today**: Task 6 adds `switchboard backup` and Task 17 the recovery section, covering Core and the checkpoint file together.
8. **The roadmap says "MIT-licensed library only"**, but LangGraph's transitive set includes Apache-2.0 and BSD wheels: the plan reads this as "the LangGraph pieces are MIT and nothing Elastic-licensed or server-side is installed", with a permissive allowlist for transitive wheels (E13), enforced by Task 1's guard.
9. **`langgraph-checkpoint-sqlite`'s exact version** was not available offline while planning (only `langgraph` 1.0.10 and `langgraph-checkpoint` 4.0.1 were in the local wheel cache): Task 1 resolves and records it.

## Decisions made in this plan (not fixed by the spec)

- **E2E stubs land in wave 0** (Task 0), before any M5 code, as `xfail(strict=True)`.
- **The contract test pins library behaviour, not just versions** (Task 1): a failing contract after an upgrade is a design change, not a test to edit.
- **Acceptance always runs at startup**, whatever the setting, so the operator sees "LangGraph would work here" before flipping the setting; it creates the checkpoint file (Task 8).
- **The terminal-workflow shortcut in `advance`** keeps graph threads from being opened for finished workflows (Task 3).
- **`graph_threads.position` is updated after each invocation, not per node** (Task 8); per-node history comes from the checkpointer on demand (`/graph`, Task 9).
- **The repair command is CLI-only** (Task 8): a host-side recovery for a broken install, not a dashboard action.
- **Under LangGraph the harness never rewrites a Core artifact**, even with the update flag (Task 10), so parity cannot be "fixed" by regenerating.
- **Crash hooks are one-shot and survive `restart()` disarmed** (Task 10).
- **The browser flow gets its own config and server** (`playwright.m5.config.ts`, `m5_server.py`), next to M2b's and M4's (Task 16).
- **SIGKILL crashes are a live-checklist item only** (Task 17 (d)); E2E uses in-process `SimulatedCrash` (E19).

## Self-review

**Spec coverage.** §1 executor seam → T3 (and T2's `admit_tx`); §2 graph design: nodes, router, `await_outcome`, state, the two specs, divergence → T7; resumption and the wait key → T7, T8; §3 checkpointer, concurrency, serializer, threads and generations → T1 (contract), T4, T8; §4 idempotency table and the dangerous points R1-R11 → T3/T7 (performers reused), T13 (R1-R9), T15 (R10, R11 through the restore); §5 kicks, `run`, same-wait no-op, capacity pre-check → T8, T14; §6 pins, licences, footprint, tracing, offline install → T1, T5, T17; §7 setting, admission choice, pinning across upgrades, repair, acceptance, rollout → T2, T3, T5, T8, T14, T17; §8 migration and configuration → T2; §9 backup, restore, doctor, growth → T4, T5, T6, T15, T17; §10 observability → T9, T11, T16; §11 E2E: parity → T12, scenarios 1-6 → T13, T14, T15 (stubs T0), browser → T16, live → T17; §12 risks → Global Constraints, the contract test, the doctor; E1-E24 → the tasks named in the spec's table.

**Placeholder scan.** No "TBD" or "similar to Task N". Two deliberate holes, each with its resolution rule: the `langgraph-checkpoint-sqlite` version (resolved and recorded in Task 1, Step 1) and the M4/M4L/M4b names that do not exist on disk yet (named after their plans; "the code wins", recorded in the execution record). Code is given for every load-bearing part: dependency rules, the contract tests, the migration, the transitions, the executor protocol and `PythonExecutor`, the engine edits, the admission choice, the checkpoint store, the graph specs, the builder (nodes, `await_outcome`, router), the LangGraph executor including the capacity pre-check, the API models, the crash harness and the docs guards. Tasks 5, 6, 9 and 11 give their behaviour as numbered failure modes with exact messages rather than full code because they follow existing patterns (doctor lines, CLIs, routers, components) named with their files.

**Type consistency.** `ExecutorChoice(executor, version, reason)` (T3) feeds `admit_tx(executor=, executor_version=, executor_reason=)` (T2); `Acceptance.passed/.reason` (T5) is what `choose_for_admission` (T3) and `executor_for` (T3) read through `engine.executor_status`; `CheckpointStore.saver` (T4) is what `compile_graph(spec, engine, saver)` (T7) and `LangGraphExecutor` (T8) use; `GraphSpec.name` (`deliver/1`) equals `workflows.executor_version` and `graph_threads.graph` (T2) and `spec.CURRENT[kind]` (T3); `state.wait_key` (T7) is both the interrupt payload's `key` and what `run` compares (T8); `records.GraphThread` (T2) feeds `ExecutorOut` (T9); `CrashArm`/`crashing_saver_factory` (T10) plug into `build(saver_factory=)` (T8).

**Review Focus coverage.** (1) duplicate effects → T7 (nodes act only on their own action), T8 (replay), T13; (2) the graph acting on its own state → T7 (Core-read routing, ids-only state), T8 (resume on changed wait key), T14 (stale, refused, forged), T15 (newer checkpoint after restore); (3) pinning → T2, T3, T8, T14; (4) concurrency → T1 (contract 6, 8, 9), T4 (two files), T7 (async only), T8 (lock, pre-check), T14 (capacity); (5) dependencies and data at rest → T1, T4, T5, T6, T15; (6) regressions → T3 (verbatim move, artifacts unchanged), T12 (parity).

**Known risks, stated rather than hidden.**
- **M4/M4L/M4b are not built yet.** Every M4-side name here comes from their plans; if the merged engine differs (for example `_perform`'s signature or how M4b dispatches kinds), Tasks 3 and 7 adapt and the execution record lists each change.
- **Library semantics may differ from the contract.** The contract test may find that `Command(resume=…)` on a finished thread raises instead of being a no-op, or that the history API differs; Task 1 records the actual behaviour and Tasks 7-8 follow it.
- **The parity pass doubles E2E time** and may expose timing-dependent differences in M4's restart scenarios (which kick arrives first); fixes go into M5's executor, not into M4 artifacts.
- **`aiosqlite` backup support** depends on its version; Task 4 falls back to `sqlite3` backup in a thread.
- **Thin graph, heavy dependency**: accepted and stated in the spec (§12); Python stays the default and the fallback.
