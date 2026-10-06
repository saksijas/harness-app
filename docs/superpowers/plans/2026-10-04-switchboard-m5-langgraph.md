# Switchboard M5 (LangGraph Workflow Execution) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Start each task as soon as its own dependencies are merged (AGENTS.md "Parallel execution", ledger lesson 4), one subagent per task in its own worktree off the M5 integration branch. **Brief each agent with "Shared context" plus its own task section only** (see "How to brief an agent"); no agent reads the whole plan or spec.

## Revision 2026-10-06 (after M4S and M4R)

The plan was written on 2026-10-04 against M4-era code (`f355d08`). It is revised in place against **`dbcbc62`** (M4, M4L, M4b with its final fix round, M4S, M4R), with the spec's revision of the same day (spec "Revision 2026-10-06": V1-V30, rulings X1-X4, naming, S1-S8, interactions A1-A16). Task numbers 0-17 are kept, so history stays readable; Tasks 18-21 are new. Every change:

| # | change | why |
|---|---|---|
| P1 | Every task: a model tier, a "starts when" line, a budget, a slim brief and an "as-built interfaces" list (exact names, `path:line` at `dbcbc62`) | token cost (ledger lesson 7): M4S spent ~1.0B tokens with full-document briefs on Opus |
| P2 | Dependency graph rebuilt: T7 no longer waits for T3; T18 (repair CLI) split out of T8; T14/T15 start as soon as their own inputs merge; 8 waves (0-7) with the final reviews and the fix round as waves 6-7 | start on own dependencies; the M4b fix round the old plan waited for has merged |
| P3 | Task 3: `PythonExecutor.run` = `_wf_lock` + M4's `_advance`, unchanged; `advance` keeps M4's body for Python; public aliases `decide_for`, `perform`, `fail_unexpected(wf_id, action, exc)`, `fingerprint`, `workflow_lock`; errors from `run` caught (E29); `waiting_reason` names executor problems first; admission in `start_delivery` and `_admit_snapshot_tx` (3 callers); X3's Core-side end recording in `advance` and `recover()` | drift Task 3, X1, X3, X5 |
| P4 | Task 7: acting nodes take `engine.workflow_lock` (X1); the executor's per-invocation `Progress` (hold, conflicted) (X2); terminal `Wait` → `END` (X3); `close` node (X4); `TERMINAL` from `records` | X1-X4, drift Task 7 |
| P5 | Task 8: invocation lock per thread (X1); hold keys in the skip check (X2); graph-store errors → `ExecutorUnavailable` (E29); `capacity_blocked` and the `start_waiting_step` edit dropped (E33); acceptance only when needed (E25); lifespan insertion after `resume_from_snapshots` | drift Task 8, X1, X2 |
| P6 | Checkpoint names replaced by **graph saves** throughout (`graph-saves.sqlite`, `workflow/graph/saves.py`, `SaveStore`, `SaveFileProblem`, `saves_path`, `delivery.graph_saves`, doctor `graph saves`, `save_id`, `tests/test_graph_saves.py`, `test_m5_graph_saves.py` / `m5_graph_saves`) | M4R owns "checkpoint" (the restart checkpoint) |
| P7 | Task 1: markers evaluated in the licence walk; `langchain-core` pinned at a version ≥ the 1.2.5 floor (`FLOORS`); contract tests for child tasks, the second `interrupt()` and the library's `json` revival; AST ban on `pickle`/`marshal`/`shelve`; needs the network once | drift Task 1, S1, S2 |
| P8 | Task 2: **migration 10**, statements in a tuple; `tests/test_migration_10.py` with the M4b pre-migration pattern; flat event data; `core_db` + `make_task` instead of the missing `draft_workflow`; the under-the-state-dir rule (S5); `end_graph_thread_tx` (X3) | drift Task 2, A1 |
| P9 | Task 4: strict tag allowlist (S1), parent-dir check (S5 TOCTOU), metadata serializer override, `aiosqlite` `Connection.backup` | drift Task 4 |
| P10 | Task 5: `doctor.Check(name, ok, detail, warn)`, read-only `immutable=1` opens, `uid_of(daemon_user)`, appended block rebinding `run_checks` after M4R's | drift Task 5, S4, A13 |
| P11 | Task 6: allowlist (E28), run as the state dir's owner, `--out` refusals (S6, S8) | drift Task 6 |
| P12 | Task 9: `StackSnapshotOut` (`web/stack_models.py`) instead of `review_out`; router under `/api` | drift Task 9 |
| P13 | Task 10: reuse `m4_harness.Crash`; R1 on `start_step_or_wait`; R6 after `github_pr.create_pr`; R7 re-patched after every restart; R12 added; kicks disabled after a crash; `tests/e2e/conftest.py` enforces the artifact rule for every writer | drift Task 10, V23 |
| P14 | Task 11: the chip lives in `WorkflowTimeline.tsx` | drift Task 11 |
| P15 | Task 12: parity covers `test_m4*_*.py` (M4, M4L, M4b, **M4S, M4R**); modules imported, not functions | drift Task 12, E30 |
| P16 | Tasks 13-15: scenarios for X1-X4 and S1/S5/S6 (`m5_rulings`, worlds in `m5_questions`, `m5_graph_saves`, `m5_stack_graph`) | rulings need E2E proof |
| P17 | Tasks 19-21: final security review, final product review, fix round, budgeted | every final review so far found real issues (ledger lessons 3, 6) |

## Operator decisions (2026-10-06)

- **Network once:** allowed for Task 1's `uv lock`, run by the controller, not an agent, to fetch `langgraph-checkpoint-sqlite`. Everything after it stays offline.
- **X1:** confirmed as planned: each acting node takes the workflow lock itself, and a per-thread invocation lock prevents re-entry.
- **Naming and backups:** "graph saves" and the backup allowlist (the two SQLite files, `publication/`, `repos.yaml`) are confirmed.

## Estimate (written 2026-10-06, before any work; never edited afterwards)

| | |
|---|---|
| tasks | **19 build tasks** (Tasks 0-18) plus **3 budgeted review and fix tasks** (19-21): 22 listed |
| waves | **8** (0-7): build waves 0-5; wave 6 = browser flow, docs and the two final reviews in parallel; wave 7 = the fix round and the final gate |
| active hours | **8-10h** from the build branch to the final record, including the reviews (~1h, in parallel) and one fix round (~1.75-2h) |
| basis (ledger "Rates") | critical path T2 (30m) → T4 (40m, after T1) → T7 (60m) → T8 (75m) → T10 (45m) → T12 parity (90m: two passes over every `test_m4*` E2E plus fixes) → reviews (60m) → fix round (105m) → final gate (40m: full suite ~17m, parity pass ~17m, browser flows) ≈ 9.1h; M4-sized engine waves are 1-1.75h each (rates); starting on own dependencies (T7 without T3, T14/T15 early) is already in the path |
| stall buffer | **+3h** for one usage-limit stall (rates: 2-3h per overnight run; M4S and M4R lost ~15h to two limits and a sleep, which this buffer does not cover) → **11-13h calendar** |
| tokens | **~0.45-0.65B**: 12 Opus agents (T1, T3-T8, T12, T13, T15, T19, T21) at ~25-40M with slim briefs; 10 Sonnet agents (T0, T2, T9-T11, T14, T16-T18, T20) at ~5-15M; the controller's merges and gates ~50-100M (M4R: ~610M for 17 tasks, ~36M per task) |
| not in the estimate | the network fetch Task 1 needs (`langgraph-checkpoint-sqlite` is not in the uv cache); the live checklist (the host); an overnight sleep; a second fix round if the security review finds a Critical (+1-2h) |
| weight | 19 of ~205 tasks (≈ 9%) |

**Goal:** Delivery (M4, with M4L's Linear intake) and stack-review (M4b) workflows can run on LangGraph inside the existing daemon, with the SQLite checkpointer in its own file (the graph saves file), while Core stays authoritative: graph nodes call the same M4 performers (with M4S's scans and M4R's guard, hooks, stall and cap handling as they are), wait on Core-recorded outcomes through one interrupt node bridged to the durable questions, and a restart at any point (after dispatch, after push, after PR, after an answer, before the save) causes no duplicate run, push, PR or notice. The executor and graph version are fixed per workflow at admission; Python stays the default; LangGraph is used for new admissions only when the operator chooses it and the startup acceptance checks pass.

**Architecture:** `DeliveryEngine` (`workflow/engine.py:443`) keeps the `WorkflowGuard`, answers, failure questions, recovery, M4R's stall, cap and hook handling and every performer. `advance` (`:679`) runs a Python workflow exactly as today (`_wf_lock` + `_advance`) and hands a LangGraph workflow to `LangGraphExecutor` (`workflow/graph/executor.py`), which holds a per-thread invocation lock and runs a compiled `StateGraph` whose nodes are the recipe's phases (`deliver/1`, `review_stack/1` in `workflow/graph/spec.py`) plus `await_outcome`, `failure`, `finish` and `close`. Each acting node takes the workflow lock itself (X1), executes at most one Core action through `engine.perform(view, engine.decide_for(view))`, and reports no progress to the executor's per-invocation guard (X2); the router follows Core's rows, with the recipe's edges as a divergence alarm, and ends the thread for a terminal workflow (X3). Every wait goes to `await_outcome`, which calls `interrupt()` with an ids-only payload; a kick resumes the thread only when Core's wait key changed. Graph saves live in `<state dir>/graph-saves.sqlite` (`AsyncSqliteSaver`, a strict serializer with a type-tag allowlist, `durability="sync"`), never authoritative. A Core table `graph_threads` maps workflows to threads and records the position for the API, dashboard and doctor. Startup acceptance (imports, exact pins, licences, tracing off, the saves file, an interrupt/resume self-test) gates LangGraph and runs only when needed; `switchboard backup` copies both SQLite files with the online backup API.

**Tech Stack:** Python 3.13, asyncio, sqlite3, `langgraph==1.0.10` (MIT), `langgraph-checkpoint==4.0.1` (MIT), `langgraph-checkpoint-sqlite` (MIT, newest 3.x compatible with checkpoint 4.0.1; pinned exactly by Task 1), `langchain-core` (MIT, pinned ≥ 1.2.5), `aiosqlite` (transitive), FastAPI, pydantic v2, React + TypeScript + Vite + TanStack Query + openapi-typescript, vitest, Playwright, pytest.

**Spec:** `docs/superpowers/specs/2026-10-04-switchboard-m5-langgraph-design.md`, with its "Revision 2026-10-06" section (decisions E1-E36).

**Code on disk this plan was written against:** `dbcbc62` (branch `switchboard-m5-plan-2` starts there). Every `path:line` is under `switchboard/src/switchboard/` unless it starts with `tests/`, `web-ui/` or `docs/`. If a later fix round moves a name, the code wins: keep the intent and record the mapping in the M5 execution record.

## How to brief an agent (slim briefs)

- Give the agent: the "Shared context" block below, its own task section (brief, as-built interfaces, files, failure modes, steps), and nothing else. A task that needs a spec point names the section (for example "spec §9.3"); the agent reads that section only.
- **Model tier** (in each task header): **Opus** for engine, executor, graph saves and security work (Tasks 1, 3-8, 12, 13, 15, 19, 21-engine); **Sonnet** for docs, E2E-only, dashboard and mechanical tasks (Tasks 0, 2, 9-11, 14, 16-18, 20, 21-docs/UX). A Sonnet E2E task that finds an M5 bug in `workflow/engine.py` or `workflow/graph/` stops, writes the failing scenario, and hands the fix to an Opus agent through the controller.
- Start a fresh agent per task and per fix group; never resume a bloated one (ledger lesson 7).
- Each agent runs its own tests, the suites it touched, the E2E files it touched and ruff (AGENTS.md "Per-agent checks"); the controller runs the full suite once per wave.

### Shared context (paste into every brief)

```text
Repo: /…/harness-app; code in switchboard/src/switchboard/, tests in switchboard/tests/.
Commands (from switchboard/): uv run pytest -q <files>; uv run ruff check . && uv run ruff format --check .
Frontend (switchboard/web-ui/): npm test && npm run build.
Base: the M5 integration branch (from dbcbc62 = M4+M4L+M4b+M4S+M4R).
Never delete anything (files, rows, tables, branches, saves, backups). Additive migrations only.
Tests (AGENTS.md): failure modes first, failing tests before code, E2E first, no unit tests after code.
Fences: every edit in an existing file sits between "# M5 Task <n>" and "# end M5 Task <n>"
  (TypeScript "// M5 Task <n>"); touch a shared file only where the plan's table says.
Names: LangGraph's checkpoints are "graph saves" (graph-saves.sqlite, workflow/graph/saves.py,
  delivery.graph_saves, doctor line "graph saves", save_id). "Checkpoint" is M4R's restart
  checkpoint (workflow/checkpoint.py); never reuse the word for M5 things.
Rulings: X1 an acting graph node takes engine.workflow_lock(wf) itself; the executor holds a
  per-thread invocation lock, never the workflow lock. X2 no-progress and double-Conflict
  guards live in the executor's per-invocation Progress, never in graph state. X3 a terminal
  workflow's thread is recorded ended by Core (transitions.end_graph_thread), no invocation.
  X4 TaskClosed runs in a "close" node.
Core is authoritative: graph state is ids only and never decides an action. M5 adds no git
  call, no orchestrator wake/tool/text, no Telegram message, no question kind (spec S7).
Migration: M5 is version 10. Commit trailer (blank line first):
  Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>
```

## Global Constraints

- **Never delete anything**: files, tables, columns, rows, branches, worktrees, graph saves, saves files, backups, scratch dirs, settings, events. A graph thread that cannot be read is superseded by a new generation (`wf_…:g2`); its rows stay. A saves file the operator replaces is moved aside (renamed with a stamp), never removed. Unused code is marked `UNUSED` and stays.
- **Additive migration**: one new entry in `core/migrations.py`, **version 10** (M4b's fix C1 took 7, M4S 8, M4R 9). `store.SCHEMA` stays frozen. Pre-M5 rows read `executor = 'python'` (M4's column default) and `executor_version = NULL`.
- **Core stays authoritative.** Graph state holds ids only and is never read to decide an action: every node and the router load the view from Core (`records.load_view`, `workflow/records.py:553`) and ask `engine.decide_for(view)`. A save that is missing, older or newer than Core changes nothing that Core has recorded.
- **Core is the only writer of `switchboard.db`**, and Core's connection never leaves the event-loop thread (M4 rule). The saver writes only its own file through its own `aiosqlite` connection. **Every graph node and the router are `async def`**; a test enforces it. No LangGraph `RetryPolicy`, parallel branches, `Send` or subgraphs.
- **Locks (X1).** Python workflows: `_wf_lock` around `_advance`, unchanged. LangGraph workflows: a per-thread invocation lock in the executor around `aget_state` → `ainvoke` → the position record; each acting node takes `engine.workflow_lock(wf_id)` around its read-decide-perform. No `ContextVar` lock ownership, no change to `_spawn`.
- **One Core action per node execution; saves with `durability="sync"`.** Acting nodes catch `transitions.Conflict` (route again; a second one on the same mark → `fail_unexpected`, X2) and every other `Exception` (`engine.fail_unexpected`, which raises a failure question); only `BaseException` (shutdown cancellation, `m4_harness.Crash` in tests) leaves a node unfinished.
- **Answers never travel through the graph.** Resume values are `{"cause": "kick"}`; Core validates and applies every answer (`DeliveryEngine.answer`, `engine.py:1374`) before any kick.
- **Pinned executor.** `workflows.executor` and `executor_version` are written by `admit_tx` and never change, except the operator's one-way repair to Python (`set_executor_tx`). A workflow pinned to an unavailable executor or graph version waits with the reason; it is never run by another executor or graph version automatically.
- **MIT library only; no telemetry; no servers.** Direct dependencies: `langgraph`, `langgraph-checkpoint`, `langgraph-checkpoint-sqlite`, and `langchain-core` pinned at a version ≥ 1.2.5; `langgraph-api`, `langgraph-runtime-*`, `langgraph-cli`, `langgraph-storage` must not be installed; no `langchain*`, `langsmith` or `langgraph_sdk` import anywhere in `switchboard/`, no `pickle`/`marshal`/`shelve`; `LANGSMITH_TRACING`/`LANGCHAIN_TRACING_V2` are forced false before the first import; all LangGraph imports are lazy and confined to `workflow/graph/`.
- **Security requirements S1-S8 (spec revision).** In short: strict type-tag allowlist on every save load (S1); no pickle (S2); no new listener, subprocess or outbound connection (S3); no root-owned `-wal`/`-shm` (doctor read-only immutable; `backup` and `workflow executor` only as the state dir's owner) (S4); the saves file under the state dir with a daemon-owned, non-writable parent (S5); backups by allowlist, no credentials (S6); M4S and M4R surfaces untouched (S7); backups are secrets (S8).
- **The M3/M4/M4S/M4R security rulings must not regress**: nothing here touches runtime policy, git pinning, `daemon_git`, the git-config guard, the check-worker, gh scoping, egress, the exfil scans, the hook guard, the hook phases or publication; M5 calls the performers unchanged.
- **Tests (AGENTS.md):** failure modes first, failing tests before code, E2E as the main mechanism, no unit tests after code. The M5 scenario files are committed first as `xfail(strict=True)` stubs (Task 0). Fakes only at external boundaries (M4's FakeRuntime, scripted Codex app-server, fake `gh`, bare remote, check runner, clock; M4L's `FakeLinear`; M4R's scripted process probe). Crashes are simulated in-process with `m4_harness.Crash(BaseException)` hooks followed by `World.restart()`. Each M5 scenario writes a deterministic `tests/e2e/artifacts/m5_*.e2e.json`; under `SWITCHBOARD_E2E_EXECUTOR=langgraph` every `test_m4*_*.py` scenario must reproduce its committed artifact byte for byte and, when it ran a graph, writes a companion `artifacts/m5_graph/<name>.graph.e2e.json`. No live service in any test; the M5 harness fails a test on any non-loopback socket connection.
- **Frontend:** `web-ui/` conventions (typed `api/client.ts`, TanStack Query hooks in `api/queries.ts`, `openapi.json` + `schema.d.ts` regenerated with `uv run switchboard openapi --out web-ui/openapi.json && (cd web-ui && npm run gen:api)`, vitest + testing-library). `npm run build` and `npm test` stay green.
- **Shared-file edits are small and fenced**: `# M5 Task <n>` ... `# end M5 Task <n>` (TypeScript `// M5 Task <n>`). A task touches a shared file only where the "Shared files" table says.
- **Commit trailer** (blank line first): `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>`. Commands run from `switchboard/`: `uv run pytest -q`; `uv run ruff check . && uv run ruff format --check .`; frontend from `switchboard/web-ui/`: `npm test && npm run build`.

## Review Focus

1. **A duplicate effect after a restart.** A second run for one step, a second candidate, a second push or PR, a second "PR opened" notice, a second Linear write-back, a second `delivered` event hook or a second build run after an answer, caused by a node replayed from an older save. Expected: every replayed node re-decides from Core and either does nothing or adopts the identity M4 persisted before dispatch (spec §4.2); the crash points R1-R9 and R12 each have an E2E world. Pinned in Tasks 3, 7 and 8; exercised by Task 13.
2. **The graph acting on its own state.** A node or the router reading `GraphState` to choose an action, an answer reaching a node through `Command(resume=…)`, a stale or refused answer resuming the graph, a forged resume opening a step, a save newer than Core driving anything, a `json`-tagged save reviving an object. Expected: ids-only state, Core-read routing, resume only on a changed wait key, divergence recorded and Core followed, the strict tag allowlist. Pinned in Tasks 4, 7 and 8; exercised by Tasks 14 and 15.
3. **Executor pinning.** A Python workflow touched by the graph executor, a LangGraph workflow silently run by Python, a workflow moved to another graph version after an upgrade, admission choosing LangGraph when acceptance failed, or refusing a delivery because LangGraph is unavailable. Expected: the choice in `admit_tx`'s compare-and-set with its reason, `ExecutorNotBuilt`/`ExecutorUnavailable` as waiting reasons, the one-way repair picked up by the tick. Pinned in Tasks 2, 3, 8 and 18; exercised by Task 14.
4. **Concurrency and locks.** A deadlock on a close inside an action (publish, `TaskClosed`, M4b finish, M4R's reopen guard); two invocations of one thread; a task created inside a node bypassing the workflow lock; a sync node touching `core.conn` from a worker thread; the saver's writes blocking Core or the reverse; a busy workspace spinning to the recursion limit; a capacity wait writing a save every tick. Expected: X1's node-scoped lock and invocation lock, X2's guard, `async def` everywhere (tested), separate files and connections, the same-wait no-op and M4's `_still_waiting`. Pinned in Tasks 1, 4, 7 and 8; exercised by Tasks 13 and 14.
5. **Dependencies and data at rest.** An Elastic-licensed or server distribution installed, LangSmith tracing or keys present, a pickle or `json` tag in a save, a saves file outside the state dir or under a loose parent, a backup taken with `cp` of a WAL database, a backup containing the gh token or the Linear key, the doctor or a CLI creating root-owned SQLite side files. Expected: the licence guard, the forbidden list and the `langchain-core` floor, tracing forced off and checked, the strict serializer, S5's path and parent rules, the online backup API and its allowlist, read-only doctor opens and owner-only CLIs. Pinned in Tasks 1, 2, 4, 5, 6 and 18; exercised by Task 15.
6. **M4/M4L/M4b/M4S/M4R regressions.** Moving `advance`'s loop changing a Python workflow's behaviour; the kind seam bypassed under LangGraph; M4S's scans or M4R's guard, hooks, stalls or caps behaving differently in a node; an artifact that differs between executors. Expected: `PythonExecutor.run` is M4's `_advance` under `_wf_lock`, every `m4*` artifact unchanged after Task 3 and byte-identical under LangGraph after Task 12.

---

## File Structure

Create (backend, under `switchboard/src/switchboard/`):
- `workflow/executors.py` - `WorkflowExecutor` protocol, `EXECUTORS` (lazy), `ExecutorNotBuilt`, `ExecutorUnavailable`, `PythonExecutor`, `ExecutorChoice`, `current_graph`, `choose_for_admission`, `load`.
- `workflow/graph/__init__.py` - package marker (empty; importing it imports no LangGraph module).
- `workflow/graph/deps.py` - `PINS`, `DIRECT`, `FLOORS`, `FORBIDDEN_DISTS`, `FORBIDDEN_PREFIXES`, `LICENCE_ALLOW`, `force_tracing_off`, `tracing_problems`, `installed_problems`, `licence_of`, `require_langgraph`.
- `workflow/graph/saves.py` - `strict_serde`, `ALLOWED_TAGS`, `saves_path`, `SaveStore` (`open`, `close`, `saver`, `quick_check`, `size`, `backup_to`), `SaveFileProblem`.
- `workflow/graph/acceptance.py` - `AcceptanceCheck`, `Acceptance`, `needed`, `not_started`, `run_acceptance`, `selftest`, `doctor_checks`.
- `workflow/graph/spec.py` - `GraphSpec`, `edges_from_recipe`, `DELIVER_V1`, `STACK_V1`, `GRAPHS`, `CURRENT`, `SPECIAL`, `START`, `END`.
- `workflow/graph/state.py` - `GraphState`, `Progress`, `check_primitive`, `initial_state`, `refs`, `node_for`, `wait_key`, `wait_payload`, `hold_payload`, `mark_hash`, `current_key`, `position_from`.
- `workflow/graph/build.py` - `compile_graph(spec, engine, saver, progress_of)` with the acting nodes, `await_outcome`, the router and the divergence alarm.
- `workflow/graph/executor.py` - `LangGraphExecutor` (`start`, `stop`, `run`, `progress`, `describe`, `history`), `RECURSION_LIMIT`.
- `workflow/graph/observe.py` - `executor_out(engine, wf)`, `graph_out(engine, wf_id)`, `executor_status(engine)`.
- `backup_cli.py` - `switchboard backup` (`add_parsers`, `take_backup`, `Manifest`).
- `workflow_cli.py` - `switchboard workflow executor <wf_id> python` (`add_parsers`).
- `web/executor_api.py` - `executor_router(manager, engine) -> APIRouter` (`GET /api/executor`, `GET /api/workflows/{id}/graph`).

Modify (backend; every edit fenced): `pyproject.toml` + `uv.lock` (T1), `core/migrations.py` (T2), `config.py` (`DeliverySettings.executor`, `.graph_saves`, a `Settings` validator; T2), `workflow/records.py` (`Workflow.executor_version`, `GraphThread`, readers; T2), `workflow/transitions.py` (`admit_tx` keywords, `set_executor_tx`, graph thread writers; T2), `workflow/engine.py` (aliases, `advance` dispatch, `executor_for`, `_executor_waits`, `waiting_reason`, `recover` end recording, `stop`: T3; `start_executors`, `saver_factory`: T8; `rekick_executor_waits`: T18), `workflow/intake.py` (`start_delivery`; T3), `workflow/stack/intake.py` (`_admit_snapshot_tx` and its three callers; T3), `app.py` (`build(saver_factory=None)`, lifespan: T8; the tick: T18), `doctor.py` (an appended block; T5), `cli.py` (two `add_parsers` calls; T6, T18), `web/models.py`, `web/stack_models.py`, `web/stack_api.py`, `web/workflow_api.py`, `web/api.py` (T9).

Create (frontend, under `switchboard/web-ui/src/`): `components/ExecutorChip.tsx`, `components/GraphPanel.tsx`, `components/ExecutorSettings.tsx` and their tests; `web-ui/e2e/m5.spec.ts`, `web-ui/playwright.m5.config.ts`. Modify: `api/types.ts`, `api/queries.ts`, `api/schema.d.ts` + `openapi.json` (regenerated), `components/WorkflowTimeline.tsx` (chip + panel), `pages/StackReviewPage.tsx` (chip), `pages/Settings.tsx` (executor section), `package.json` (one script).

Create (tests, under `switchboard/tests/`): `test_dependency_licences.py`, `test_langgraph_contract.py`, `test_migration_10.py`, `test_executors.py`, `test_graph_saves.py`, `test_graph_acceptance.py`, `test_backup_cli.py`, `test_graph_spec.py`, `test_graph_build.py`, `test_graph_executor.py`, `test_workflow_cli.py`, `test_api_executor.py`, `test_docs_m5.py`; `e2e/conftest.py` (the executor's artifact rule, the socket guard, companions), `e2e/m5_harness.py` (crash arms, the crashing saver, the socket guard, effects, traces, companions), `e2e/test_m5_harness_smoke.py`, `e2e/test_m5_parity_smoke.py`, `e2e/test_m5_restart_points.py`, `e2e/test_m5_rulings.py`, `e2e/test_m5_executor_pinning.py`, `e2e/test_m5_questions.py`, `e2e/test_m5_graph_saves.py`, `e2e/test_m5_capacity.py`, `e2e/test_m5_stack_graph.py`, `e2e/m5_server.py`, their `artifacts/m5_*.e2e.json` and `artifacts/m5_graph/*.graph.e2e.json`; `live/test_m5_live.py` (opt-in). Modify: `tests/e2e/m4_harness.py` (fenced: `World(executor=…, crash=…)`, the env default, `saver_factory` in `start`), `tests/test_doctor.py`, `tests/test_docs_m3c.py` (`DOCUMENTED_CHECKS`, T17).

Docs: `docs/superpowers/specs/2026-10-01-switchboard-roadmap.md` (M5 as built), `docs/superpowers/plans/README.md`, `docs/superpowers/plans/2026-10-04-switchboard-m5-langgraph-execution.md`, `switchboard/README.md` (Workflow executor), `switchboard/deploy/README.md` (dependencies, offline install, backup and recovery, upgrade order, doctor lines), `switchboard/config.example/switchboard.yaml` (`delivery.executor`, `delivery.graph_saves`).

## Task index

| task | title | model | wave | starts when |
|---|---|---|---|---|
| 0 | M5 E2E scenario stubs (`xfail`) | Sonnet | 0 | now |
| 1 | Dependencies, pins, licence guard and the LangGraph contract | Opus | 0 | now (needs the network once) |
| 2 | Migration 10, settings, records and transitions | Sonnet | 0 | now |
| 3 | The executor seam: `PythonExecutor`, public aliases, `advance` dispatch, admission choice | Opus | 1 | T2 merged |
| 4 | The graph saves store: separate file, strict serializer, integrity, online backup | Opus | 1 | T1, T2 merged |
| 5 | Startup acceptance checks and doctor lines | Opus | 2 | T1, T2, T4 merged |
| 6 | `switchboard backup` | Opus | 2 | T2, T4 merged |
| 7 | Graph specs, state and the compiled graphs (X1-X4 in the nodes) | Opus | 2 | T1, T2, T4 merged |
| 18 | The repair command and the tick's re-kick | Sonnet | 2 | T2, T3 merged |
| 8 | `LangGraphExecutor` and app wiring | Opus | 3 | T3, T5, T7 merged |
| 9 | API: executor read models and the graph endpoint | Sonnet | 4 | T8 merged |
| 10 | M5 E2E harness: executor switch, crash hooks, socket guard, companion artifacts | Sonnet | 4 | T0, T8 merged |
| 11 | Dashboard: executor chip, graph panel, settings | Sonnet | 5 | T9 merged |
| 12 | E2E parity: every `test_m4*` scenario under LangGraph | Opus | 5 | T10 merged |
| 13 | E2E restart points R1-R9, R12 and the lock and progress rulings (X1, X2) | Opus | 5 | T10 merged |
| 14 | E2E executor pinning, question bridge (X3) and capacity | Sonnet | 5 | T9, T10, T18 merged |
| 15 | E2E graph saves, backup/restore and the stack-review graph (X4) | Opus | 5 | T5, T6, T10, T18 merged |
| 16 | Browser flow: the graph on the task page | Sonnet | 6 | T10, T11 merged |
| 17 | Docs, config example, roadmap and execution record | Sonnet | 6 | T0-T15, T18 merged (T16 may land after; T17 adds its artifact name then) |
| 19 | Final security review | Opus | 6 | waves 0-5 merged |
| 20 | Final product review | Sonnet | 6 | waves 0-5 merged |
| 21 | Fix round, final gate and the record's actuals | Opus (engine/security), Sonnet (docs/UX) | 7 | T19, T20 reported; T16, T17 merged |

## Dependency graph and waves

```text
wave 0   T0 (stubs)          T1 (deps, contract)          T2 (migration 10, settings, records, transitions)
          │                   │   │                         │   │   │
wave 1    │                   │   T4 ◄─ T1 T2               T3 ◄─ T2
          │                   │   │  │  │                   │   │
wave 2    │            T5 ◄─ T1 T2 T4  T6 ◄─ T2 T4  T7 ◄─ T1 T2 T4      T18 ◄─ T2 T3
          │                   │                   │                      │
wave 3    │                   T8 ◄─ T3 T5 T7      │                      │
          │                   │  │                                       │
wave 4    T10 ◄─ T0 T8 ───────┘  T9 ◄─ T8                                │
          │                       │                                      │
wave 5    T12, T13 ◄─ T10     T11 ◄─ T9     T14 ◄─ T9 T10 T18     T15 ◄─ T5 T6 T10 T18
          │
wave 6    T16 ◄─ T10 T11      T17 ◄─ T0-T15 T18      T19 (security review), T20 (product review) ◄─ waves 0-5
          │
wave 7    T21 ◄─ T19 T20 (fix groups in parallel), then the final gate and the record's actuals
```

| wave | tasks (parallel; each starts when its own row in the task index is met) | merge order inside the wave | gate before the next wave (controller) |
|---|---|---|---|
| 0 | T0, T1, T2 | T0 first (stubs before code), then T2, T1 | `uv run pytest -q` green (stubs `xfail`); `git diff --stat tests/e2e/artifacts` empty |
| 1 | T3, T4 | any (no shared file) | full suite green; every `m4*` artifact unchanged |
| 2 | T5, T6, T7, T18 | T7, T5, T6, T18 (T5 `doctor.py`; T6 and T18 one line each in `cli.py`, separate fences) | full suite green |
| 3 | T8 | — | full suite green; `SWITCHBOARD_E2E_EXECUTOR=langgraph uv run pytest tests/e2e/test_m4_harness_smoke.py -q` green once T10 lands (T8 runs it through a scratch world) |
| 4 | T9, T10 | T10 then T9 | full suite green; `npm test` green; OpenAPI regenerated |
| 5 | T11, T12, T13, T14, T15 | any (each E2E task owns its files; harness helpers appended in fenced blocks at the end of `m5_harness.py`) | every `m5_*.e2e.json` and `m5_graph/*.graph.e2e.json` committed and stable on two consecutive runs; the parity pass green; no `xfail` left in `tests/e2e/test_m5_*.py` |
| 6 | T16, T17, T19, T20 | T16 then T17 (it lists T16's artifact); the reviews write findings only | T19 and T20 verdicts recorded |
| 7 | T21 | fix groups merged one at a time, each followed by its own and the touched suites (ledger lesson 8) | Task 21's final verification |

Each task's subagent works on its own branch from the merged result of its own dependencies and merges back with `git merge --no-ff`; a conflict outside a fenced block means a task strayed from the table below and is fixed by the task that strayed. A wave review of the engine work (T3, T7, T8: locks, replay, pinning) runs after wave 3 merges, overlapping wave 4.

## Shared files (who edits what)

Every edit in a shared file is fenced `# M5 Task <n>` / `# end M5 Task <n>`.

| file | Task (wave): region |
|---|---|
| `pyproject.toml`, `uv.lock` | T1 (0): four dependencies (three LangGraph distributions and `langchain-core`) |
| `core/migrations.py` | T2 (0): appends version 10 after M4R's block (`:314-397`) |
| `config.py` | T2 (0): two `DeliverySettings` fields and a validator after `validation_log_dir` (`:220-230`); a `Settings` model validator (the under-the-state-dir rule) |
| `workflow/records.py` | T2 (0): `Workflow.executor_version` (defaulted last field), `GraphThread`, `graph_thread`, `accepted_output_ids` (appended) |
| `workflow/transitions.py` | T2 (0): `admit_tx` keywords after `first_input`; appended `set_executor_tx`, `ensure_graph_thread_tx`, `reset_graph_thread_tx`, `record_graph_position_tx`, `mark_diverged_tx`, `end_graph_thread_tx` and wrappers |
| `workflow/engine.py` | T3 (1): `__init__` attributes; the alias block; `advance`'s body; `_run_executor`; the top of `waiting_reason`; the end of `recover`; the end of `stop`. T8 (3): `saver_factory` attribute, `start_executors`. T18 (2): `rekick_executor_waits` |
| `workflow/intake.py` | T3 (1): `start_delivery` passes `choose_for_admission(...)` to `transitions.admit` |
| `workflow/stack/intake.py` | T3 (1): `_admit_snapshot_tx(..., choice=)` and its three callers |
| `app.py` | T8 (3): `build(..., saver_factory=None)`; lifespan `await engine.start_executors(env=env)` after `resume_from_snapshots` and before `engine.recover()`. T18 (2): one call in `tick_forever` after `check_budgets` |
| `doctor.py` | T5 (2): one block appended at the end of the file (after M4R's `# end M4R Task 14`) |
| `cli.py` | T6 (2): `backup_cli.add_parsers(sub)`; T18 (2): `workflow_cli.add_parsers(sub)` |
| `web/models.py`, `web/stack_models.py`, `web/stack_api.py`, `web/workflow_api.py`, `web/api.py` | T9 (4) only |
| `tests/e2e/m4_harness.py` | T10 (4): `World.__init__` `executor` and `crash` keywords and the env default; `World.start`'s `build(...)` call; the world registry |
| `tests/e2e/conftest.py` | T10 (4) creates |
| `tests/e2e/m5_harness.py` | T10 (4) creates; T12-T15 (5) append helpers at the end only, each in its own fence |
| `tests/e2e/test_m5_*.py` | T0 (0) creates each as an `xfail` stub; T12 (`parity_smoke`), T13 (`restart_points`, `rulings`), T14 (`executor_pinning`, `questions`, `capacity`), T15 (`graph_saves`, `stack_graph`) replace the stub bodies of their own files only |
| `tests/test_doctor.py` | T5 (2) only |
| `tests/test_docs_m3c.py` | T17 (6): the five doctor names in `DOCUMENTED_CHECKS` (`:208`) |
| `web-ui/src/**` | T11 (5) only; T16 (6): `e2e/m5.spec.ts`, `playwright.m5.config.ts`, `package.json` script |
| docs, README, deploy README, config example | T17 (6); T21 (7) appends the review findings and actuals to the execution record |

---
### Task 0: M5 E2E scenario stubs (`xfail`)

**Model:** Sonnet. **Wave:** 0. **Starts when:** now. **Budget:** ~20 min.

**Brief.** Write the eight M5 scenario files as `xfail(strict=True)` stubs before any M5 code (AGENTS.md: E2E first). Each lists its failure modes and, as comments, one line per assertion the green task makes. The green tasks (12-15) replace the bodies; nothing else edits these files.

**As-built interfaces:** `tests/e2e/__init__.py` exists; E2E scenarios are `tests/e2e/test_*.py`; artifacts live in `tests/e2e/artifacts/` and are rewritten only with `SWITCHBOARD_UPDATE_ARTIFACTS=1`; crashes use `tests/e2e/m4_harness.py:1136` `Crash(BaseException)`.

**Files:**
- Create: `switchboard/tests/e2e/test_m5_parity_smoke.py` (green: T12), `test_m5_restart_points.py` (T13), `test_m5_rulings.py` (T13), `test_m5_executor_pinning.py` (T14), `test_m5_questions.py` (T14), `test_m5_capacity.py` (T14), `test_m5_graph_saves.py` (T15), `test_m5_stack_graph.py` (T15)

Each stub carries, in this order: the module docstring with the scenario's failure modes (spec §11.2, and the green task's section below); one test function per world, decorated `@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task <n>")`; a body that lists the scenario's steps as comments, ending in `pytest.fail("not built yet")`; and `ARTIFACT_KEYS` naming the artifact and its top-level keys.

- [ ] **Step 1: Write the eight stubs.** Example (the others follow the same shape with the steps of Tasks 12-15):

```python
# switchboard/tests/e2e/test_m5_restart_points.py (stub; Task 13 replaces the body)
"""Restart points under LangGraph (spec §4.3, §11.2 scenario 1; B5, B9).

Failure modes: a second agent run for one step after a crash between
start_step_or_wait and the step's CAS (R1); a second output or next step after a
crash between acceptance and the save (R2); a second candidate (R3); a second
push after a crash between the push and its receipt (R4); a second push or no
PR after a crash between the push receipt and the PR (R5); a second PR after a
crash between gh pr create and its receipt (R6); a second "PR opened" notice,
an open task or a live graph position after a crash after deliver_tx (R7); two
build runs after a crash between an applied answer and the graph's resumption
(R8); a lost node write replaying an effect (R9); a second push after a crash
between the before_publish hooks and the push op (R12). Every world must end
delivered with exactly one run per step attempt, one push update, one PR and one
notice."""

import pytest

ARTIFACT_KEYS = ("m5_restart_points", ("points",))
POINTS = ("R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9", "R12")


@pytest.mark.parametrize("point", POINTS)
@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 13")
def test_m5_restart_point(tmp_path, monkeypatch, point):
    # World(executor="langgraph"); m5_harness.arm(world, point)
    # run the delivery until the hook fires; kicks off; World.restart()
    # finish the delivery (Agents act as in test_m4_delivery)
    # assert runs started per step attempt == 1, candidates == 1
    # assert bare-remote reflog for sb/<task> has exactly one update
    # assert fake gh PR list length == 1; "PR opened" rows == 1
    # R7: graph_threads position node == "__end__" (X3); R12: hook_runs == 2, pushes == 1
    # assert graph_threads.diverged == 0; outbound connections == []
    # record the point's facts; the last point writes the artifact
    pytest.fail("not built yet")
```

`test_m5_rulings.py` stubs the worlds X1a-X1d and X2a-X2b of spec §11.2 scenario 7; `test_m5_graph_saves.py` the worlds (a), (b), (b2), (c), (d), (e) of scenario 4; `test_m5_stack_graph.py` the stack world and the `close` world (X4); `test_m5_questions.py` includes the `manual` and `cancel` worlds whose thread Core ends without an invocation (X3).

- [ ] **Step 2: Run** `cd switchboard && uv run pytest tests/e2e/test_m5_*.py -q` → every test reports `xfail` (strict, so an accidental pass fails the suite).

- [ ] **Step 3: Commit**

```bash
git add switchboard/tests/e2e/test_m5_*.py
git commit -m "test(switchboard): M5 E2E scenario stubs (xfail)

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 1: Dependencies, pins, licence guard and the LangGraph contract

**Model:** Opus (security: deserialiser, licences). **Wave:** 0. **Starts when:** now. **Budget:** ~35 min. **Needs the network once** (`uv lock`): `langgraph-checkpoint-sqlite` is not in the local uv cache.

**Brief.** Add the LangGraph library as exact pins, a licence and forbidden-distribution guard, and a contract test that pins every library behaviour M5 relies on, including the two the old plan missed: nodes and routers run in **child asyncio tasks** (why X1 takes the workflow lock per node) and a re-run node's first `interrupt()` returns the resume value. Pin `langchain-core` at a version ≥ 1.2.5 (S1, CVE-2025-68664). Record the library's own `json` revival (the gap Task 4's strict serializer closes) and whether `AsyncSqliteSaver` builds a second serializer for metadata.

**As-built interfaces (grep at `dbcbc62`, and the cached wheels):**
- `switchboard/pyproject.toml`: every dependency pinned with `==`; `requires-python = ">=3.13,<3.14"`. `switchboard/uv.lock`: `requires-python = "==3.13.*"`, no LangGraph; `pywin32` and `colorama` behind `sys_platform == 'win32'`. `packaging` is dev-only today (moves to runtime here).
- uv cache: `langgraph` 1.0.10, `langgraph-checkpoint` 4.0.1, `langchain-core` 1.2.17, `langsmith` 0.7.11, `aiosqlite` 0.22.1, `ormsgpack` 1.12.2, `langgraph-sdk` 0.3.9, `langgraph-prebuilt` 1.0.8; **no** `langgraph-checkpoint-sqlite`.
- LangGraph 1.0.10: `ainvoke(..., durability=)` (`langgraph/pregel/main.py:3148`); `StateSnapshot.interrupts` (`langgraph/types.py:285`); `GraphRecursionError` (`langgraph/errors.py:45`, a `RecursionError`); nodes in child tasks (`langgraph/_internal/_runnable.py:691-707`, `ASYNCIO_ACCEPTS_CONTEXT` `:128`; conditional edges `graph/state.py:877` → `_runnable.py:455-464`); `Interrupt`, `Command` in `SAFE_MSGPACK_TYPES` (`langgraph/checkpoint/serde/_msgpack.py:68-70`); `LANGGRAPH_STRICT_MSGPACK` read once at import (`_msgpack.py:5`); `loads_typed`'s `json` branch revives `{"lc": …}` (`jsonplus.py:141-157,250-251`); `pickle` only with `pickle_fallback=True` (`:239-240`, `:257-258`).

**Files:**
- Modify: `switchboard/pyproject.toml`, `switchboard/uv.lock`
- Create: `switchboard/src/switchboard/workflow/graph/__init__.py`, `switchboard/src/switchboard/workflow/graph/deps.py`
- Test: `switchboard/tests/test_dependency_licences.py`, `switchboard/tests/test_langgraph_contract.py`

**Interfaces produced (`workflow/graph/deps.py`):** `PINS: dict[str, str]` (four entries), `DIRECT = tuple(PINS)`, `FLOORS = {"langchain-core": "1.2.5"}`, `FORBIDDEN_DISTS`, `FORBIDDEN_PREFIXES = ("langgraph-runtime",)`, `LICENCE_ALLOW: frozenset[str]`, `TRACING_VARS`, `KEY_VARS`, `MODULES`, `force_tracing_off(env=os.environ)`, `tracing_problems(env) -> list[str]`, `installed_problems(dists=importlib.metadata) -> list[str]` (pins, floors, direct licences, forbidden distributions), `licence_of(dist) -> str`, `require_langgraph() -> None`.

**Failure modes (each a contract test; AGENTS.md: a library tested in isolation needs its failure list first):**
1. an interrupted node is not re-run from its start on resume (M5 keeps nodes side-effect free before `interrupt`);
2. `aget_state` of an interrupted thread does not expose `interrupts` with our payload, or `next` is wrong;
3. `Command(resume=…)` on a thread with no pending interrupt silently re-runs a finished node;
4. `durability="sync"` does not persist the save before the next node starts;
5. a `BaseException` raised in a node leaves the previous save with `next` = that node (so `ainvoke(None)` replays it);
6. a sync node runs on the event loop thread (the test documents the actual thread);
7. the library's strict-msgpack serializer accepts a `pickle` payload, or refuses LangGraph's own `Interrupt`/`Command`;
8. an async conditional-edge function is not awaited on the loop thread;
9. two `ainvoke` calls on one thread interleave (documents why the executor needs its invocation lock);
10. importing `langgraph` sends a network request or enables tracing by default;
11. **(X1)** a node and a router run in the invoking task (if they did, `_wf_lock`'s task-identity re-entry would work without X1); and a task created inside a node inherits the node's contextvars (documents why `ContextVar` lock ownership was rejected);
12. **(X2/§2.3)** a re-run node's first `interrupt()` pauses again instead of returning the resume value (M5 accepts one extra node execution and save when a kick still leaves the workflow waiting);
13. **(S1)** the library's serializer, configured strictly, still revives a `json`-tagged `{"lc": …}` row (documented; Task 4's `strict_serde` refuses it);
14. **(S1)** `AsyncSqliteSaver` loads metadata with a serializer other than the injected one (recorded; Task 4 overrides it);
15. `langchain-core` below the 1.2.5 floor is installed.

- [ ] **Step 1: Pin the versions.** Add to `[project] dependencies`, fenced:

```toml
  # M5 Task 1: LangGraph library execution (MIT). Exact pins: the save format
  # and the strict msgpack allowlist belong to langgraph-checkpoint;
  # langchain-core is pinned at or above 1.2.5 (CVE-2025-68664).
  "langgraph==1.0.10",
  "langgraph-checkpoint==4.0.1",
  "langgraph-checkpoint-sqlite==<resolved in this step>",
  "langchain-core==<the version uv resolves, at least 1.2.5; 1.2.17 is cached>",
  "packaging==<the version already in uv.lock>",
  # end M5 Task 1
```

Resolve `langgraph-checkpoint-sqlite` to the newest 3.x release whose metadata accepts `langgraph-checkpoint==4.0.1` (`uv pip compile` with the pins above, or read the candidate's `Requires-Dist`); confirm its licence is MIT; write the exact version into `pyproject.toml` and `deps.PINS`; run `uv lock`. Record the version, the transitive set (`uv tree --package langgraph --package langgraph-checkpoint-sqlite`) and each licence in the execution record. If no 3.x release accepts checkpoint 4.0.1, step `langgraph-checkpoint` down to the newest version both `langgraph==1.0.10` and a 3.x sqlite saver accept, update `PINS`, and record why. **Run the licence test against today's lock first**: an existing package whose licence expression `LICENCE_ALLOW` does not name (for example `cryptography`, `certifi`, `py-vapid`) is added to the allowlist with a comment naming it, never skipped.

- [ ] **Step 2: Write the failing tests**

```python
# switchboard/tests/test_dependency_licences.py
"""Only MIT LangGraph pieces, permissive transitive licences, no servers, no
LangChain imports, no pickle, no tracing (spec §6, E13, S2)."""

import ast
import importlib.metadata as md
import re
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from switchboard.workflow.graph import deps

SRC = Path(__file__).resolve().parents[1] / "src" / "switchboard"


def _requirements(dist: str, seen: set[str]) -> None:
    name = canonicalize_name(dist)
    if name in seen:
        return
    seen.add(name)
    for raw in md.requires(name) or []:
        req = Requirement(raw)
        # extras and other platforms' markers (pywin32, colorama on win32) are skipped
        if req.marker is not None and not req.marker.evaluate({"extra": ""}):
            continue
        _requirements(req.name, seen)


def test_direct_pins_are_installed_exactly():
    for name, version in deps.PINS.items():
        assert md.version(name) == version, name


def test_floors_hold_for_the_pins_and_the_install():
    for name, floor in deps.FLOORS.items():
        assert Version(deps.PINS[name]) >= Version(floor), name
        assert Version(md.version(name)) >= Version(floor), name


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


def _imports(path: Path) -> list[str]:
    out: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        if isinstance(node, ast.Import):
            out += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            out.append(node.module or "")
    return out


def test_no_langchain_langsmith_sdk_or_pickle_imports():
    prefixes = ("langchain", "langsmith", "langgraph_sdk", "langgraph_api")
    modules = {"pickle", "marshal", "shelve"}  # S2
    for path in SRC.rglob("*.py"):
        for name in _imports(path):
            assert not name.startswith(prefixes), f"{path}: {name}"
            assert name.split(".")[0] not in modules, f"{path}: {name}"


def test_langgraph_is_imported_only_inside_workflow_graph():
    for path in SRC.rglob("*.py"):
        if "workflow/graph" in path.as_posix():
            continue
        assert not [n for n in _imports(path) if n.split(".")[0] == "langgraph"], path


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
"""The LangGraph behaviour M5 relies on (spec §2-§5, revision X1-X2, S1), pinned
against the exact versions in deps.PINS. If an upgrade breaks one of these, M5's
lock, replay and resume reasoning no longer holds: do not upgrade without
re-running the parity pass (Task 12)."""

import asyncio
import contextvars
import json
import threading
from typing import TypedDict

import aiosqlite
import pytest

from switchboard.workflow.graph import deps

deps.require_langgraph()

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer  # noqa: E402
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402
from langgraph.types import Command, interrupt  # noqa: E402

try:  # Task 4's serializer; until it merges, the library's strict settings
    from switchboard.workflow.graph.saves import strict_serde  # noqa: E402
except ImportError:  # UNUSED once Task 4 lands
    def strict_serde():
        return JsonPlusSerializer(pickle_fallback=False, allowed_json_modules=None,
                                  allowed_msgpack_modules=None)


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
        assert snap.values["n"] == 1  # failure mode 4: a's save is durable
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
    assert where["sync"] != loop_thread  # failure mode 6, documented: why sync nodes are banned


async def test_nodes_and_routers_run_in_child_tasks_that_inherit_contextvars():
    probe: contextvars.ContextVar[str] = contextvars.ContextVar("probe", default="unset")
    invoker = asyncio.current_task()
    seen: dict[str, object] = {}

    async def node(state):
        seen["node_task"] = asyncio.current_task()
        seen["node_var"] = probe.get()

        async def child():
            return probe.get()

        seen["spawned_var"] = await asyncio.get_running_loop().create_task(child())
        return {"n": 1}

    async def route(state):
        seen["route_task"] = asyncio.current_task()
        return END

    g = StateGraph(S)
    g.add_node("x", node)
    g.add_edge(START, "x")
    g.add_conditional_edges("x", route, [END])
    probe.set("outer")
    await g.compile().ainvoke({"n": 0})
    # failure mode 11 (X1): a node is not the invoking task, so a lock the
    # invoker holds is not re-entrant inside it; the node takes it itself.
    assert seen["node_task"] is not invoker and seen["route_task"] is not invoker
    # ...and every task a node creates inherits its context, which is why lock
    # ownership in a ContextVar was rejected (session pumps would inherit it).
    assert seen["node_var"] == "outer" and seen["spawned_var"] == "outer"


async def test_a_rerun_node_returns_the_resume_value_and_a_new_node_pauses_again():
    entered: list[str] = []

    async def w1(state):
        entered.append("w1")
        got = interrupt({"key": ["one"]})
        return {"seen": got["cause"]}

    async def w2(state):
        entered.append("w2")
        interrupt({"key": ["two"]})
        return {}

    g = StateGraph(S)
    g.add_node("w1", w1)
    g.add_node("w2", w2)
    g.add_edge(START, "w1")
    g.add_edge("w1", "w2")
    g.add_edge("w2", END)
    async with aiosqlite.connect(":memory:") as conn:
        app = g.compile(checkpointer=await _saver(conn))
        await app.ainvoke({"n": 0}, CFG, durability="sync")
        await app.ainvoke(Command(resume={"cause": "kick"}), CFG, durability="sync")
        snap = await app.aget_state(CFG)
        assert snap.values["seen"] == "kick"  # failure mode 12: the re-run's interrupt returned
        assert snap.next == ("w2",) and [i.value for i in snap.interrupts] == [{"key": ["two"]}]
        assert entered == ["w1", "w1", "w2"]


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
        assert entered == ["slow", "slow"]  # failure mode 9: the invocation lock is required
        gate.set()
        await asyncio.gather(t1, t2, return_exceptions=True)


def test_strict_settings_refuse_pickle_and_round_trip_langgraph_types():
    import pickle

    from langgraph.types import Interrupt

    serde = strict_serde()
    with pytest.raises(Exception):  # failure mode 7 (NotImplementedError or SaveFileProblem)
        serde.loads_typed(("pickle", pickle.dumps(object())))
    value = {"i": Interrupt(value={"key": ["k"]}, id="x"), "c": Command(resume={"cause": "k"})}
    assert serde.loads_typed(serde.dumps_typed(value))["i"].value == {"key": ["k"]}


def test_the_library_serializer_revives_json_tagged_rows():
    """Failure mode 13, documented: the gap Task 4's strict_serde closes (S1)."""
    row = json.dumps({"lc": 1, "type": "constructor",
                      "id": ["langchain_core", "messages", "HumanMessage"],
                      "kwargs": {"content": "x"}}).encode()
    library = JsonPlusSerializer(pickle_fallback=False, allowed_json_modules=None,
                                 allowed_msgpack_modules=None)
    revived = library.loads_typed(("json", row))
    assert not isinstance(revived, dict)  # record the actual type in the execution record


async def test_the_saver_loads_metadata_through_a_recorded_serializer():
    """Failure mode 14: name every serializer the pinned saver holds, so Task 4
    replaces each with the strict one (record the attribute names)."""
    async with aiosqlite.connect(":memory:") as conn:
        saver = await _saver(conn)
        held = {k for k, v in vars(saver).items() if isinstance(v, JsonPlusSerializer)}
        assert held  # e.g. {"serde"} or {"serde", "jsonplus_serde"}: record it


def test_import_enables_no_tracing(monkeypatch):
    monkeypatch.delenv("LANGSMITH_TRACING", raising=False)
    deps.require_langgraph()
    import os

    assert os.environ["LANGSMITH_TRACING"] == "false"  # failure mode 10
    assert os.environ["LANGGRAPH_STRICT_MSGPACK"] == "true"
```

If a contract test fails against the pinned version, do not weaken it: record the actual behaviour, adjust the spec section that relied on it (and Tasks 7-8), and say so in the execution record.

- [ ] **Step 3: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_dependency_licences.py tests/test_langgraph_contract.py -q`. Expected: FAIL (`ModuleNotFoundError: switchboard.workflow.graph`).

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

from packaging.version import Version

PINS: dict[str, str] = {
    "langgraph": "1.0.10",
    "langgraph-checkpoint": "4.0.1",
    "langgraph-checkpoint-sqlite": "<the version Step 1 resolved>",
    "langchain-core": "<the version Step 1 resolved, >= 1.2.5>",
}
DIRECT = tuple(PINS)
FLOORS: dict[str, str] = {"langchain-core": "1.2.5"}  # CVE-2025-68664
FORBIDDEN_DISTS = ("langgraph-api", "langgraph-cli", "langgraph-storage",
                   "langgraph-runtime-inmem")
FORBIDDEN_PREFIXES = ("langgraph-runtime",)
LICENCE_ALLOW = frozenset({
    "MIT", "MIT License", "BSD", "BSD License", "BSD-2-Clause", "BSD-3-Clause",
    "Apache-2.0", "Apache Software License", "Apache License 2.0", "ISC",
    "PSF-2.0", "Python Software Foundation License", "MPL-2.0",
    "Mozilla Public License 2.0 (MPL 2.0)",
    # existing packages whose metadata names its licence otherwise: one line each, with the package
})
TRACING_VARS = ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING")
KEY_VARS = ("LANGSMITH_API_KEY", "LANGCHAIN_API_KEY", "LANGSMITH_ENDPOINT",
            "LANGCHAIN_ENDPOINT")
MODULES = ("langgraph.graph", "langgraph.types", "langgraph.errors",
           "langgraph.checkpoint.serde.jsonplus", "langgraph.checkpoint.sqlite.aio")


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
        if (floor := FLOORS.get(name)) and Version(have) < Version(floor):
            out.append(f"{name} {have} is below the safe floor {floor}")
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

(`require_langgraph()` writes `os.environ` during test collection; harmless: `strict_serde()` passes `allowed_msgpack_modules=None` explicitly, so import order does not matter for our serializer.)

- [ ] **Step 5: Run tests.** Run: `cd switchboard && uv sync && uv run pytest tests/test_dependency_licences.py tests/test_langgraph_contract.py -q && uv run ruff check . && uv run ruff format --check .`. Expected: PASS. Record failure modes 13 and 14's observed facts.

- [ ] **Step 6: Commit**

```bash
git add switchboard/pyproject.toml switchboard/uv.lock switchboard/src/switchboard/workflow/graph/__init__.py switchboard/src/switchboard/workflow/graph/deps.py switchboard/tests/test_dependency_licences.py switchboard/tests/test_langgraph_contract.py
git commit -m "feat(switchboard): M5 LangGraph dependencies, licence guard and library contract

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 2: Migration 10, settings, records and transitions

**Model:** Sonnet (mechanical; the code is given). **Wave:** 0. **Starts when:** now. **Budget:** ~30 min.

**Brief.** The data model: migration **10** (one column, one table, one index), two delivery settings with the S5 path rule, the `GraphThread` record, and the transitions that write the executor at admission, the one-way repair, and the graph thread rows (including X3's `end_graph_thread_tx`).

**As-built interfaces (grep at `dbcbc62`):**
- `core/migrations.py`: `Migration = tuple[int, tuple[str, ...]]` (`:13`), `MIGRATIONS` (`:16`), version 7 (`:288`, M4b fix C1), 8 (`:297`, M4S), 9 (`:326`, M4R, ends `:397` `# end M4R Task 1`), `LATEST_VERSION = latest_version(MIGRATIONS)` (`:409`), `migrate`, `SchemaTooNew`; `core/store.py`: `SCHEMA`, `connect` (migrates and writes the install secret, `:72-80`).
- `config.py`: `DeliverySettings` (`:204`), `validation_log_dir` and its validator (`:220-229`), `Settings` (`:759`) with `db_path` (`:760`) and `delivery` (`:813`), existing `@model_validator(mode="after")` on `Settings` (`:918`).
- `workflow/records.py`: `Workflow` (`:62`, `executor` field at `:67`, `from_row` `:85` splats the row), `_decode(row, json_cols=…)` (`:44`), `_one` (`:313`), `get_workflow` (`:324`), `TERMINAL` (`:21`, `:34` adds `completed`).
- `workflow/transitions.py`: `Conflict` (`:40`), `_in_tx` (`:44`), `create_workflow_tx` (`:76`, `kind=`), `admit_tx` (`:135`, M4b's `first_step`, `first_input` at `:143-144`; the UPDATE at `:154-160`; the `workflow.admitted` event after), `_wrap` (`:573`), `admit = _wrap(admit_tx)` (`:589`).
- `core/service.py`: `Core.events_for` (`:114`, returns event data **flattened**: `ev["executor"]`, not `ev["data"]["executor"]`), `Core.now` (`:85`), `Core.tx` (`:89`), `Core._event` (`:99`).
- Tests: `tests/workflow_fixtures.py` `make_task(core, workflow=…)` (`:1646`), `core_db` fixture (`:1653`); the pre-migration pattern of `tests/test_migration_9.py` (`sqlite3.connect` → `executescript(SCHEMA)` → `migrate(conn, MIGRATIONS[:-1])`).

**Files:**
- Modify: `switchboard/src/switchboard/core/migrations.py`, `switchboard/src/switchboard/config.py`, `switchboard/src/switchboard/workflow/records.py`, `switchboard/src/switchboard/workflow/transitions.py`
- Test: `switchboard/tests/test_migration_10.py`

**Interfaces produced:**
- migration entry 10;
- `DeliverySettings.executor: Literal["python", "langgraph"] = "python"`, `DeliverySettings.graph_saves: Path | None = None` (absolute when set); a `Settings` validator: `graph_saves`, when set, resolves strictly under `db_path.parent` (S5);
- `records.Workflow.executor_version: str | None = None` (last field, defaulted), `records.GraphThread`, `records.graph_thread(core, wf_id) -> GraphThread | None`, `records.accepted_output_ids(core, wf_id) -> dict[str, str]`;
- `transitions.admit_tx(..., first_step=…, first_input=…, executor: str = "python", executor_version: str | None = None, executor_reason: str = "default")`, `set_executor_tx(core, wf_id, *, to, by)`, `ensure_graph_thread_tx(core, wf_id, *, graph)`, `reset_graph_thread_tx(core, wf_id, *, error)`, `record_graph_position_tx(core, wf_id, position)`, `mark_diverged_tx(core, wf_id, *, src, dst, step_id, action)`, `end_graph_thread_tx(core, wf_id, *, reason) -> bool`, and `_wrap` wrappers (`set_executor`, `ensure_graph_thread`, `reset_graph_thread`, `record_graph_position`, `mark_diverged`, `end_graph_thread`).

**Failure modes:**
1. a pre-M5 database (version 9) migrates with every workflow `executor = 'python'`, `executor_version = NULL`, and `Workflow.from_row` reads old and new rows;
2. `admit_tx` writes the executor in the same compare-and-set as `draft → active` (a lost race writes nothing) and the `workflow.admitted` event carries `executor`, `executor_version`, `executor_reason`;
3. `admit_tx` refuses an unknown executor (`ValueError`) and `langgraph` without a version, before writing;
4. `set_executor_tx` moves only `langgraph → python` (CAS; `to="langgraph"` is `ValueError`; a repeated call is `Conflict`) and writes `workflow.executor_changed`;
5. `ensure_graph_thread_tx` is idempotent (one row, one `graph.thread_created`) and only for a LangGraph workflow;
6. `reset_graph_thread_tx` bumps the generation, sets `thread_id = "<wf>:g<n>"`, keeps the old thread id in the event, deletes nothing;
7. `record_graph_position_tx` refuses non-JSON-primitive positions;
8. `mark_diverged_tx` increments the counter and writes `graph.diverged`;
9. **(X3)** `end_graph_thread_tx` sets the position's node to `__end__` with the reason and writes one `graph.thread_ended`; a second call, or a workflow without a thread, writes nothing and returns False;
10. `graph_saves` must be absolute; `executor` refuses other values; **(S5)** a `graph_saves` outside the state dir, equal to it, or reaching outside through `..` is refused at config load.

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_migration_10.py
import sqlite3
from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard.config import DeliverySettings, Settings
from switchboard.core import migrations
from switchboard.core.service import Core
from switchboard.core.store import SCHEMA
from switchboard.workflow import records, transitions
from tests.workflow_fixtures import core_db, make_task  # noqa: F401  (core_db is a fixture)


def _draft(core: Core) -> str:
    task_id = make_task(core)
    with core.tx():
        return transitions.create_workflow_tx(
            core, task_id=task_id, personas={}, cycle_cap=5, branch="sb/t",
            base_ref="main", repo_slug="octo/app")


def _admit(core: Core, wf_id: str, **kw) -> None:
    with core.tx():
        transitions.admit_tx(core, wf_id, by="operator", via="api", start_sha="a" * 40,
                             message_id=None, **kw)


def test_m5_is_version_10():
    assert migrations.MIGRATIONS[-1][0] == 10 == migrations.LATEST_VERSION
    assert isinstance(migrations.MIGRATIONS[-1][1], tuple)
    assert "graph_threads" in " ".join(migrations.MIGRATIONS[-1][1])


def test_pre_m5_workflows_read_python(tmp_path):
    conn = sqlite3.connect(tmp_path / "s.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrations.migrate(conn, migrations.MIGRATIONS[:-1])  # stop at 9
    core = Core(conn)
    wf_id = _draft(core)
    migrations.migrate(conn, migrations.MIGRATIONS)
    wf = records.get_workflow(core, wf_id)
    assert (wf.executor, wf.executor_version) == ("python", None)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(graph_threads)")]
    assert cols[:3] == ["workflow_id", "thread_id", "graph"]


def test_admit_writes_the_executor_in_the_same_cas(core_db):
    core, _ = core_db
    wf_id = _draft(core)
    _admit(core, wf_id, executor="langgraph", executor_version="deliver/1",
           executor_reason="setting")
    wf = records.get_workflow(core, wf_id)
    assert (wf.status, wf.executor, wf.executor_version) == ("active", "langgraph", "deliver/1")
    ev = [e for e in core.events_for("workflow", wf_id) if e["kind"] == "workflow.admitted"]
    assert ev[-1]["executor"] == "langgraph" and ev[-1]["executor_reason"] == "setting"
    with pytest.raises(transitions.Conflict):  # already active
        _admit(core, wf_id)


@pytest.mark.parametrize("executor, version", [("rust", None), ("langgraph", None)])
def test_admit_refuses_bad_executors(core_db, executor, version):
    core, _ = core_db
    wf_id = _draft(core)
    with pytest.raises(ValueError):
        _admit(core, wf_id, executor=executor, executor_version=version)
    assert records.get_workflow(core, wf_id).status == "draft"


def test_set_executor_is_one_way(core_db):
    core, _ = core_db
    wf_id = _draft(core)
    _admit(core, wf_id, executor="langgraph", executor_version="deliver/1")
    transitions.set_executor(core, wf_id, to="python", by="operator")
    wf = records.get_workflow(core, wf_id)
    assert (wf.executor, wf.executor_version) == ("python", None)
    with pytest.raises(transitions.Conflict):
        transitions.set_executor(core, wf_id, to="python", by="operator")
    with pytest.raises(ValueError):
        transitions.set_executor(core, wf_id, to="langgraph", by="operator")


def test_graph_thread_rows(core_db):
    core, _ = core_db
    wf_id = _draft(core)
    _admit(core, wf_id, executor="langgraph", executor_version="deliver/1")
    t1 = transitions.ensure_graph_thread(core, wf_id, graph="deliver/1")
    t2 = transitions.ensure_graph_thread(core, wf_id, graph="deliver/1")
    assert t1 == t2 and t1.thread_id == wf_id and t1.generation == 1
    t3 = transitions.reset_graph_thread(core, wf_id, error="corrupt row")
    assert (t3.thread_id, t3.generation) == (f"{wf_id}:g2", 2)
    transitions.record_graph_position(core, wf_id, {"node": "plan", "next": ["plan"]})
    assert records.graph_thread(core, wf_id).invocations == 1
    with pytest.raises(TypeError):
        transitions.record_graph_position(core, wf_id, {"bad": object()})
    transitions.mark_diverged(core, wf_id, src="review", dst="plan", step_id="st_x",
                              action="StartAgentStep")
    assert records.graph_thread(core, wf_id).diverged == 1
    assert transitions.end_graph_thread(core, wf_id, reason="cancelled") is True
    assert records.graph_thread(core, wf_id).position["node"] == "__end__"
    assert transitions.end_graph_thread(core, wf_id, reason="cancelled") is False
    kinds = [e["kind"] for e in core.events_for("workflow", wf_id)]
    assert kinds.count("graph.thread_created") == 1 and kinds.count("graph.thread_ended") == 1
    assert "graph.thread_reset" in kinds and "graph.diverged" in kinds


def test_settings(tmp_path):
    assert DeliverySettings().executor == "python"
    with pytest.raises(ValidationError):
        DeliverySettings(executor="rust")
    with pytest.raises(ValidationError):
        DeliverySettings(graph_saves="relative.sqlite")
    state = tmp_path / "state"
    ok = Settings(db_path=state / "switchboard.db", worktree_root=tmp_path / "wt",
                  delivery={"graph_saves": state / "graph-saves.sqlite"})  # + the required fields
    assert ok.delivery.graph_saves == state / "graph-saves.sqlite"
    for bad in (tmp_path / "elsewhere.sqlite", state, state / ".." / "x.sqlite",
                tmp_path / "wt" / "graph-saves.sqlite"):
        with pytest.raises(ValidationError):
            Settings(db_path=state / "switchboard.db", worktree_root=tmp_path / "wt",
                     delivery={"graph_saves": bad})
```

(`Settings(...)` needs the model's other required fields: copy them from `tests/conftest.py`'s `config` fixture.)

- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_migration_10.py -q`. Expected: FAIL (no version 10, `admit_tx() got an unexpected keyword argument 'executor'`).

- [ ] **Step 3: Implement**

Migration (appended to `MIGRATIONS` after `# end M4R Task 1`, fenced):

```python
    # M5 Task 2: LangGraph executor (M5 spec §8). Additive: one column, one
    # table, one index. Version 10: M4b's fix C1 took 7, M4S 8, M4R 9.
    # workflows.executor already exists (migration 4, 'python').
    (
        10,
        (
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
        ),
    ),
    # end M5 Task 2
```

Configuration (`DeliverySettings`, fenced, after the `validation_log_dir` validator):

```python
    # M5 Task 2: the executor for newly admitted workflows (spec §7.1, E10)
    # and the graph saves file (None: <db dir>/graph-saves.sqlite).
    executor: Literal["python", "langgraph"] = "python"
    graph_saves: Path | None = None

    @field_validator("graph_saves")
    @classmethod
    def _graph_saves_absolute(cls, v: Path | None) -> Path | None:
        if v is not None and not v.is_absolute():
            raise ValueError("delivery.graph_saves must be an absolute path")
        return v
    # end M5 Task 2
```

`Settings` (fenced, a new `@model_validator(mode="after")` next to the existing ones):

```python
    # M5 Task 2 (spec S5): the graph saves file lives in the state dir (0700,
    # denied to sandboxed commands), never where an agent could write it.
    @model_validator(mode="after")
    def _graph_saves_in_state_dir(self) -> Self:
        p = self.delivery.graph_saves
        if p is not None:
            state = self.db_path.parent.resolve()
            real = p.resolve()
            if real.parent != state and state not in real.parents:
                raise ValueError(
                    f"delivery.graph_saves must be a file under the state dir {state}")
            if real == state:
                raise ValueError("delivery.graph_saves must be a file, not the state dir")
        return self
    # end M5 Task 2
```

Records (fenced; `executor_version: str | None = None` appended as the last `Workflow` field):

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

Transitions: `admit_tx` gains the three keywords after `first_input`, checked by `_check_executor` before the UPDATE; the UPDATE sets `executor = ?, executor_version = ?` with the rest; the `workflow.admitted` event gains the three fields. Appended:

```python
# M5 Task 2
EXECUTORS = ("python", "langgraph")
END_NODE = "__end__"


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


def end_graph_thread_tx(core: Core, wf_id: str, *, reason: str) -> bool:
    """X3: Core records a terminal workflow's thread as ended (no LangGraph
    call). False when there is no thread or it already ended."""
    _in_tx(core)
    thread = records.graph_thread(core, wf_id)
    if thread is None or thread.position.get("node") == END_NODE:
        return False
    now = core.now()
    core.conn.execute(
        "UPDATE graph_threads SET position_json = ?, updated_at = ? WHERE workflow_id = ?",
        (json.dumps({"node": END_NODE, "reason": reason, "at": now}, sort_keys=True),
         now, wf_id))
    core._event("workflow", wf_id, "graph.thread_ended", by="core", reason=reason)
    return True


set_executor = _wrap(set_executor_tx)
ensure_graph_thread = _wrap(ensure_graph_thread_tx)
reset_graph_thread = _wrap(reset_graph_thread_tx)
record_graph_position = _wrap(record_graph_position_tx)
mark_diverged = _wrap(mark_diverged_tx)
end_graph_thread = _wrap(end_graph_thread_tx)
# end M5 Task 2
```

- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_migration_10.py tests/test_migration_9.py tests/test_migrations.py tests/test_workflow_records.py -q && uv run ruff check . && uv run ruff format --check .`. Expected: PASS; `git diff --stat tests/e2e/artifacts` empty.

- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/core/migrations.py switchboard/src/switchboard/config.py switchboard/src/switchboard/workflow/records.py switchboard/src/switchboard/workflow/transitions.py switchboard/tests/test_migration_10.py
git commit -m "feat(switchboard): M5 migration 10, executor settings, graph thread records and transitions

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 3: The executor seam: `PythonExecutor`, public aliases, `advance` dispatch, admission choice

**Model:** Opus (engine). **Wave:** 1. **Starts when:** T2 merged. **Budget:** ~60 min.

**Brief.** Put an executor seam into `DeliveryEngine` without changing a single Python workflow: `PythonExecutor.run` is `_wf_lock` + M4's `_advance`, untouched. A LangGraph workflow goes to its executor **without** the workflow lock (X1: the graph's acting nodes take it themselves). Add the public aliases the graph uses, catch every error from an executor run (executor and kind problems become waiting reasons, anything else a failure question, E29), record a terminal LangGraph workflow's thread as ended without invoking anything (X3, in `advance` and `recover()`), and write the executor choice at admission in every choke point.

**As-built interfaces (grep at `dbcbc62`):**
- `workflow/engine.py`: `DeliveryEngine` (`:443`), `__init__` (`:448`; `_locks`, `_lock_users`, `_waiting`, `_owners`, `_kinds` at `:477-499`; M4R's `event_hooks`, `_hooks`, `_capping` at `:500-507`), `_spawn` (`:578`), `kick` (`:589`), `stop` (`:606`), `_wf_lock` (`:637`, re-entrant by task identity), `_forget_lock` (`:660`), `advance` (`:679`), `_advance` (`:686`: `NotFound`, `KindNotBuilt`, `"no open step"`, `_fingerprint`, double-`Conflict`), `_live_workspaces` (`:740`), `_decide` (`:744`), `_perform_kind` (`:758`), `_perform` (`:783`), `_fail_unexpected(wf_id, action, exc)` (`:1139`), `waiting_reason` (`:2337`), `recover` (`:2439`), `_fingerprint` (`:418`), `Wait` (`:147`), `TERMINAL` (imported from records).
- `workflow/kinds.py`: `KindNotBuilt` (`:58`), `kind_for` (`:87`).
- `workflow/intake.py`: `admit_delivery` (`:681`, draft only), `start_delivery` (`:756`), `transitions.admit(` (`:812`); callers of `start_delivery`: `linear/intake.py:878`, `orchestrator/tools.py:1213`, `web/workflow_api.py:631`, `workflow/intake.py:747`.
- `workflow/stack/intake.py`: `_admit_snapshot_tx` (`:477`, `admit_tx` at `:500`), `create_stack_review` (`:555`, call `:594`), `start_stack_review` (`:663`, `:709`), `rerun_stack_review` (`:725`, `:773`).
- Task 2: `admit_tx(executor=, executor_version=, executor_reason=)`, `transitions.end_graph_thread`, `records.graph_thread`.
- Tests: `tests/workflow_fixtures.py` `World` (`:299`, builds `DeliveryEngine` directly, never calls `start_executors`), `world` fixture (`:542`); a test module uses it with `world = workflow_fixtures.world` (as `tests/test_workflow_kinds.py:76`).

**Files:**
- Create: `switchboard/src/switchboard/workflow/executors.py`
- Modify: `switchboard/src/switchboard/workflow/engine.py` (fenced `# M5 Task 3`), `switchboard/src/switchboard/workflow/intake.py` (`start_delivery`), `switchboard/src/switchboard/workflow/stack/intake.py` (`_admit_snapshot_tx` and its callers)
- Test: `switchboard/tests/test_executors.py`

**Interfaces produced (`workflow/executors.py`):**

```python
"""Workflow executors (M5 spec §1). DeliveryEngine owns the guard, answers,
failure questions, recovery, M4R's stall/cap/hook handling and every
performer; an executor only decides when engine.perform is called. Resolved
lazily so a daemon whose LangGraph import fails still runs Python workflows."""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from switchboard.workflow import records

if TYPE_CHECKING:
    from switchboard.workflow.engine import DeliveryEngine

EXECUTORS: dict[str, str] = {
    "python": "switchboard.workflow.executors:PythonExecutor",
    "langgraph": "switchboard.workflow.graph.executor:LangGraphExecutor",
}


class ExecutorNotBuilt(RuntimeError):
    """The workflow is pinned to an executor or graph version this daemon lacks."""


class ExecutorUnavailable(RuntimeError):
    """The executor exists but is not usable now (acceptance failed, or its
    graph saves store is closed or failing)."""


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
    """M4's loop, unchanged: `_advance` under the re-entrant workflow lock."""

    name = "python"

    def __init__(self, engine: DeliveryEngine) -> None:
        self.engine = engine

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def run(self, engine: DeliveryEngine, wf_id: str) -> None:
        async with engine._wf_lock(wf_id):
            await engine._advance(wf_id)

    def describe(self, engine: DeliveryEngine, wf: records.Workflow) -> dict[str, Any]:
        return {"name": "python", "version": None}


@dataclass(frozen=True)
class ExecutorChoice:
    executor: str
    version: str | None
    reason: str


def current_graph(kind: str) -> str | None:
    """The graph version new admissions of `kind` get (graph/spec.py CURRENT,
    Task 7); None when this daemon has none."""
    try:
        from switchboard.workflow.graph import spec as graph_spec  # no LangGraph import
    except ImportError:
        return None
    return graph_spec.CURRENT.get(kind)


def choose_for_admission(engine: DeliveryEngine, kind: str) -> ExecutorChoice:
    """Spec §7.2. Python unless the operator chose LangGraph and it passed its
    startup acceptance; never a refusal."""
    if engine.config.settings.delivery.executor == "python":
        return ExecutorChoice("python", None, "setting")
    status = engine.executor_status.get("langgraph")
    if status is None or not status.passed:
        why = status.reason if status is not None else "not started"
        return ExecutorChoice("python", None, f"langgraph unavailable: {why}")
    version = current_graph(kind)
    if version is None:
        return ExecutorChoice("python", None, f"langgraph has no graph for {kind}")
    return ExecutorChoice("langgraph", version, "setting")
```

**Engine edits (fenced `# M5 Task 3`):**

```python
# DeliveryEngine.__init__ (end)
        # M5 Task 3: executors (built lazily), their startup status (Task 8:
        # "langgraph" -> acceptance.Acceptance) and the workflows parked on an
        # executor problem, with the executor they waited on (Task 18's tick
        # re-kicks one once its executor changed).
        self._executors: dict[str, Any] = {}
        self.executor_status: dict[str, Any] = {}
        self._executor_waits: dict[str, str] = {}
        # end M5 Task 3

# new methods
    # M5 Task 3: the public names the graph executor uses (spec §1.2)
    def decide_for(self, view: WorkflowView) -> Action:
        return self._decide(view)

    async def perform(self, view: WorkflowView, action: Action) -> None:
        await self._perform(view, action)

    async def fail_unexpected(self, wf_id: str, action: Any, exc: Exception) -> None:
        await self._fail_unexpected(wf_id, action, exc)

    def fingerprint(self, view: WorkflowView) -> tuple:
        return _fingerprint(view, self._live_workspaces(view))

    def workflow_lock(self, wf_id: str) -> contextlib.AbstractAsyncContextManager[None]:
        return self._wf_lock(wf_id)

    def executor_for(self, wf: Workflow) -> Any:
        name = wf.executor or "python"
        status = self.executor_status.get(name)
        if status is not None and not status.passed:
            raise executors.ExecutorUnavailable(
                f"the {name} executor is not available: {status.reason}")
        if name not in self._executors:
            self._executors[name] = executors.load(self, name)
        return self._executors[name]

    def _pinned_elsewhere(self, wf_id: str) -> Workflow | None:
        """The workflow when it is not a Python one (None: M4's path, which
        also logs a workflow that does not exist)."""
        try:
            wf = records.get_workflow(self.core, wf_id)
        except NotFound:
            return None
        return None if (wf.executor or "python") == "python" else wf

    async def _run_executor(self, wf: Workflow) -> None:
        """A non-Python workflow (spec §1.2): no workflow lock here (X1); a
        terminal one only has its thread recorded ended (X3); executor and
        kind problems wait with the reason; anything else is asked (E29)."""
        if wf.status in TERMINAL:
            transitions.end_graph_thread(self.core, wf.id, reason=wf.status)
            self._waiting[wf.id] = wf.status
            return
        try:
            await self.executor_for(wf).run(self, wf.id)
        except (executors.ExecutorNotBuilt, executors.ExecutorUnavailable,
                kinds.KindNotBuilt) as exc:
            self._waiting[wf.id] = str(exc)
            self._executor_waits[wf.id] = wf.executor
            log.error("workflow %s: %s", wf.id, exc)
            return
        except Exception as exc:
            log.exception("workflow %s: the %s executor failed", wf.id, wf.executor)
            async with self._wf_lock(wf.id):
                await self._fail_unexpected(wf.id, Wait("executor"), exc)
            return
        self._executor_waits.pop(wf.id, None)
    # end M5 Task 3

# DeliveryEngine.advance: the body becomes
    async def advance(self, wf_id: str) -> None:
        try:
            # M5 Task 3: a LangGraph workflow runs on its executor, whose acting
            # nodes take the workflow lock themselves (X1); everything else is
            # M4's path, unchanged.
            wf = self._pinned_elsewhere(wf_id)
            if wf is not None:
                await self._run_executor(wf)
                return
            # end M5 Task 3
            async with self._wf_lock(wf_id):
                await self._advance(wf_id)
        finally:
            self._forget_lock(wf_id)

# DeliveryEngine.waiting_reason: first lines
        # M5 Task 3: a workflow parked on an executor problem says so first
        # (a gate's Wait reason would hide it).
        if wf_id in self._executor_waits and (why := self._waiting.get(wf_id)):
            return why
        # end M5 Task 3

# DeliveryEngine.recover: last lines
        # M5 Task 3 (X3): a terminal LangGraph workflow whose thread did not
        # reach END (an R7 crash, an answer, a close) is recorded ended by Core.
        for wf in records.workflows_with_status(self.core, TERMINAL):
            if wf.executor == "langgraph":
                transitions.end_graph_thread(self.core, wf.id, reason=wf.status)
        # end M5 Task 3

# DeliveryEngine.stop: after the kicked tasks were awaited
        # M5 Task 3: executors close what they opened (the graph saves store)
        for ex in self._executors.values():
            await ex.stop()
        # end M5 Task 3
```

(`advance`'s body is M4 code edited inside a fence: the Python path is the same two lines as before. `PythonExecutor` exists for the protocol, `describe` and `executor_for`; `advance` keeps calling `_advance` directly for Python so that no frame is added to the M4 path.)

**Admission (fenced):** `intake.start_delivery` computes `choice = executors.choose_for_admission(engine, wf.kind)` on the loop before its transaction and passes `executor=choice.executor, executor_version=choice.version, executor_reason=choice.reason` to `transitions.admit`. `_admit_snapshot_tx` gains `choice: executors.ExecutorChoice | None = None` (None → Python, "default") and passes it to `admit_tx`; `create_stack_review`, `start_stack_review` and `rerun_stack_review` compute `choose_for_admission(engine, "review_stack")` and pass it. `admit_delivery` is not edited.

**Failure modes:**
1. every M4, M4L, M4b, M4S and M4R test and artifact is unchanged (`git diff --stat tests/e2e/artifacts` empty after the full suite);
2. `advance` on a workflow pinned to an unknown executor (raw SQL `executor = 'fake'` plus an `EXECUTORS` entry pointing at a missing module), or to one whose status failed, sets the waiting reason, adds it to `_executor_waits`, raises nothing, writes no row, and fails no step; `waiting_reason` returns that reason even when the workflow sits at a gate;
3. **(X1)** while a LangGraph workflow's executor runs, `advance` holds no workflow lock (a `FakeExecutor` registered with `monkeypatch.setitem(executors.EXECUTORS, "fake", "tests.test_executors:FakeExecutor")` asserts `engine._owners.get(wf_id) is None` inside `run`, then takes `engine.workflow_lock(wf_id)` itself and calls a method that re-enters it);
4. **(E29)** a `FakeExecutor.run` raising `RuntimeError` raises one failure question (`error_kind: internal`) on the open step, under the workflow lock; one raising `ExecutorUnavailable` only waits;
5. **(X3)** `advance` on a terminal LangGraph workflow with a thread records `__end__` and one `graph.thread_ended`, loads no executor; `recover()` does the same for every terminal LangGraph workflow, once;
6. `choose_for_admission`: setting `python` → python/"setting"; `langgraph` with no status or a failed one → python with the reason; `langgraph` passed with `current_graph` monkeypatched → `langgraph`, `deliver/1` for `deliver` and `review_stack/1` for `review_stack`; `current_graph` returning None → python "langgraph has no graph for …";
7. admission records the choice on the workflow and the `workflow.admitted` event for a deliver task started through `start_delivery` (dashboard path), a Linear-sourced deliver task (M4L's auto-start path through `start_delivery`), and a stack review through each of `create_stack_review(start=True)`, `start_stack_review` and `rerun_stack_review`;
8. a draft created while the setting was `python` and started after it changed (`engine.config.settings.delivery` replaced with `model_copy(update={"executor": "langgraph"})`, status passed) takes the new setting;
9. `decide_for` equals `_decide` for `deliver` and `review_stack`, including a terminal workflow and a closed task (`TaskClosed`).

- [ ] **Step 1: Write the failing tests** (`tests/test_executors.py`; `world = workflow_fixtures.world`; `engine.executor_status["langgraph"] = SimpleNamespace(passed=…, reason=…)` for the choice tests).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_executors.py -q`. Expected: FAIL (`ModuleNotFoundError: switchboard.workflow.executors`).
- [ ] **Step 3: Implement** as above.
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_executors.py tests/test_engine_core.py tests/test_engine_decide.py tests/test_workflow_kinds.py tests/test_intake.py tests/test_engine_review_fixes.py -q && uv run pytest tests/e2e/test_m4_delivery.py tests/e2e/test_m4b_stack_review.py tests/e2e/test_m4r_hang.py -q && uv run ruff check . && uv run ruff format --check .`. Expected: PASS, no artifact change.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/executors.py switchboard/src/switchboard/workflow/engine.py switchboard/src/switchboard/workflow/intake.py switchboard/src/switchboard/workflow/stack/intake.py switchboard/tests/test_executors.py
git commit -m "feat(switchboard): M5 executor seam: PythonExecutor, public aliases, executor choice at admission

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 4: The graph saves store: separate file, strict serializer, integrity, online backup

**Model:** Opus (graph saves and security). **Wave:** 1. **Starts when:** T1, T2 merged. **Budget:** ~40 min.

**Brief.** The graph saves file (LangGraph's checkpoints, named "graph saves" so they never collide with M4R's restart checkpoint): its own SQLite file in the state dir, its own `aiosqlite` connection, and a strict serializer that refuses every type tag but `null`/`bytes`/`bytearray`/`msgpack` (S1). Before every open, the file and its **parent** are checked (S5: the parent check closes the swap-between-check-and-open window). Never authoritative: losing the file costs a replay from Core, never an effect.

**As-built interfaces:**
- Task 1: `deps.require_langgraph`, the contract test's fallback `strict_serde` (replace it with an import of this module's; the fallback becomes `UNUSED`), failure modes 13-14's recorded facts (which serializer attributes the saver holds).
- Task 2: `DeliverySettings.graph_saves`, `Settings.db_path` (`config.py:760`).
- `aiosqlite` 0.22.1 has `Connection.backup` (`aiosqlite/core.py:416`).
- M4R's restart checkpoint is `workflow/checkpoint.py`; this module is `workflow/graph/saves.py` and never uses the word.

**Files:**
- Create: `switchboard/src/switchboard/workflow/graph/saves.py`
- Test: `switchboard/tests/test_graph_saves.py`; modify `switchboard/tests/test_langgraph_contract.py` (import `strict_serde` from here)

**Interfaces produced:**
- `class SaveFileProblem(RuntimeError)`.
- `ALLOWED_TAGS = frozenset({"null", "bytes", "bytearray", "msgpack"})`.
- `strict_serde()` → a `JsonPlusSerializer` subclass (`pickle_fallback=False, allowed_json_modules=None, allowed_msgpack_modules=None`) whose `loads_typed` raises `SaveFileProblem` for any other tag.
- `saves_path(settings) -> Path` (`delivery.graph_saves` or `settings.db_path.parent / "graph-saves.sqlite"`).
- `class SaveStore`: `@classmethod async open(cls, path, *, saver_factory=None) -> SaveStore`; `saver`; `path`; `async close()`; `async quick_check() -> str`; `size() -> int` (file + `-wal`); `async backup_to(dest: Path) -> None`.

**Failure modes:**
1. the file is created 0600 in the state dir and never touched by Core's connection;
2. a symlink at the path, a directory, a file owned by another user (`os.lstat` patched), or mode 0644 → `SaveFileProblem` and nothing opened;
3. **(S5)** a parent that is a symlink, owned by another user, or group- or world-writable → `SaveFileProblem` before any `aiosqlite.connect`;
4. a corrupt file (random bytes) → `SaveFileProblem("… cannot be opened …; fix: stop the daemon, move it aside, start")`;
5. `quick_check` returns `ok` on a healthy store;
6. `backup_to` while a writer is mid-transaction produces a consistent copy that opens and lists the same saves (WAL included), and a plain `shutil.copy` of the main file alone misses WAL content (documenting why `cp` is not a backup);
7. a Core transaction held open (`BEGIN IMMEDIATE` on `switchboard.db`) does not block a save and vice versa;
8. `saver_factory` lets tests wrap the real saver (Task 10's crashing saver);
9. **(S1)** `strict_serde().loads_typed(("json", …))` and `(("pickle", …))` raise `SaveFileProblem`; `Interrupt` and `Command` round-trip through `msgpack`;
10. **(S1)** a save row rewritten with a `json` type tag in the saver's own table (raw SQL on the file) makes `aget_tuple` raise `SaveFileProblem` (Task 8 turns that into a new generation), and no object is constructed;
11. **(S1)** every serializer the pinned saver holds (Task 1 failure mode 14) is the strict one after `open` (for example `saver.serde` and, if present, `saver.jsonplus_serde`); a metadata blob carrying an `{"lc": …}` constructor is not revived.

- [ ] **Step 1: Write the failing tests** (`tests/test_graph_saves.py`, `tmp_path` state dirs made 0700; for (6) a tiny compiled graph of Task 1's shape writes ten saves across two connections while `backup_to` runs; for (7) a Core connection holds `BEGIN IMMEDIATE` while `saver.aput` completes within 1 s).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_graph_saves.py -q`. Expected: FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement**

```python
# switchboard/src/switchboard/workflow/graph/saves.py
"""The graph saves file (LangGraph's checkpoints; M5 spec §3): its own SQLite
file in the state dir, its own aiosqlite connection, a strict serializer.
Never authoritative (spec §4): losing it costs a replay from Core, never an
effect. "Checkpoint" in Switchboard is M4R's restart checkpoint; not this."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

from switchboard.workflow.graph import deps

ALLOWED_TAGS = frozenset({"null", "bytes", "bytearray", "msgpack"})
_SERDE: Any = None


class SaveFileProblem(RuntimeError):
    pass


def strict_serde() -> Any:
    """S1: no pickle, the library's msgpack allowlist, and no type tag the
    saver never writes (a `json` row would revive langchain objects)."""
    global _SERDE
    if _SERDE is None:
        deps.require_langgraph()
        from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

        class StrictSerializer(JsonPlusSerializer):
            def loads_typed(self, data: tuple[str, bytes]) -> Any:
                if data[0] not in ALLOWED_TAGS:
                    raise SaveFileProblem(
                        f"a graph save with type tag {data[0]!r} was refused")
                return super().loads_typed(data)

            # If the pinned saver loads metadata with loads() (untyped JSON),
            # override it here to refuse any object carrying an "lc" key
            # (Task 1 failure mode 14 says which path the saver uses).

        _SERDE = StrictSerializer
    return _SERDE(pickle_fallback=False, allowed_json_modules=None,
                  allowed_msgpack_modules=None)


def saves_path(settings: Any) -> Path:
    configured = settings.delivery.graph_saves
    return configured or settings.db_path.parent / "graph-saves.sqlite"


def _fix(path: Path) -> str:
    return f"fix: stop the daemon, move {path} aside (threads restart from Core), start"


def _check_parent(path: Path) -> None:
    st = os.lstat(path.parent)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise SaveFileProblem(f"{path.parent} is not a plain directory; {_fix(path)}")
    if st.st_uid != os.geteuid():
        raise SaveFileProblem(f"{path.parent} is not owned by the daemon user")
    if stat.S_IMODE(st.st_mode) & 0o022:
        raise SaveFileProblem(f"{path.parent} is group- or world-writable;"
                              f" fix: chmod go-w {path.parent}")


def _check_file(path: Path) -> None:
    _check_parent(path)
    if path.is_symlink():
        raise SaveFileProblem(f"{path} is a symlink; {_fix(path)}")
    if not path.exists():
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise SaveFileProblem(f"{path} is not a regular file; {_fix(path)}")
    if st.st_uid != os.geteuid():
        raise SaveFileProblem(f"{path} is not owned by the daemon user; {_fix(path)}")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise SaveFileProblem(f"{path} is readable by others "
                              f"({oct(stat.S_IMODE(st.st_mode))}); fix: chmod 600 {path}")


class SaveStore:
    def __init__(self, path: Path, conn: Any, saver: Any) -> None:
        self.path, self.conn, self.saver = path, conn, saver

    @classmethod
    async def open(cls, path: Path, *, saver_factory: Any = None) -> SaveStore:
        deps.require_langgraph()
        import aiosqlite
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        _check_file(path)
        conn = await aiosqlite.connect(path)
        try:
            await conn.execute("PRAGMA journal_mode=WAL")
            await conn.execute("PRAGMA busy_timeout=5000")
            saver = (saver_factory or AsyncSqliteSaver)(conn, serde=strict_serde())
            # S1: every serializer the saver holds is the strict one (Task 1
            # failure mode 14 named them).
            for attr in ("jsonplus_serde",):
                if hasattr(saver, attr):
                    setattr(saver, attr, strict_serde())
            await saver.setup()
        except Exception as exc:
            await conn.close()
            raise SaveFileProblem(
                f"{path} cannot be opened as a graph saves store ({exc}); {_fix(path)}"
            ) from exc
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

- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_graph_saves.py tests/test_langgraph_contract.py -q && uv run ruff check . && uv run ruff format --check .`. Expected: PASS (the contract test now imports this `strict_serde`; its fallback is marked `UNUSED`).
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/graph/saves.py switchboard/tests/test_graph_saves.py switchboard/tests/test_langgraph_contract.py
git commit -m "feat(switchboard): M5 graph saves store: separate file, strict serializer, integrity and online backup

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 5: Startup acceptance checks and doctor lines

**Model:** Opus (security: root doctor, side files). **Wave:** 2. **Starts when:** T1, T2, T4 merged. **Budget:** ~50 min.

**Brief.** The startup acceptance (spec §7.5) that gates LangGraph, run only when needed (E25), and five doctor lines (spec §9.3). The doctor runs as root on a server, so it opens both SQLite files only read-only and immutable (S4): never `store.connect` (which migrates and writes the install secret) and never `SaveStore.open` (which writes PRAGMAs and the schema). Either would create root-owned `-wal`/`-shm` files and lock the daemon out of its own databases.

**As-built interfaces (grep at `dbcbc62`):**
- `doctor.py`: `Check(name, ok, detail, warn=False)` (`:145`, no `fix` field: the fix goes at the end of `detail`, "…; fix: …"; WARN is `ok=True, warn=True`), `lookup_uid` (`:164`), the original `run_checks(config, environ, runner, *, daemon_user, python, uid_of, platform, canary, linear_query, linear_transport, security)` (`:2771`), M4R's appended block that rebinds it: `_run_checks_before_m4r = run_checks` (`:3877`) and `def run_checks(config, environ, runner, *, stall_host=None, **kwargs)` (`:3880-3898`), `# end M4R Task 14` (`:3900`). Every server-mode test of `run_checks` passes `linear_query=` and `stall_host=`.
- `tests/test_doctor.py`: its `by_name` helper.
- Task 1: `deps.installed_problems`, `tracing_problems`, `require_langgraph`; Task 4: `SaveStore`, `saves_path`, `strict_serde`, `SaveFileProblem`; Task 2: `graph_threads`, `TERMINAL`.

**Files:**
- Create: `switchboard/src/switchboard/workflow/graph/acceptance.py`
- Modify: `switchboard/src/switchboard/doctor.py` (one block appended at the end of the file, fenced), `switchboard/tests/test_doctor.py`
- Test: `switchboard/tests/test_graph_acceptance.py`

**Interfaces produced:**
- `@dataclass(frozen=True) class AcceptanceCheck: name: str; ok: bool; detail: str; fix: str = ""`.
- `@dataclass(frozen=True) class Acceptance: checks: tuple[AcceptanceCheck, ...]; at: str` with `passed`, `reason` (first failed `"<name>: <detail>"`) and `as_event() -> dict`.
- `def needed(core, settings) -> bool` (setting `langgraph`, or a non-terminal workflow with `executor = 'langgraph'`).
- `def not_started() -> Acceptance` (`passed=False`, reason "not started (the setting is python and no workflow is pinned to langgraph)").
- `async def run_acceptance(path, *, env, dists=importlib.metadata, timeout=10.0, store_factory=SaveStore.open, state_dir) -> tuple[Acceptance, SaveStore | None]`: `import`, `pins`, `licences`, `tracing`, `graph saves`, `self-test`, in order; a failing `import` marks the rest "not run"; the store is returned open only when every check passed; the whole run is bounded by `timeout` (a timeout is a failed `self-test`).
- `async def selftest() -> AcceptanceCheck`: Task 1's probe (interrupt payload, `next`, resume re-runs from the start, `durability="sync"`, the node runs in a child task of the invoker, `pickle` and `json` tags refused), on `aiosqlite.connect(":memory:")`.
- `def doctor_checks(config, *, environ, daemon_user, uid_of) -> list[doctor.Check]`: `langgraph`, `langgraph tracing`, `graph saves`, `executor`, `graph threads`. It reads `switchboard.db` and the saves file only through `sqlite3.connect(f"file:{p}?mode=ro&immutable=1", uri=True)`; it shows the daemon's last `executor.acceptance` event for the self-test rather than running a graph as root.

Doctor wiring (appended at the end of `doctor.py`):

```python
# M5 Task 5: the LangGraph lines (M5 spec §9.3). Appended after M4R's block and
# rebinding run_checks the same way, so neither block is edited; both modes.
from switchboard.workflow.graph import acceptance as graph_acceptance  # noqa: E402

_run_checks_before_m5 = run_checks


def run_checks(config: Config, environ: Mapping[str, str], runner: Runner,
               **kwargs: Any) -> list[Check]:
    """All checks (see `_run_checks_before_m5`), then the LangGraph lines."""
    checks = _run_checks_before_m5(config, environ, runner, **kwargs)
    return checks + graph_acceptance.doctor_checks(
        config, environ=environ, daemon_user=kwargs.get("daemon_user", "switchboard"),
        uid_of=kwargs.get("uid_of"))


# end M5 Task 5
```

(`acceptance.py` imports no LangGraph module at import time; `doctor_checks` imports `doctor.Check` lazily to avoid a cycle.)

**Failure modes:**
1. all pass on the dev environment and `as_event()` lists every check;
2. a version mismatch (patched `dists.version`) fails `pins` with "langgraph 1.0.9 is installed; this build pins 1.0.10" and the store is not opened; `langchain-core` below the floor fails `pins`;
3. a forbidden distribution (patched `dists.distributions` including `langgraph-api`) fails `licences`;
4. `LANGSMITH_API_KEY` in `env` fails `tracing` with the fix "remove it from /etc/switchboard/env";
5. a corrupt saves file fails `graph saves` with the move-aside fix; a saves path whose parent is group-writable fails it (S5);
6. `import` failing (patched `deps.require_langgraph` raising `ImportError`) marks the rest "not run" and `reason` names the module;
7. a self-test that hangs (patched) fails within `timeout`;
8. `needed` is False with `executor: python` and no pinned workflow, True with the setting or with one active LangGraph workflow, False when every LangGraph workflow is terminal;
9. doctor: PASS lines on a healthy state dir; FAIL with the fix for each broken case above; WARN `executor` when `delivery.executor: langgraph` but acceptance fails ("new deliveries use python: <reason>"); WARN `graph threads` naming a workflow with `diverged > 0`; FAIL naming a workflow pinned to a graph version not in `spec.GRAPHS` with "fix: sudo -u <user> switchboard workflow executor <wf> python"; terminal workflows never warned about (X3); `graph saves` PASS "absent" while the setting is python;
10. **(S4)** after the doctor runs against a live WAL state dir, no new `-wal`/`-shm` file exists next to either database and their owners are unchanged; `store.connect` and `SaveStore.open` are never called (monkeypatched to raise);
11. the M5 lines appear in laptop and server mode, after M4R's lines, and the existing doctor tests still pass through the double rebinding.

- [ ] **Step 1: Write the failing tests** (`tests/test_graph_acceptance.py` for 1-8; `tests/test_doctor.py` additions for 9-11 using `by_name`).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_graph_acceptance.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** (≈ 260 lines). The `self-test` body is Task 1's interrupt, child-task and serializer tests as one function returning an `AcceptanceCheck` instead of asserting (each failed expectation becomes the `detail`).
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_graph_acceptance.py tests/test_doctor.py -q && uv run ruff check . && uv run ruff format --check .`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/graph/acceptance.py switchboard/src/switchboard/doctor.py switchboard/tests/test_graph_acceptance.py switchboard/tests/test_doctor.py
git commit -m "feat(switchboard): M5 LangGraph startup acceptance and read-only doctor lines

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 6: `switchboard backup`

**Model:** Opus (security: secrets, ownership). **Wave:** 2. **Starts when:** T2, T4 merged. **Budget:** ~40 min.

**Brief.** `switchboard backup --config <dir> --out <dir>` (spec §9.1): the graph saves file first, then Core's database, each with SQLite's online backup API; then an **allowlist** of other state files; a manifest with sha256. It runs only as the state dir's owner (S4: a root-run backup would create root-owned `-wal`/`-shm` files) and refuses any `--out` an agent could reach (S8). Backups hold Core's install secret and run messages: 0700 dir, 0600 files. Never pruned.

**As-built interfaces (grep at `dbcbc62`):**
- `cli.py`: the `add_parsers(sub)` pattern (`repo_cli` `:92`, `stack_cli` `:97`, `github_cli` `:150`, `linear_cli` `:155`, `egress_cli` `:160`); `config.load_config` (as the other CLIs; `--config` defaults to `$SWITCHBOARD_CONFIG`, else `/etc/switchboard`).
- State dir contents (`Settings.db_path.parent`): `switchboard.db*`; `publication/` (`workflow/publication.py:589-592` `body_path`); `repos.yaml` on a server (`Config.repos_path`); **excluded**: `gh/` (laptop default gh dir, `core/github_setup.py:88`), `linear/` (the laptop Linear key, `linear/auth.py:69`), `git/` (`remote.gitconfig`, `workflow/gitops.py:108`; `trusted-config`, `core/worktrees.py:1286`), `hooks/` (M4R hook logs, `core/hooks.py:236`), `validation/` (`engine.py:471`), `repo-add.lock` (`core/repo_registry.py:176`).
- Agent-reachable places to refuse for `--out`: `Settings.worktree_root` (`config.py:761`), every `RepoConfig.path`, every `AccountConfig.config_dir`, `gh_config_dir`, `linear_config_dir`.
- `core/store.py`: `INSTALL_SECRET_KEY = "install_secret"` (`:84`, why a backup is a secret); `migrations.LATEST_VERSION`; Task 1 `deps.PINS`; Task 4 `saves_path`.

**Files:**
- Create: `switchboard/src/switchboard/backup_cli.py`
- Modify: `switchboard/src/switchboard/cli.py` (fenced: `backup_cli.add_parsers(sub)`)
- Test: `switchboard/tests/test_backup_cli.py`

**Interfaces produced:** `add_parsers(sub)`; `take_backup(config, out: Path, *, now) -> Path` (the backup directory); `@dataclass Manifest` written as `manifest.json`; `ALLOWLIST`.

Behaviour: refuse (exit 2, one line, nothing written) when `os.geteuid()` does not own the state dir ("run it as the daemon user: sudo -u <user> switchboard backup …"), or `--out` is under an agent-reachable place above, or `--out`'s parent is group- or world-writable; create `<out>/switchboard-backup-<YYYYMMDDTHHMMSSZ>/` with `os.mkdir(..., 0o700)` (an existing name gets `-2`, `-3`, …, never overwritten); copy the graph saves file **first** and `switchboard.db` **second**, each with `sqlite3.connect(f"file:{src}?mode=ro", uri=True).backup(sqlite3.connect(dest))` into a 0600 file (a missing saves file is recorded `absent`); copy `publication/` and `repos.yaml` (when in the state dir) with `shutil.copy2`, 0600; nothing else; write `manifest.json` (`switchboard_version`, `schema_version`, `langgraph_pins`, `files: [{name, bytes, sha256, order}]`, `taken_at`, `daemon_user`); print the directory and one line per file.

**Failure modes:**
1. the backup of a database being written concurrently (a thread inserting events in a loop) opens and passes `PRAGMA integrity_check`;
2. the saves file is copied before Core's database (`order` in the manifest);
3. the backup dir is 0700 and its files 0600;
4. a second backup in the same second gets `-2`, the first untouched;
5. **(S6)** planted `gh/hosts.yml`, `linear/key`, `git/remote.gitconfig`, `hooks/x.log` and `validation/x.log` in the state dir are absent from the backup;
6. the live files' bytes and mtimes are unchanged by the backup (read-only source);
7. **(S8)** `--out` under `worktree_root`, a repo path, an account dir, or with a world-writable parent is refused with exit 2 and nothing written;
8. **(S4)** run with a patched `os.geteuid` that does not own the state dir → exit 2 with the `sudo -u` line, nothing opened.

- [ ] **Step 1: Write the failing tests** (`tests/test_backup_cli.py`, `main(["backup", "--config", …, "--out", …])` against a temp config and state dir with a migrated Core DB and a `SaveStore` from Task 4).
- [ ] **Step 2: Run to verify failure.** Expected: FAIL (`invalid choice: 'backup'`).
- [ ] **Step 3: Implement** (≈ 180 lines).
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_backup_cli.py tests/test_cli.py -q && uv run ruff check . && uv run ruff format --check .`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/backup_cli.py switchboard/src/switchboard/cli.py switchboard/tests/test_backup_cli.py
git commit -m "feat(switchboard): M5 switchboard backup: online SQLite backup of Core and graph saves with a manifest

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 7: Graph specs, state and the compiled graphs (X1-X4 in the nodes)

**Model:** Opus (executor). **Wave:** 2. **Starts when:** T1, T2, T4 merged (not T3: the tests use a `ScriptedEngine` that provides the five engine names below; Task 8 integrates the real engine). **Budget:** ~60 min.

**Brief.** The two graphs as data (`deliver/1`, `review_stack/1`), the ids-only state, and the builder. Every acting node takes the workflow lock itself (X1), performs at most one Core action, and reports "no progress" and repeated `Conflict`s to the executor's per-invocation `Progress` (X2), never to graph state. The router follows Core, raises the divergence alarm, and routes a terminal `Wait` to `END` (X3). `TaskClosed` has its own node, `close` (X4). `await_outcome` interrupts with an ids-only payload for a `Wait` or a `hold`, and has no side effect before `interrupt()`.

**As-built interfaces (grep at `dbcbc62`):**
- `workflow/engine.py`: actions `StartAgentStep` (`:110`), `ReadOutput` (`:115`), `RaiseGate` (`:120`), `RunCoreStep` (`:125`), `StepRunEnded` (`:131`), `RaiseFailure` (`:137`), `Finish` (`:142`), `Wait` (`:147`), `TaskClosed` (`:152`, no `step_id`); `decide` (`:179`; returns `Wait("no open step")` and `Wait("unknown step kind …")`, `:203`); `RECIPE` (`:221`); `_advance`'s `"no open step"` log (`:704-705`).
- Task 3's names, which the `ScriptedEngine` fake provides with the same signatures: `decide_for(view)`, `async perform(view, action)`, `async fail_unexpected(wf_id, action, exc)`, `fingerprint(view)`, `workflow_lock(wf_id)` (re-entrant by task identity, like `_wf_lock` `:637`), and the dict `_waiting`.
- `workflow/records.py`: `TERMINAL` (`:21`, `:34`, includes `completed`), `STEP_KINDS` (`:22`, `:35`), `load_view` (`:553`), `WorkflowView` (`:519`); Task 2: `accepted_output_ids`, `transitions.mark_diverged`.
- `workflow/kinds.py`: `KindNotBuilt` (`:58`). `workflow/stack/kind.py`: `StackKind.decide` (`:75`); `workflow/stack/verdicts.py`: `next_step` (`:166`).
- `core/service.py`: `NotFound`. Task 4: `strict_serde` for the test saver.

**Files:**
- Create: `switchboard/src/switchboard/workflow/graph/spec.py`, `state.py`, `build.py`
- Test: `switchboard/tests/test_graph_spec.py`, `switchboard/tests/test_graph_build.py`

**Interfaces produced (`spec.py`, no LangGraph import):**

```python
"""Graph specifications (M5 spec §2.5). A spec is data: the phase nodes and the
edges the recipe declares. Routing is Core's (build.route); the declared edges
are an alarm (§2.6). Shipped specs are never edited: a recipe change is a new
version in GRAPHS, and CURRENT names what new admissions get."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

START, END = "__start__", "__end__"
SPECIAL = ("await_outcome", "failure", "finish", "close")  # close: X4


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


# deliver/1 = M4's RECIPE (workflow/engine.py:221), copied here as data so that a
# later edit of RECIPE cannot silently change a shipped graph.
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

(The old `TERMINAL_STATUSES` is gone: use `records.TERMINAL`.)

**Interfaces produced (`state.py`):**
- `GraphState` (spec §2.4).
- `@dataclass class Progress: hold: tuple[str, str] | None = None; conflicted: tuple | None = None` (X2; the executor keeps one per invocation, never in a save).
- `check_primitive(update: dict) -> dict` (raises `TypeError`); `initial_state(view, spec) -> GraphState`; `refs(core, view, *, last_node, action) -> dict`.
- `node_for(spec, view, action) -> str`: `Wait` → `END` for a terminal workflow, else `"await_outcome"`; `Finish` → `"finish"`; `RaiseFailure` → `"failure"`; `TaskClosed` → `"close"` (X4); `StartAgentStep`, `ReadOutput`, `RaiseGate`, `StepRunEnded`, `RunCoreStep` → the kind of the step they name, which must be in `spec.phase_nodes` (else `ValueError`, a bug).
- `wait_key(view, action) -> list` (`[reason, workflow status, open step id, its state, run id, run status, question id]`); `wait_payload(view, action) -> dict` (`{"key", "reason", "step_id", "run_id", "question_id"}`); `mark_hash(mark: tuple) -> str` (sha256 of `repr(mark)`, 16 hex); `hold_payload(view, reason, mark) -> dict` (key `["hold", mark]`); `current_key(engine, view, action) -> list` (a `Wait` → `wait_key`; anything else → `["hold", mark_hash(engine.fingerprint(view))]`).
- `position_from(snapshot) -> dict`: `node` (`snapshot.next[0]`, or `"__end__"` when `next` is empty), `next`, `interrupt` payload, `save_id` (the snapshot config's `checkpoint_id`), `step_id`, `at`.

**Interfaces produced (`build.py`):**

```python
"""The compiled graphs (M5 spec §2, revision X1-X4). Every node and the router
are async and run on the event loop, each in its own child task; every
decision is read from Core. Acting nodes take the workflow lock themselves."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from switchboard.core.service import NotFound
from switchboard.workflow import kinds, records, transitions
from switchboard.workflow.graph import deps, state as st
from switchboard.workflow.graph.spec import END, START, GraphSpec

log = logging.getLogger(__name__)
ACTING = ("failure", "finish", "close")


def _acting_node(spec: GraphSpec, engine: Any, progress_of: Callable[[str], st.Progress],
                 name: str):
    async def node(state: st.GraphState) -> dict:
        wf_id = state["workflow_id"]
        progress = progress_of(wf_id)
        async with engine.workflow_lock(wf_id):  # X1: this task owns the lock
            try:
                view = records.load_view(engine.core, wf_id)
                action = engine.decide_for(view)
            except (kinds.KindNotBuilt, NotFound) as exc:
                progress.hold = (str(exc), "not-decidable")
                return {"last_node": name}
            if st.node_for(spec, view, action) != name:
                return {"last_node": name}  # Core moved on: route again, do nothing
            mark = engine.fingerprint(view)
            engine._waiting.pop(wf_id, None)
            try:
                await engine.perform(view, action)
            except transitions.Conflict as exc:  # X2: M4's double-Conflict rule
                if progress.conflicted == mark:
                    log.error("workflow %s: %s, and nothing moved", wf_id, exc)
                    await engine.fail_unexpected(wf_id, action, exc)
                else:
                    progress.conflicted = mark
                return {"last_node": name}
            except Exception as exc:  # never escape into LangGraph (spec §5.2)
                log.exception("workflow %s: node %s failed", wf_id, name)
                await engine.fail_unexpected(wf_id, action, exc)
            after = records.load_view(engine.core, wf_id)
            if engine.fingerprint(after) == mark:  # X2: the action changed nothing
                reason = engine._waiting.setdefault(wf_id, "in progress")
                progress.hold = (reason, st.mark_hash(mark))
            return st.check_primitive(st.refs(engine.core, after, last_node=name,
                                              action=action))

    node.__name__ = f"node_{name}"
    return node


def _await_node(spec: GraphSpec, engine: Any, progress_of: Callable[[str], st.Progress]):
    from langgraph.types import interrupt

    from switchboard.workflow.engine import Wait

    async def await_outcome(state: st.GraphState) -> dict:
        wf_id = state["workflow_id"]
        progress = progress_of(wf_id)
        view = records.load_view(engine.core, wf_id)
        try:
            action = engine.decide_for(view)
        except kinds.KindNotBuilt as exc:
            action, progress.hold = None, progress.hold or (str(exc), "not-decidable")
        # No side effect before interrupt(): this node re-runs from its start on
        # resume (contract test 1) and only re-reads Core.
        if isinstance(action, Wait):
            if view.workflow.status in records.TERMINAL:
                return {"last_node": "await_outcome"}  # X3: the router ends the thread
            if action.reason == "no open step":
                log.error("workflow %s has no open step and no outcome", wf_id)
            interrupt(st.wait_payload(view, action))
        elif progress.hold is not None:  # X2: parked until the fingerprint changes
            interrupt(st.hold_payload(view, *progress.hold))
        return {"last_node": "await_outcome"}

    return await_outcome


def _router(spec: GraphSpec, engine: Any, progress_of: Callable[[str], st.Progress]):
    async def route(state: st.GraphState) -> str:
        wf_id = state["workflow_id"]
        last = state.get("last_node", START)
        progress = progress_of(wf_id)
        if progress.hold is not None and last != "await_outcome":
            return "await_outcome"  # X2
        view = records.load_view(engine.core, wf_id)
        try:
            action = engine.decide_for(view)
        except kinds.KindNotBuilt as exc:
            progress.hold = (str(exc), "not-decidable")
            return "await_outcome"
        target = st.node_for(spec, view, action)  # X3: a terminal Wait is END
        if target != END and not spec.allowed(last, target):
            step = getattr(action, "step_id", None)
            log.error("workflow %s: graph %s diverged %s -> %s", wf_id, spec.name, last, target)
            transitions.mark_diverged(engine.core, wf_id, src=last, dst=target, step_id=step,
                                      action=type(action).__name__)
        return target  # Core decides; the declared edges only raise the alarm

    return route


def compile_graph(spec: GraphSpec, engine: Any, saver: Any,
                  progress_of: Callable[[str], st.Progress]) -> Any:
    deps.require_langgraph()
    from langgraph.graph import StateGraph

    g = StateGraph(st.GraphState)
    for name in (*spec.phase_nodes, *ACTING):
        g.add_node(name, _acting_node(spec, engine, progress_of, name))
    g.add_node("await_outcome", _await_node(spec, engine, progress_of))
    targets = [*spec.nodes, END]
    route = _router(spec, engine, progress_of)
    g.add_conditional_edges(START, route, targets)
    for name in spec.nodes:
        g.add_conditional_edges(name, route, targets)
    return g.compile(checkpointer=saver)
```

**Failure modes:**
1. `DELIVER_V1.edges == edges_from_recipe(engine.RECIPE)`: an edit of M4's `RECIPE` without a new graph version fails here;
2. `STACK_V1` covers every transition `StackKind`'s recipe makes for stacks of 1-8 PRs (enumerated from `verdicts.next_step`);
3. every node function and the router are coroutine functions (`inspect.iscoroutinefunction` over the factories' products; compiled nodes are `RunnableSeq` wrappers, so not over those);
4. a node whose action belongs to another node returns `{"last_node": …}` and calls nothing (a recording `ScriptedEngine`);
5. a `Conflict` once → the router re-decides; a second `Conflict` on the same mark in one invocation → `fail_unexpected` exactly once; another exception → `fail_unexpected` exactly once; a `BaseException` propagates and leaves the node pending;
6. `await_outcome` calls `interrupt` only for a `Wait` or a `hold`, with an ids-only payload; a terminal `Wait` interrupts nothing and the router routes to `END` (X3);
7. the router follows Core to an undeclared target and records exactly one `graph.diverged`; `END` never counts as a divergence;
8. `check_primitive` refuses a non-primitive value;
9. `node_for` maps every action class of `decide` and M4b's kinds, `TaskClosed` to `close` (X4), and a terminal workflow's `Wait` to `END`;
10. with a `ScriptedEngine` whose `decide_for` walks a scripted list of views (plan → wait → gate → wait → build …), one `ainvoke` from `START` visits the nodes in recipe order and stops at `await_outcome` with the expected payload (in-memory saver with Task 4's `strict_serde`);
11. **(X1)** while `perform` runs, the workflow lock is held by the node's task, not by the invoking task (the fake's `workflow_lock` records the owner); a `perform` that re-enters `engine.workflow_lock(wf_id)` (as `_close_workflow` does) completes;
12. **(X2)** a `perform` that changes nothing sets `hold`; the invocation then parks at `await_outcome` with key `["hold", <mark hash>]` after exactly one execution of the phase node;
13. **(X4)** a scripted `TaskClosed` routes to `close`, which performs it once under the lock, then `END`.

- [ ] **Step 1: Write the failing tests** (`tests/test_graph_spec.py` for 1, 2, 8, 9; `tests/test_graph_build.py` for 3-7 and 10-13, with a `ScriptedEngine`: `core` = a real `Core` with one workflow (`core_db` + `make_task` + `create_workflow`), `decide_for` returns scripted actions, `perform` records calls and applies scripted row changes through `transitions`, `fingerprint` hashes the scripted view, `workflow_lock` re-enters by task identity, `_waiting` a dict).
- [ ] **Step 2: Run to verify failure.** Expected: FAIL (`ModuleNotFoundError: switchboard.workflow.graph.spec`).
- [ ] **Step 3: Implement** as above (`state.py` ≈ 150 lines).
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_graph_spec.py tests/test_graph_build.py tests/test_langgraph_contract.py -q && uv run ruff check . && uv run ruff format --check .`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/graph/spec.py switchboard/src/switchboard/workflow/graph/state.py switchboard/src/switchboard/workflow/graph/build.py switchboard/tests/test_graph_spec.py switchboard/tests/test_graph_build.py
git commit -m "feat(switchboard): M5 deliver/1 and review_stack/1 graphs routed by Core rows, node-scoped locks

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 18: The repair command and the tick's re-kick

**Model:** Sonnet (small, mechanical; the rules are given). **Wave:** 2. **Starts when:** T2, T3 merged. **Budget:** ~25 min.

**Brief.** `switchboard workflow executor <wf_id> python` (spec §7.4): the operator's one-way repair for a LangGraph workflow whose executor is unavailable. It writes Core through `store.connect`, so it runs only as the state dir's owner (S4). The daemon's tick re-kicks a workflow parked on an executor problem once its executor changed (E27), so the repair is picked up within one tick (10 s).

**As-built interfaces (grep at `dbcbc62`):**
- `cli.py`: the `add_parsers(sub)` pattern (`:92-160`); Core opened from a CLI has precedent (`cli.py:399`, `stack_cli.py`, `repo_cli.py:56`): `store.connect(config.settings.db_path)` → `Core`.
- `app.py`: `tick_forever` (`:389`), its `try` block with `pump_queue`, `check_stalls`, `add_agent_seconds`, `engine.check_budgets()` (`:398-409`).
- Task 2: `transitions.set_executor(core, wf_id, to="python", by="operator")`; Task 3: `engine._executor_waits: dict[str, str]` (wf id → the executor it waited on), `engine.kick`, `records.TERMINAL`.

**Files:**
- Create: `switchboard/src/switchboard/workflow_cli.py`
- Modify: `switchboard/src/switchboard/cli.py` (fenced: `workflow_cli.add_parsers(sub)`), `switchboard/src/switchboard/workflow/engine.py` (fenced `# M5 Task 18`: `rekick_executor_waits`), `switchboard/src/switchboard/app.py` (fenced: one call in the tick)
- Test: `switchboard/tests/test_workflow_cli.py`

**Interfaces produced:**
- `workflow_cli.add_parsers(sub)`: `switchboard workflow executor <wf_id> python [--config <dir>]`. Success prints "workflow <id> now runs on the python executor; the daemon picks it up within 10 s" and exits 0. Exit 2 with one line for: an effective uid that does not own the state dir ("run it as the daemon user: sudo -u <user> switchboard workflow executor …"), an unknown id, a workflow already on Python, a target other than `python`.
- `DeliveryEngine.rekick_executor_waits() -> list[str]`: for each `(wf_id, waited_on)` in `_executor_waits`: a missing or terminal workflow is dropped; one whose `executor` is no longer `waited_on` is dropped and kicked; the kicked ids are returned. One Core read per entry; nothing else.
- `tick_forever`: `engine.rekick_executor_waits()` after `await engine.check_budgets()`, inside the same `try`.

**Failure modes:**
1. the command moves a LangGraph workflow to Python and writes `workflow.executor_changed` (`by: operator`); the graph thread row stays;
2. the four refusals exit 2 with their line and write nothing;
3. a workflow parked on `ExecutorUnavailable` is kicked by the next `rekick_executor_waits()` after the repair, and only once; a terminal one is dropped without a kick; a still-LangGraph one stays parked;
4. the tick calls it after the caps, and a failure inside it is logged like the rest of the tick (never stops the tick).

- [ ] **Step 1: Write the failing tests** (`tests/test_workflow_cli.py`: `main(["workflow", "executor", …])` against a temp config; `rekick_executor_waits` on `workflow_fixtures.world` with `_executor_waits` filled by hand).
- [ ] **Step 2: Run to verify failure.** Expected: FAIL (`invalid choice: 'workflow'`).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_workflow_cli.py tests/test_cli.py tests/test_app.py -q && uv run ruff check . && uv run ruff format --check .`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow_cli.py switchboard/src/switchboard/cli.py switchboard/src/switchboard/workflow/engine.py switchboard/src/switchboard/app.py switchboard/tests/test_workflow_cli.py
git commit -m "feat(switchboard): M5 repair command to the python executor, picked up by the tick

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 8: `LangGraphExecutor` and app wiring

**Model:** Opus (executor). **Wave:** 3. **Starts when:** T3, T5, T7 merged. **Budget:** ~75 min.

**Brief.** `LangGraphExecutor.run` (spec §5.2): one invocation per thread at a time through its own **invocation lock** (never the workflow lock, X1); resume a parked thread only when Core's key changed (a `Wait` key, or X2's `hold` key); replay a pending node after a crash; start from `START` otherwise; record the position. Errors: an unreadable save starts a new generation (E6); a graph-store error is `ExecutorUnavailable` (E29). Wire acceptance into the lifespan, only when needed (E25), and give `build()` a `saver_factory` for the E2E crash hooks. The old `capacity_blocked` is dropped: M4's `_still_waiting` already keeps capacity waits from writing anything (E33).

**As-built interfaces (grep at `dbcbc62`):**
- `app.py`: `build(config, runtimes=None, *, …, process_probe=None)` (`:97-122`), `env = os.environ if environ is None else environ` (`:124`), the lifespan (`:431`): `await manager.recover()` (`:432`), `manager.heartbeat.resume_from_snapshots(core.clock())` (`:435`), `engine.recover()` (`:438`), `event_hooks.start()` (`:459`), `await engine.stop()` (`:486`).
- `workflow/engine.py`: `start_waiting_step` (`:1614`) and `_still_waiting` (`:1652`) (unchanged: a capacity wait returns `StartWaiting`, `core/runs.py:210`, before touching the step or calling `advance`); `_spawn` (`:578`, unchanged); Task 3's `executor_status`, `_executors`, `_executor_waits`, `executor_for`, `_run_executor`; `_waiting`.
- Task 5: `acceptance.needed`, `not_started`, `run_acceptance`; Task 4: `SaveStore.open(path, saver_factory=…)`, `saves_path`, `SaveFileProblem`; Task 7: `compile_graph(spec, engine, saver, progress_of)`, `state.Progress`, `current_key`, `initial_state`, `position_from`, `spec.GRAPHS`; Task 2: `ensure_graph_thread`, `reset_graph_thread`, `record_graph_position`, `records.graph_thread`.
- `langgraph.errors.GraphRecursionError` (`langgraph/errors.py:45`).
- Tests: `workflow_fixtures.World` builds `DeliveryEngine` directly (`tests/workflow_fixtures.py:299-353`) and has no delivery parameter (settings at `:577-603`); add a fenced variant with `settings.model_copy(update={"delivery": …})` and call `await engine.start_executors()` yourself.

**Files:**
- Create: `switchboard/src/switchboard/workflow/graph/executor.py`
- Modify: `switchboard/src/switchboard/workflow/engine.py` (fenced `# M5 Task 8`: `saver_factory`, `start_executors`), `switchboard/src/switchboard/app.py` (fenced: `build(saver_factory=None)`, lifespan)
- Test: `switchboard/tests/test_graph_executor.py`

**Interfaces produced (`graph/executor.py`):**

```python
"""LangGraphExecutor (M5 spec §5.2, revision X1-X3). Called by
DeliveryEngine.advance WITHOUT the workflow lock: it holds its own invocation
lock per thread, and the graph's acting nodes take the workflow lock. Resumes
a parked thread only when Core's key changed; replays a pending node after a
crash; starts from START otherwise."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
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
        self._invoking: dict[str, asyncio.Lock] = {}  # one invocation per thread (X1)
        self._progress: dict[str, st.Progress] = {}  # per invocation (X2)

    async def start(self) -> None:  # the store is opened by acceptance (Task 5)
        return None

    async def stop(self) -> None:
        if self.store is not None:
            await self.store.close()
            self.store = None

    def progress(self, wf_id: str) -> st.Progress:
        return self._progress.setdefault(wf_id, st.Progress())

    def _graph(self, name: str | None) -> tuple[gspec.GraphSpec, Any]:
        spec = gspec.GRAPHS.get(name or "")
        if spec is None:
            raise ExecutorNotBuilt(f"graph {name} is not in this daemon")
        if self.store is None:
            raise ExecutorUnavailable("the graph saves store is not open")
        if name not in self._compiled:
            from switchboard.workflow.graph.build import compile_graph

            self._compiled[name] = compile_graph(spec, self.engine, self.store.saver,
                                                 self.progress)
        return spec, self._compiled[name]

    async def run(self, engine: Any, wf_id: str) -> None:
        lock = self._invoking.setdefault(wf_id, asyncio.Lock())
        async with lock:  # a kick spawned inside a node waits here, not on the workflow lock
            await self._run(engine, wf_id)

    async def _state(self, graph: Any, wf_id: str, cfg: dict) -> Any:
        try:
            return await graph.aget_state(cfg)
        except (sqlite3.Error, OSError) as exc:  # the store itself (E29)
            raise ExecutorUnavailable(f"graph saves unavailable: {exc}") from exc
        except Exception as exc:  # an unreadable save (refused tag, corrupt row): E6
            log.exception("workflow %s: save of %s unreadable", wf_id,
                          cfg["configurable"]["thread_id"])
            thread = transitions.reset_graph_thread(self.engine.core, wf_id, error=repr(exc))
            cfg["configurable"]["thread_id"] = thread.thread_id
            return await graph.aget_state(cfg)

    async def _run(self, engine: Any, wf_id: str) -> None:
        from langgraph.errors import GraphRecursionError
        from langgraph.types import Command

        from switchboard.workflow.engine import Wait

        core = engine.core
        wf = records.get_workflow(core, wf_id)
        spec, graph = self._graph(wf.executor_version)
        thread = transitions.ensure_graph_thread(core, wf_id, graph=spec.name)
        cfg = {"configurable": {"thread_id": thread.thread_id},
               "recursion_limit": RECURSION_LIMIT}
        snap = await self._state(graph, wf_id, cfg)
        view = records.load_view(core, wf_id)
        action = engine.decide_for(view)  # KindNotBuilt: advance waits with it
        key = st.current_key(engine, view, action)
        if snap.interrupts:
            parked = snap.interrupts[0].value or {}
            if parked.get("key") == key:  # nothing Core recorded changed: no resume, no save
                engine._waiting[wf_id] = parked.get("reason") or getattr(action, "reason",
                                                                         "in progress")
                return
            graph_input: Any = Command(resume={"cause": "kick"})
        elif snap.next:
            graph_input = None  # a node was pending at a crash: replay it
        else:
            graph_input = st.initial_state(view, spec)
        self._progress[wf_id] = st.Progress()
        try:
            await graph.ainvoke(graph_input, cfg, durability="sync")
        except GraphRecursionError:
            log.error("workflow %s did not settle within %d graph steps", wf_id,
                      RECURSION_LIMIT)
        except (sqlite3.Error, OSError) as exc:  # a save failed: Core may be ahead (a replay)
            raise ExecutorUnavailable(f"graph saves unavailable: {exc}") from exc
        finally:
            done = self._progress.pop(wf_id, None)
        after = await self._state(graph, wf_id, cfg)
        transitions.record_graph_position(core, wf_id, st.position_from(after))
        final = engine.decide_for(records.load_view(core, wf_id))
        if isinstance(final, Wait):
            engine._waiting[wf_id] = final.reason
        elif done is not None and done.hold is not None:
            engine._waiting.setdefault(wf_id, done.hold[0])
        else:
            engine._waiting.pop(wf_id, None)

    async def history(self, wf_id: str, limit: int = 50) -> list[dict]:
        thread = records.graph_thread(self.engine.core, wf_id)
        if thread is None or self.store is None:
            return []
        _, graph = self._graph(thread.graph)
        cfg = {"configurable": {"thread_id": thread.thread_id}}
        return [st.position_from(s) async for s in graph.aget_state_history(cfg, limit=limit)]

    def describe(self, engine: Any, wf: records.Workflow) -> dict:
        return {"name": "langgraph", "version": wf.executor_version,
                "thread": records.graph_thread(engine.core, wf.id)}
```

(`_invoking` entries of terminal workflows may be dropped when no task holds or waits for them, with a users count as `_wf_lock` does (Task 11b M2); keeping them is also correct.)

**Engine (fenced `# M5 Task 8`):**
- `saver_factory: Any = None` attribute (set by `build()`; tests inject the crashing saver).
- `async start_executors(self, *, env: Mapping[str, str] | None = None) -> None`: import `acceptance` and `saves` lazily (an `ImportError` → `executor_status["langgraph"]` failed with `"import: …"`); if `not acceptance.needed(self.core, settings)` → `executor_status["langgraph"] = acceptance.not_started()` and return; else `result, store = await acceptance.run_acceptance(saves.saves_path(settings), env=env or os.environ, state_dir=settings.db_path.parent, store_factory=partial(saves.SaveStore.open, saver_factory=self.saver_factory))`; record one `executor.acceptance` event (`core.record_event("daemon", "daemon", "executor.acceptance", **result.as_event())`); set the status; on success build the `LangGraphExecutor` with the open store into `self._executors["langgraph"]`. Never raises (a broken LangGraph never stops the daemon).

**App (fenced):** `build(..., saver_factory: Any | None = None)` stores it on the engine; lifespan: `await engine.start_executors(env=env)` after `manager.heartbeat.resume_from_snapshots(...)` and before `engine.recover()`; `engine.stop()` (already awaited at shutdown) closes the store through Task 3's loop.

**Failure modes** (real Core + `RunManager` + `FakeRuntime` through `workflow_fixtures.world` with `delivery.executor: langgraph`, a real `SaveStore` in `tmp_path`, `await engine.start_executors()`):
1. a LangGraph delivery reaches the plan gate with one plan run, one `graph_threads` row, the thread parked at `await_outcome` with the question id in its payload;
2. ten kicks with nothing changed write no save (`aget_state_history` length unchanged) and no Core row;
3. answering the gate resumes once and starts one build run;
4. a node pending at a simulated crash (a node raising `m4_harness.Crash` once) is replayed by the next kick with `None` input and the effect happens once;
5. an unreadable save (the newest save row's blob overwritten with junk, or its type tag set to `json`, by raw SQL on the file) → generation 2, the old rows still in the file, the workflow continues;
6. a graph-store error (`sqlite3.OperationalError` from a patched saver) → `ExecutorUnavailable`, the workflow waits with "graph saves unavailable: …", no step failed (E29);
7. a Python workflow kicked in the same daemon never gets a `graph_threads` row and its rows match a Python-only run;
8. acceptance failing at startup: the LangGraph workflow's `waiting_reason` is "the langgraph executor is not available: …", no step failed, a new admission is Python with the reason; `set_executor` to python then lets it finish after `rekick_executor_waits()`;
9. a capacity wait for a LangGraph review step: `start_waiting_step` returns `StartWaiting` with no CAS and no save while the only Codex account cools (M4's `_still_waiting`, unchanged);
10. `GraphRecursionError` is logged and the next kick continues;
11. `engine.stop()` closes the store and a rebuilt app reopens it; with `executor: python` and no pinned workflow, `start_executors` imports no LangGraph module and creates no saves file (E25);
12. **(X1)** the publish node's `finish_delivered` → `close_task` → `after_close` → `_close_workflow` completes (no deadlock, bounded by `asyncio.wait_for`); a `fail_step` inside a node that stops a run (→ `run_stopped` → `kick`) produces a second `advance` that waits for the invocation lock: at most one invocation of the thread at any time (an instrumented counter);
13. **(X2)** a start meeting `WorkspaceBusy` costs one node execution and at most two saves per kick, and the busy timer's re-kick resumes once the holder released.

- [ ] **Step 1: Write the failing tests** (`tests/test_graph_executor.py`, one per failure mode).
- [ ] **Step 2: Run to verify failure.** Expected: FAIL.
- [ ] **Step 3: Implement** as above.
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_graph_executor.py tests/test_executors.py tests/test_app.py tests/test_graph_build.py -q && uv run ruff check . && uv run ruff format --check .`, then in a scratch test run `test_m4_harness_smoke`'s world with `World(..., delivery={"executor": "langgraph"})` and record the result (the env switch arrives with Task 10). Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/graph/executor.py switchboard/src/switchboard/workflow/engine.py switchboard/src/switchboard/app.py switchboard/tests/test_graph_executor.py
git commit -m "feat(switchboard): M5 LangGraph executor: invocation lock, resume on Core changes, replay after crashes

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 9: API: executor read models and the graph endpoint

**Model:** Sonnet (mechanical read models). **Wave:** 4. **Starts when:** T8 merged. **Budget:** ~40 min.

**Brief.** Read models for the executor and the graph position (spec §10), from Core only (`graph_threads`, the `workflow.admitted` event); the graph saves file is read only by `GET /api/workflows/{id}/graph`'s history. A terminal workflow shows `node: "__end__"` (X3). New routes are read-only `GET`s under the `/api` router, so they inherit login and same-origin checks (S3).

**As-built interfaces (grep at `dbcbc62`):**
- `web/models.py`: `TaskDetailOut` (`:140`), `DeliveryOut` (`:481`, "plan review I8: was WorkflowOut").
- `web/workflow_api.py`: `delivery_out(core, engine, wf)` (`:286`; synchronous; `engine` may be `None`), `workflow_router(manager, engine)`.
- `web/stack_models.py`: `StackSnapshotOut` (`:110`); `web/stack_api.py`: where it is built (around `:231`) and `stack_router(manager, engine)`. A stack task's `TaskDetailOut.delivery` is `None` (M4b Task 12): the executor goes on `StackSnapshotOut`.
- `web/api.py`: sub-routers included at `:795-799` (`persona_router`, `workflow_router`, `linear_router`, `stack_router`, M4R's `health_router`); the `/api` router carries `require_login` and `require_same_origin`; the "engine off → 409" convention of `workflow_router` and `stack_router`.
- Task 8: `engine._executors`, `executor_status`, `LangGraphExecutor.history`, `_executor_waits`; Task 2: `records.graph_thread`; Task 7: `spec.GRAPHS`, `DELIVER_V1`, `STACK_V1`, `SPECIAL`.

**Files:**
- Create: `switchboard/src/switchboard/workflow/graph/observe.py`, `switchboard/src/switchboard/web/executor_api.py`
- Modify: `switchboard/src/switchboard/web/models.py`, `web/workflow_api.py` (fill `DeliveryOut.executor`), `web/stack_models.py` and `web/stack_api.py` (`StackSnapshotOut.executor`), `web/api.py` (include `executor_router(manager, engine)` after M4R's line), `switchboard/web-ui/openapi.json`, `switchboard/web-ui/src/api/schema.d.ts` (regenerated)
- Test: `switchboard/tests/test_api_executor.py`

**Interfaces produced (`web/models.py`, fenced):**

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
    node: str | None = None             # "__end__" for a terminal workflow (X3)
    next: list[str] = []
    waiting_on: WaitingOnOut | None = None
    invocations: int = 0
    diverged: int = 0
    updated_at: str | None = None


class GraphNodeOut(BaseModel):
    name: str
    kind: Literal["phase", "await", "failure", "finish", "close"]
    edges: list[str]


class GraphPointOut(BaseModel):
    node: str | None
    step_id: str | None
    save_id: str | None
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
    saves_bytes: int | None = None
# end M5 Task 9
```

`DeliveryOut.executor: ExecutorOut | None = None` and `StackSnapshotOut.executor: ExecutorOut | None = None` (defaulted, so the M4 and M4b shapes stay valid).

`web/executor_api.py`: `executor_router(manager, engine) -> APIRouter` with `GET /executor` → `ExecutorStatusOut` and `GET /workflows/{wf_id}/graph` → `GraphOut` (404 for an unknown workflow; for a Python workflow `graph` is `"python"`, `nodes` the recipe's phases from `DELIVER_V1`/`STACK_V1` for display, `history: []`); both `async def`; engine off → 409. `observe.py` (≈ 120 lines): `executor_out(engine, wf)` (sync; `engine` may be `None`), `graph_out(engine, wf_id)` (async), `executor_status(engine)`.

**Failure modes:**
1. a Python delivery's `delivery.executor` is `{name: python, version: null, reason: "setting"}` and no save is read (`LangGraphExecutor.history` patched to fail the test if called);
2. a LangGraph delivery at the plan gate shows `node: await_outcome`, `waiting_on.question_id` = the gate's id, `diverged: 0`;
3. `/graph` lists the seven phases and the four special nodes in order, with declared edges, and at most 50 history points with `save_id`s;
4. an unavailable executor shows `available: false` and the reason;
5. a cancelled LangGraph workflow shows `node: "__end__"` whatever `graph_threads` says (X3);
6. `/api/executor` shows the setting, what new admissions get and why, and every acceptance check (or the "not started" status);
7. a stack review's `StackSnapshotOut.executor` is filled; the stack task's `delivery` stays `None`;
8. the OpenAPI document is regenerated and `tests/test_openapi.py` passes;
9. the routes refuse an unauthenticated and a cross-origin request like every other `/api` route.

- [ ] **Step 1: Write the failing tests** (`tests/test_api_executor.py`, `workflow_fixtures.world` through `TestClient`).
- [ ] **Step 2: Run to verify failure.** Expected: FAIL.
- [ ] **Step 3: Implement**, then `uv run switchboard openapi --out web-ui/openapi.json && (cd web-ui && npm run gen:api)`.
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_api_executor.py tests/test_openapi.py tests/test_api_workflow.py -q && uv run ruff check . && uv run ruff format --check . && (cd web-ui && npm test && npm run build)`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/graph/observe.py switchboard/src/switchboard/web switchboard/web-ui/openapi.json switchboard/web-ui/src/api/schema.d.ts switchboard/tests/test_api_executor.py
git commit -m "feat(switchboard): M5 executor and graph read models in the API

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 10: M5 E2E harness: executor switch, crash hooks, socket guard, companion artifacts

**Model:** Sonnet (E2E-only; every hook is specified). **Wave:** 4. **Starts when:** T0, T8 merged. **Budget:** ~45 min.

**Brief.** Let every E2E `World` run under either executor (`SWITCHBOARD_E2E_EXECUTOR`), add the crash points R1-R9 and R12 as one-shot arms raising `m4_harness.Crash`, a socket guard, and companion graph artifacts. A new `tests/e2e/conftest.py` makes the parity rule hold for **every** artifact writer (some M4S tests write artifacts outside the harness): under LangGraph, `SWITCHBOARD_UPDATE_ARTIFACTS` is ignored for non-M5 tests, and companions are rewritten only with `SWITCHBOARD_UPDATE_GRAPH_ARTIFACTS=1`.

**As-built interfaces (grep at `dbcbc62`):**
- `tests/e2e/m4_harness.py`: `World` (`:364`), `__init__(..., delivery: dict | None = None, …)` (`:367-377`, merged into the settings at `:487`), `start` (`:533`) with its own `build(...)` call (`:543`), `restart` (`:568`), `write_artifact` (`:840`), `Crash(BaseException)` (`:1136`), `stop_while_blocked` (`:1188`), `gh_calls` (`:1205`), `enable_bare_reflog` (`:1211`), `bare_reflog` (`:1216`), `notices` (`:1226`), `write_world_artifact` (`:1245`).
- Subclasses pass `**kw`: M4L `LinearWorld` (`tests/e2e/m4l_harness.py:59`, wraps the module-global `build` in `start`, `:94-110`), M4b `StackWorld` (`tests/e2e/m4b_harness.py:350`), M4R `M4RWorld` (`tests/e2e/m4r_harness.py:202`; its `start` wraps `build` to add `process_probe=`, `:276-284`), `M4R16World` (`:1050`), `M4RLinearWorld` (`:1249`); M4S `tests/e2e/m4s_harness.py`. Keywords given to `build(...)` in `World.start` flow through both wrappers.
- Artifact writers that read `SWITCHBOARD_UPDATE_ARTIFACTS` outside `m4_harness`: `m4s_harness.py:31`, `test_m4s_credential_canary.py`, `test_m4s_exfil_scan.py`, `test_m4s_published_text.py`, and the `*_server.py` browser servers (not part of parity).
- Do **not** use `tests/workflow_fixtures.SimulatedCrash` (`:1246`): it is an `Exception`, so a crash would become a failure question.
- Precedent for disabling kicks after a crash: `tests/e2e/test_m4_restart_steps.py:129` patches `engine.kick`.
- Crash-point targets: `RunManager.start_step_or_wait` (`core/runs.py:793`), `gitops.push_sha`, `github_pr.gh_login`, `github_pr.create_pr`, `DeliveryEngine.finish_delivered` (`engine.py:1277`), `HookLifecycle.before_publish` (`workflow/hook_lifecycle.py:369`); precedent for wrapping gh: `tests/e2e/test_m4_restart_publication.py:158`.
- Task 8: `build(..., saver_factory=…)`; Task 4: `SaveStore`; `AsyncSqliteSaver.aput`, `aput_writes` (match the pinned signature; Task 1's contract records it).

**Files:**
- Create: `switchboard/tests/e2e/m5_harness.py`, `switchboard/tests/e2e/conftest.py`, `switchboard/tests/e2e/test_m5_harness_smoke.py`
- Modify: `switchboard/tests/e2e/m4_harness.py` (fenced `# M5 Task 10`)

**Interfaces produced (`m5_harness.py`):**

```python
class CrashArm:
    """One-shot: raises m4_harness.Crash the first time `when()` holds at its
    hook, then disarms; kept across World.restart() (disarmed)."""

    def __init__(self, where: str, when: Callable[[], bool] = lambda: True) -> None:
        self.where, self.when, self.fired = where, when, False

    def check(self, where: str) -> None:
        if not self.fired and where == self.where and self.when():
            self.fired = True
            raise m4_harness.Crash(where)


def crashing_saver_factory(arm: CrashArm) -> Callable[..., Any]:
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    class CrashingSaver(AsyncSqliteSaver):
        async def aput(self, config, checkpoint, metadata, new_versions):
            arm.check("aput")  # before the save is written
            return await super().aput(config, checkpoint, metadata, new_versions)

        async def aput_writes(self, config, writes, task_id, task_path=""):
            arm.check("aput_writes")
            return await super().aput_writes(config, writes, task_id, task_path)

    return CrashingSaver
```

and `install_socket_guard(monkeypatch) -> list[str]` (patches `socket.socket.connect`/`connect_ex` and `socket.create_connection`; loopback and `AF_UNIX` pass, anything else is recorded and refused with `OSError`); `WORLDS: list` (every `World` started in the test, registered by `World.start`); `arm(world, point) -> CrashArm` for the table below; `crashed(world) -> bool`; `effects(world) -> dict` (`runs_per_step`, `candidates`, `remote_updates` via `bare_reflog`, `prs` via `gh_calls`, `notices` via `notices`, `outputs_accepted`, `hook_runs`, `diverged`); `graph_trace(world) -> list` (distinct `(node, step alias, action)` in order, from `graph_threads` and `aget_state_history`); `write_companion(world, name)` → `tests/e2e/artifacts/m5_graph/<name>.graph.e2e.json` (`trace`, `interrupts`, `diverged`, `outbound_connections`), compared unless `SWITCHBOARD_UPDATE_GRAPH_ARTIFACTS=1`.

`m4_harness.py` (fenced): `World.__init__(..., executor: str | None = None, crash: CrashArm | None = None)`: `executor or os.environ.get("SWITCHBOARD_E2E_EXECUTOR") or "python"` merged into `delivery["executor"]`; `World.executor`; `World.start` passes `saver_factory=crashing_saver_factory(self.crash) if self.crash else None` to `build(...)` only under LangGraph, and appends the world to `m5_harness.WORLDS`; after an arm fires, `engine.kick` is replaced by a no-op until `restart()`.

`conftest.py` (autouse, only when `SWITCHBOARD_E2E_EXECUTOR=langgraph`): for a test whose module is not `test_m5_*`, `monkeypatch.delenv("SWITCHBOARD_UPDATE_ARTIFACTS", raising=False)`; install the socket guard; after the test, `write_companion` for every world in `WORLDS` that has a `graph_threads` row (name = the artifact name the test wrote, else the test's node id).

Crash points (spec §4.3):

| point | hook | `when` |
|---|---|---|
| R1 | wrap `engine.manager.start_step_or_wait`: call the original, then `arm.check("start")` | the step is `plan` |
| R2 | `CrashingSaver.aput` | the build step `succeeded` and a `freeze` step exists |
| R3 | `CrashingSaver.aput` | a candidate row exists |
| R4 | wrap `gitops.push_sha`: call the original (the remote moved), then check | always |
| R5 | wrap `github_pr.gh_login`: check before the original | the push op is `succeeded` |
| R6 | wrap `github_pr.create_pr`: call the original, then check | always |
| R7 | wrap the engine's `finish_delivered`: check before the original; **re-patched after every `restart()`** (each restart builds a new engine) | the workflow is `delivered` |
| R8 | `CrashingSaver.aput` | the plan gate question is answered and the build step is `pending` |
| R9 | `CrashingSaver.aput_writes` | a candidate row exists |
| R12 | wrap `engine.hooks.before_publish`: call the original, then check when it returned True (a repo `before_publish` workspace hook `/bin/true`, M4R `WorkspaceHook`) | always |

**Failure modes (the smoke test):**
1. `World(executor="langgraph")` boots, the startup acceptance passes, a delivery reaches the plan gate, `graph_threads` has one row;
2. the socket guard records nothing during that run and refuses a deliberate `socket.create_connection(("192.0.2.1", 80))`;
3. an armed R3 crash fires once, `crashed(world)` is true, no kick runs until `World.restart()`, which reopens the same saves file, and the delivery continues;
4. two runs produce byte-identical artifacts and companions;
5. under `SWITCHBOARD_E2E_EXECUTOR=langgraph` with `SWITCHBOARD_UPDATE_ARTIFACTS=1`, an M4 scenario's artifact is compared, not rewritten (a deliberately altered copy fails);
6. a `M4RWorld` and a `LinearWorld` under LangGraph boot with `saver_factory` passed through their `build` wrappers.

- [ ] **Step 1: Write the smoke test** (`tests/e2e/test_m5_harness_smoke.py`) → run red.
- [ ] **Step 2: Implement** (≈ 320 lines).
- [ ] **Step 3: Run twice.** Run: `cd switchboard && SWITCHBOARD_UPDATE_ARTIFACTS=1 SWITCHBOARD_UPDATE_GRAPH_ARTIFACTS=1 uv run pytest tests/e2e/test_m5_harness_smoke.py -q && uv run pytest tests/e2e/test_m5_harness_smoke.py tests/e2e/test_m4_harness_smoke.py tests/e2e/test_m4r_harness_smoke.py tests/e2e/test_m4l_harness_smoke.py -q && uv run ruff check . && uv run ruff format --check .`. Expected: PASS; `m4*` artifacts unchanged.
- [ ] **Step 4: Commit**

```bash
git add switchboard/tests/e2e/m5_harness.py switchboard/tests/e2e/conftest.py switchboard/tests/e2e/m4_harness.py switchboard/tests/e2e/test_m5_harness_smoke.py switchboard/tests/e2e/artifacts/m5_harness_smoke.e2e.json switchboard/tests/e2e/artifacts/m5_graph
git commit -m "test(switchboard): M5 E2E harness: executor switch, crash points, socket guard, graph companions

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 11: Dashboard: executor chip, graph panel, settings

**Model:** Sonnet (dashboard). **Wave:** 5. **Starts when:** T9 merged. **Budget:** ~45 min.

**Brief.** Show the executor on the workflow timeline header, a collapsible graph panel, the chip on the stack review page, and the acceptance table in Settings (spec §10). Data comes from `delivery.executor` / `StackSnapshotOut.executor` (no extra request) and, when the panel opens, one `GET /api/workflows/{id}/graph`.

**As-built interfaces (grep at `dbcbc62`):** `web-ui/src/components/WorkflowTimeline.tsx` (the timeline header; it renders steps, not events, so `graph.*` events do not show) and its test; `web-ui/src/pages/StackReviewPage.tsx`; `web-ui/src/pages/Settings.tsx`; `web-ui/src/pages/TaskDetail.tsx` (hosts the timeline; not edited); `api/types.ts`, `api/queries.ts`, `api/schema.d.ts` (regenerated by Task 9); `mockApi` in the component tests.

**Files:**
- Create: `switchboard/web-ui/src/components/ExecutorChip.tsx`, `GraphPanel.tsx`, `ExecutorSettings.tsx` and `*.test.tsx`
- Modify: `switchboard/web-ui/src/api/types.ts`, `api/queries.ts` (`useWorkflowGraph(wfId)`, `useExecutorStatus()`), `components/WorkflowTimeline.tsx` (chip in the header; panel collapsed under it), `pages/StackReviewPage.tsx` (chip), `pages/Settings.tsx` (executor section); all fenced `// M5 Task 11`

Behaviour: the chip reads "Python", or "LangGraph · deliver/1 · at review · waiting: agent working"; "finished" for `node: "__end__"`; amber with a count when `diverged > 0`; red "LangGraph unavailable: <reason>" when `available` is false. The panel (collapsed by default; one `useWorkflowGraph` request when opened) lists the phases in recipe order with the current node highlighted (`aria-current="step"`), then `await_outcome` with its reason and question link, then the last ten history points; on a phone it is a vertical list with no horizontal scroll. Settings shows the setting, what new admissions get and why, and the acceptance table with each fix line as text. No `dangerouslySetInnerHTML`; no agent or GitHub text here.

**Failure modes (vitest + testing-library with `mockApi`):**
1. a Python delivery renders "Python" and makes no `/graph` request;
2. the panel highlights the current node and shows the waiting question link;
3. `diverged` shows the warning;
4. an unavailable executor renders the reason;
5. a terminal workflow renders "finished";
6. the settings table renders a failed check's fix and the "not started" status;
7. at a 360 px viewport the panel stacks vertically (assert the class; the real width check is Task 16's).

- [ ] **Step 1: Write the failing component tests** → `cd switchboard/web-ui && npm test` FAIL.
- [ ] **Step 2: Implement.**
- [ ] **Step 3: Run.** `npm test && npm run build` → PASS.
- [ ] **Step 4: Commit**

```bash
git add switchboard/web-ui/src
git commit -m "feat(switchboard): M5 dashboard executor chip, graph panel and executor settings

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 12: E2E parity: every `test_m4*` scenario under LangGraph

**Model:** Opus (the pass finds executor bugs and fixes them in M5 code). **Wave:** 5. **Starts when:** T10 merged. **Budget:** ~90 min.

**Brief.** Run every M4, M4L, M4b, **M4S and M4R** E2E scenario under LangGraph against the same committed artifacts (spec §11.1, E30). A difference is an M5 bug: find the node or kick that changed what Core recorded and fix M5, never the artifact. Commit the companion graph artifacts. Turn the parity smoke stub green for both workflow kinds.

**As-built interfaces:** `tests/e2e/test_m4_delivery.py:105` `test_m4_delivery(tmp_path, monkeypatch)`; `tests/e2e/test_m4b_stack_review.py:59` `test_m4b_stack_review(tmp_path, monkeypatch)` (each builds its own `World`; import the **module** and call the function as an attribute, or pytest collects it again under Python); Task 10's `conftest.py` (the artifact rule), `SWITCHBOARD_UPDATE_GRAPH_ARTIFACTS`; the committed artifacts record `waiting_reason` texts ("agent working", capacity texts) — under LangGraph `waiting_reason` still asks `_decide` first, so X2's `hold` never changes them; `web-ui/package.json:17-21` (`e2e`, `e2e:m4`, `e2e:m4l`, `e2e:m4b`, `e2e:m4r`).

**Files:**
- Modify (turn the stub green): `switchboard/tests/e2e/test_m5_parity_smoke.py`
- Create (generated, committed): `switchboard/tests/e2e/artifacts/m5_graph/*.graph.e2e.json` (one per scenario that ran a graph)
- Modify only if the pass exposes a bug: M5 code (never an `m4*` artifact). A Python-specific assertion inside an `m4*` scenario (one that reads an engine internal) is adapted in that file in a fenced block and listed in the execution record.

The pass: `cd switchboard && SWITCHBOARD_E2E_EXECUTOR=langgraph uv run pytest tests/e2e/test_m4_*.py tests/e2e/test_m4l_*.py tests/e2e/test_m4b_*.py tests/e2e/test_m4s_*.py tests/e2e/test_m4r_*.py -q`.

`test_m5_parity_smoke.py` (in the default single-pass suite): `monkeypatch.setenv("SWITCHBOARD_E2E_EXECUTOR", "langgraph")`, then `import tests.e2e.test_m4_delivery as m4d; m4d.test_m4_delivery(tmp_path / "d", monkeypatch)` and the same for `test_m4b_stack_review`; asserts both Core artifacts match and both companions show `diverged: 0` and `outbound_connections: []`.

**Failure modes the pass exposes:** a graph that starts a step twice on a duplicate `run_idle`; a resume that skips a follow-up for a rejected output; a capacity wait that orders the FIFO queue differently; an M4b `StackKind.finish` reached twice; an M4L write-back derived twice; Telegram texts in a different order; a restart scenario (M4 restart steps and publication; M4b recovery; M4L resilience; M4R recovery and session-gone) that leaves a LangGraph thread parked on a stale wait; M4R's stall restart or cap question routed differently; M4S's exfil-scan question or hook-config refusal raised twice; a lock wait between nodes that reorders an M4R `after_run` hook.

- [ ] **Step 1: Replace the stub body**; run the pass red; fix M5 until green (an engine fix goes through the controller's Opus review if it touches `workflow/engine.py`).
- [ ] **Step 2: Generate companions twice**: `SWITCHBOARD_UPDATE_GRAPH_ARTIFACTS=1 SWITCHBOARD_E2E_EXECUTOR=langgraph uv run pytest tests/e2e/test_m4*_*.py -q`, then the same without the flag; `git diff --stat tests/e2e/artifacts` shows only `m5_graph/` files.
- [ ] **Step 3: Commit** (`test(switchboard): M5 parity: M4, M4L, M4b, M4S and M4R scenarios under LangGraph`).

---

### Task 13: E2E restart points R1-R9, R12 and the lock and progress rulings (X1, X2)

**Model:** Opus (replay and locks). **Wave:** 5. **Starts when:** T10 merged. **Budget:** ~75 min.

**Brief.** Prove no duplicate effect at every dangerous point (spec §4.3) and prove the two engine rulings end to end: X1 (node-scoped workflow lock and invocation lock: no deadlock on a close inside an action, never two invocations of a thread, M4R's reopen guard and stall handler serialised) and X2 (a busy workspace parks after one node, a persistent `Conflict` asks once).

**As-built interfaces:** Task 10's `m5_harness.arm`, `crashed`, `effects`, `graph_trace`, `write_companion`; `m4_harness.World`, `Agents`, `stop_while_blocked`; the delivery script of `tests/e2e/test_m4_delivery.py`; M4R: `M4RWorld` (`tests/e2e/m4r_harness.py:202`), the reopen guard (`core/runs.py:619-620` → `_refuse_reopen` `:688` → `engine.hook_config_refused` `:1113`), `engine.handle_stall` (`:1792`), the hook-guard scenario's setup in `tests/e2e/test_m4r_hook_guard.py`, the hang scenario's in `test_m4r_hang.py`; `engine._busy_wait` (`:894`), `BUSY_RETRY_SECONDS`.

**Files:**
- Modify (turn the stubs green): `switchboard/tests/e2e/test_m5_restart_points.py`, `switchboard/tests/e2e/test_m5_rulings.py`; create `artifacts/m5_restart_points.e2e.json`, `artifacts/m5_rulings.e2e.json`

**Restart points.** For each point (Task 10's table): `World(tmp_path, monkeypatch, executor="langgraph")`, `m5_harness.arm(world, point)`, drive the delivery as `test_m4_delivery` does until `crashed(world)`; `World.restart()`; drive the rest; then assert with `effects(world)`: one run per step attempt (R1: the plan run was resumed, `FakeRuntime.started` has one plan entry), one accepted output per step, one candidate, exactly one update of `sb/<task>` on the bare remote (R4: the push op `succeeded`, adopted), one PR (R6: adopted), one "PR opened" row and Telegram message (R7; the thread's position is `__end__`, recorded by `recover()`, X3), one build run after the answer (R8), R12: two `hook_runs` for `before_publish` and one push; workflow `delivered`, task `done`, `diverged == 0`, `outbound_connections == []`. The artifact holds one entry per point: `{point, fired_at, runs_per_step, candidates, remote_updates, prs, notices, hook_runs, receipt_adopted, final}`.

**Rulings worlds (`m5_rulings`):**
- **X1a** a LangGraph delivery publishes: `finish_delivered` → `close_task` → `after_close` → `_close_workflow` completes within `asyncio.wait_for(…, 30)`; task `done`.
- **X1b** a step whose run is stopped inside a node (`StepRunEnded` → `fail_step` → `manager.stop` → `run_stopped` → kick): an instrumented counter on `LangGraphExecutor._run` never exceeds one in flight per thread; the second `advance` ran after the first.
- **X1c** M4R's reopen guard: a build run idle with planted agent hook files in its worktree; `ReadOutput`'s follow-up (`manager.send`) meets the guard; the `hook_config` question is raised once, no deadlock, the graph parks at `await_outcome` with the question id.
- **X1d** a build run hangs (M4R `test_m4r_hang` setup); the heartbeat's `handle_stall` runs while the graph invocation is between nodes; one restart step and one restart run, `diverged == 0`.
- **X2a** a start meets `WorkspaceBusy` (the test holds the task's workspace with `core.claim_workspace(task_id, holder="test")`): one node execution, at most two saves, no `GraphRecursionError`; after the holder releases, the busy timer's re-kick resumes once and the step starts.
- **X2b** a patched performer raises `Conflict` on unchanged rows: one failure question (`error_kind: internal`) after the second `Conflict`, none after the first.

- [ ] Steps as in Task 12 (replace the stubs, run red, fix M5, generate twice, commit `test(switchboard): M5 E2E restart points and the lock and progress rulings`).

---

### Task 14: E2E executor pinning, question bridge (X3) and capacity

**Model:** Sonnet (E2E-only; an engine bug goes to an Opus agent through the controller). **Wave:** 5. **Starts when:** T9, T10, T18 merged. **Budget:** ~60 min.

**Brief.** Prove pinning at admission and the repair (spec §7), the question bridge (spec §2.3) including X3 (a `manual` or `cancel` answer ends the thread through Core, with no graph invocation), and that a capacity wait writes no save (E8).

**As-built interfaces:** Task 10's harness; `switchboard.cli.main(["workflow", "executor", wf, "python", "--config", …])` (Task 18) and `engine.rekick_executor_waits()`; `GET /api/tasks/{id}` (`TaskDetailOut.delivery.executor`, Task 9); the orchestrator's `answer_question` (`orchestrator/tools.py:1227`, refuses workflow questions); the cap question (M4's cycle cap, `test_m4_cap.py`); `tests/e2e/test_m4_capacity.py` `_ticks` and `_footprint` (`:71-126`); `transitions.end_graph_thread` (X3), `records.graph_thread`.

**Files:**
- Modify (turn the stubs green): `switchboard/tests/e2e/test_m5_executor_pinning.py`, `test_m5_questions.py`, `test_m5_capacity.py`; create their artifacts

Scenario 2 - **executor pinning** (`m5_executor_pinning`, B7, §7): world 1 starts with `delivery.executor: python`; admits A, drives it to its build; creates draft C; rewrites `switchboard.yaml` with `executor: langgraph` and `World.restart()`; admits B and starts C; restarts again while B's review runs; finishes all three: A's `executor == "python"` with no `graph_threads` row; B and C `langgraph`, `deliver/1`, one thread each; one PR each; `workflow.admitted` events carry the reasons. World 2: B admitted under LangGraph, then the restart happens with `deps.require_langgraph` patched to raise `ImportError`: B's task detail shows `executor.available: false` and the reason, no step failed, no question raised; A (Python) finishes; a new D is admitted with `executor: python` and reason `langgraph unavailable: import: …`; the repair command → after one tick B finishes under Python with one PR and its graph thread kept.

Scenario 3 - **question bridge** (`m5_questions`, B6, §2.3, X3): the plan gate parks the thread at `await_outcome` with the gate's question id; a stale approve (an older plan version after an operator edit) is 409 and the save count and position are unchanged; the orchestrator's `answer_question` on the gate is refused, unchanged; a forged kick (`world.engine._executors["langgraph"].run` called directly) with nothing changed is a no-op; Approve resumes and starts exactly one build run; later, the cap question under LangGraph: world A `one_more_cycle` → correction build; world B `manual` → workflow `manual`, task `draft`, the thread's position `__end__` with one `graph.thread_ended` (`by: core`) and **no new save**; world C `cancel` → the same, task `cancelled`.

Scenario 5 - **capacity** (`m5_capacity`, E8): the review step waits on a cooling Codex account; the clock advances three simulated hours in ten-minute ticks with the queue pump running: the save count does not change and no event is written for the step; the cooldown ends → the review starts on `codex-a`; one review run.

- [ ] Steps as in Task 12 (commit `test(switchboard): M5 E2E executor pinning, question bridge and capacity waits`).

---

### Task 15: E2E graph saves, backup/restore and the stack-review graph (X4)

**Model:** Opus (graph saves and security). **Wave:** 5. **Starts when:** T5, T6, T10, T18 merged. **Budget:** ~60 min.

**Brief.** Prove recovery from a lost, corrupt or tampered saves file, the backup and restore path with its allowlist, the saves-path rule (S1, S5, S6), and the stack-review graph including X4's `close` node.

**As-built interfaces:** Task 4's `SaveStore`, `strict_serde`; Task 5's `acceptance.doctor_checks(config, environ=…, daemon_user=…, uid_of=…)` (call it directly: the full `run_checks` needs sudo and the worker setup); Task 6's `main(["backup", …])`; Task 18's repair command; M4b's `StackWorld` (`tests/e2e/m4b_harness.py:350`), `DEFAULT_STACK`, the gate's agent-config file; `StackKind.finish` (`workflow/stack/kind.py:194`) calls `freshness.check` (`gh pr view`) before its transaction, so a replay makes one more read-only gh call: assert `forbidden_gh_calls == []`, not an exact list; `engine._close_workflow` (`:1697`), `TaskClosed`.

**Files:**
- Modify (turn the stubs green): `switchboard/tests/e2e/test_m5_graph_saves.py`, `test_m5_stack_graph.py`; create their artifacts

Scenario 4 - **graph saves and backup** (`m5_graph_saves`, B8, §9, S1, S5, S6): (a) stop mid-validation, rename the saves file aside (`os.rename`, kept), start: acceptance creates a fresh file, the thread starts from `START`, every node until the open step does nothing, one candidate, one PR; (b) overwrite one thread's newest save blob with junk (raw SQL while stopped): generation 2 (`wf…:g2`), the old rows still in the file, one PR; (b2) set that row's type tag to `json` with an `{"lc": …}` payload: refused, generation 2, no object constructed (S1); (c) replace the whole file with random bytes: acceptance fails (`graph saves`), the LangGraph delivery waits with the move-aside fix, `doctor_checks` prints the FAIL line and creates no `-wal`/`-shm` (S4), the repair → one PR; (d) `main(["backup", …])` while the delivery waits for review; continue to the PR; stop; move the live pair aside; restore the backup pair; start: the delivery re-runs review and publication from Core, the push is adopted (`ls-remote` shows the SHA), the PR is adopted (`gh pr list`), exactly one PR and one remote update in total; the manifest's sha256s match the restored files; planted `gh/` and `linear/` dirs in the state dir are absent from the backup (S6); (e) a config whose `delivery.graph_saves` points outside the state dir fails to load (S5).

Scenario 6 - **stack review under LangGraph** (`m5_stack_graph`, B2, X4): `StackWorld(executor="langgraph")` with the default three-PR stack plus an agent-config file in PR 12: `stack_gate` → allow → `review_pr` ×3 → `review_combined` → finish (`completed`, one "review ready" notice); a restart armed with `CrashingSaver.aput` when `review_pr` 2's output is accepted: one run per PR after the restart; the artifact equals M4b's facts for findings and records `forbidden_gh_calls: []`, `remote_refs_unchanged: true`, `diverged: 0`. Close world: a stack review whose task is closed through the API while a `review_pr` waits, with `after_close` patched to fail once: the next kick routes to `close`, which runs `_close_workflow` once (no deadlock), the workflow `cancelled`, the thread `__end__`; the companion trace contains `close`.

- [ ] Steps as in Task 12 (commit `test(switchboard): M5 E2E graph saves loss and tampering, backup and restore, and the stack-review graph`).

---

### Task 16: Browser flow: the graph on the task page

**Model:** Sonnet. **Wave:** 6. **Starts when:** T10, T11 merged. **Budget:** ~40 min.

**Brief.** A Playwright flow over a real LangGraph delivery: the chip, the panel and the Settings table on desktop and phone.

**As-built interfaces:** `tests/e2e/m4_server.py` (the pattern: a `World` behind the built dashboard, `/_test/agent/*` controls, `/_test/finish` writes the artifact), `web-ui/playwright.m4.config.ts`, `web-ui/package.json:17-21`, M4 Task 24's steps.

**Files:**
- Create: `switchboard/tests/e2e/m5_server.py` (a `World(executor="langgraph")`), `switchboard/web-ui/e2e/m5.spec.ts`, `switchboard/web-ui/playwright.m5.config.ts`
- Modify: `switchboard/web-ui/package.json` (`"e2e:m5": "npm run build && playwright test -c playwright.m5.config.ts"`, fenced by position after `e2e:m4r`)
- Create (generated, committed): `switchboard/tests/e2e/artifacts/m5_browser.e2e.json`; screenshot `m5-graph.png` and the trace in `web-ui/test-results/m5/` (git-ignored), listed in the execution record

Flow: create a delivery from the dashboard chat ("deliver: …"); plan; approve on the phone viewport; build; the task page (desktop) shows the chip "LangGraph · deliver/1"; open the panel: `review` highlighted after the build and validation, `await_outcome` "agent working"; screenshot `m5-graph.png`; Settings shows the acceptance table with every check passed; on the phone viewport the panel does not widen the page (`document.documentElement.scrollWidth <= innerWidth`); finish the review; the chip says "finished" and the PR link is in "Ready to inspect". `POST /_test/finish` writes the artifact.

- [ ] Steps as in M4 Task 24 (spec first, run red, fix, run twice with and without `SWITCHBOARD_UPDATE_ARTIFACTS=1`, then `npm run e2e`, `npm run e2e:m4` and `npm run e2e:m4r` still green; commit `test(switchboard): M5 browser flow: the LangGraph position on the task page`).

---

### Task 17: Docs, config example, roadmap and execution record

**Model:** Sonnet (docs). **Wave:** 6. **Starts when:** T0-T15 and T18 merged (T16's artifact name is added when it lands). **Budget:** ~35 min.

**Brief.** Operator docs for the executor, graph saves, backup and recovery, the five doctor lines and the repair; the roadmap's "as built"; the execution record skeleton (Task 21 fills the reviews and actuals). Use "graph saves" throughout; "checkpoint" only for M4R's restart checkpoint.

**As-built interfaces:** `tests/test_docs_m3c.py:208` `DOCUMENTED_CHECKS` (add `langgraph`, `langgraph tracing`, `graph saves`, `executor`, `graph threads`); the docs tests of M4R and M4S (`tests/test_docs_m4r.py`, `test_docs_m4s.py`) as the shape of `test_docs_m5.py`; `switchboard/deploy/README.md`, `switchboard/README.md`, `switchboard/config.example/switchboard.yaml`; `docs/superpowers/plans/README.md`; `docs/superpowers/specs/2026-10-01-switchboard-roadmap.md`.

**Files:**
- Modify: `switchboard/README.md` (Workflow executor: what LangGraph changes and what it does not, the setting, acceptance only when needed, the repair command, `switchboard backup`), `switchboard/deploy/README.md` (dependencies and their licences; **offline install** with the wheelhouse commands of spec §6.3; **upgrade order**: `sudo -u switchboard switchboard backup` first, then the code and environment, then restart, then `switchboard doctor`; **Backup and recovery**: what `switchboard backup` copies (the allowlist) and excludes, why it runs as the daemon user, the restore steps (stop, move `switchboard.db*` and `graph-saves.sqlite*` aside, copy back, start), "any pair is restorable; graph saves first"; the five doctor lines; "remove `LANGSMITH_*`/`LANGCHAIN_*` from `/etc/switchboard/env`"), `switchboard/config.example/switchboard.yaml` (commented `delivery.executor` and `delivery.graph_saves`), `switchboard/tests/test_docs_m3c.py` (`DOCUMENTED_CHECKS`)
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
    for key in ("executor:", "graph_saves:"):
        assert key in text, key
    assert {"executor", "graph_saves"} <= set(DeliverySettings.model_fields)


def test_deploy_readme_covers_backup_offline_install_and_doctor():
    text = (ROOT / "deploy" / "README.md").read_text()
    for needle in ("switchboard backup", "sudo -u switchboard", "graph-saves.sqlite",
                   "move it aside", "--find-links wheelhouse", "uv export --frozen",
                   "langgraph tracing", "graph saves", "graph threads", "LANGSMITH_API_KEY",
                   "switchboard workflow executor", *deps.PINS.values()):
        assert needle in text, needle


def test_readme_names_the_default_and_the_repair():
    text = (ROOT / "README.md").read_text()
    for needle in ("delivery.executor", "python", "langgraph", "acceptance",
                   "switchboard workflow executor", "graph saves"):
        assert needle in text, needle


def test_m5_docs_never_call_graph_saves_checkpoints():
    for path in (ROOT / "README.md", ROOT / "deploy" / "README.md"):
        text = path.read_text()
        assert "graph-checkpoints" not in text and "graph checkpoints" not in text, path
```

The live checklist (`tests/live/test_m5_live.py`, opt-in; results recorded in the execution record with real output, never invented): (a) on the host after the deploy, `switchboard doctor` shows `langgraph`, `langgraph tracing`, `graph saves`, `executor`, `graph threads`; (b) `sudo -u switchboard switchboard backup --out /var/backups/switchboard` against the real state dir, then `sqlite3 <copy> 'PRAGMA integrity_check'` on both files; (c) with `delivery.executor: langgraph`, one real delivery to a scratch repo, with `systemctl restart switchboard` while the review runs: one PR; (d) `systemctl kill -s KILL switchboard` during publication of a second scratch delivery, then start: one PR (the in-process crash simulation's real counterpart, E19).

Execution record (same shape as M4S/M4R): branch and commits per wave, method (tiers, slim briefs), what was built per task, every adaptation to as-built names, the resolved `langgraph-checkpoint-sqlite` and `langchain-core` pins and the transitive licence list, Task 1's recorded facts (failure modes 13-14), the parity pass result, the review findings and the fix round (Task 21), the live checklist results ("pending the operator" until run), open items (the default executor, pruning graph saves), and the post-implementation cleanup proposal (propose what to delete; delete only after approval).

- [ ] **Step 1: Write the failing docs guards**; `uv run pytest tests/test_docs_m5.py tests/test_docs_m3c.py -q` → FAIL.
- [ ] **Step 2: Write the docs** (command-first, short).
- [ ] **Step 3: Run** `uv run pytest tests/test_docs*.py -q` → PASS.
- [ ] **Step 4: Commit**

```bash
git add switchboard/README.md switchboard/deploy/README.md switchboard/config.example switchboard/tests/test_docs_m5.py switchboard/tests/test_docs_m3c.py switchboard/tests/live/test_m5_live.py docs/superpowers/specs/2026-10-01-switchboard-roadmap.md docs/superpowers/plans/README.md docs/superpowers/plans/2026-10-04-switchboard-m5-langgraph-execution.md
git commit -m "docs(switchboard): M5 executor docs, backup and recovery, roadmap and execution record

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 19: Final security review

**Model:** Opus. **Wave:** 6. **Starts when:** waves 0-5 merged (parallel with T16, T17, T20). **Budget:** ~60 min. Read-only on code; writes findings only.

**Brief.** Review the merged M5 diff (`git diff dbcbc62...HEAD -- switchboard/src`) for security and correctness against S1-S8 and the lock rulings. Report each finding with severity (Critical / Important / Minor), file:line, a failing-test idea and a fix; end with READY or NOT READY. Every final security review so far found at least one Critical or several Important items (ledger "Rates"): look for them.

**Checklist (each item a yes/no with evidence):**
1. **S1**: every save load goes through `strict_serde`'s tag allowlist, including the saver's metadata path; a `json` or `pickle` tag never constructs an object; graph state is never read to choose an action (grep `state[` and `state.get(` in `workflow/graph/`: only `workflow_id` and `last_node`).
2. **S2/S3**: no `pickle`/`marshal`/`shelve`, no subprocess, no listener, no outbound call; LangSmith keys refused; the new routes are `GET` under `/api` with login and same-origin.
3. **S4**: the doctor never opens SQLite read-write and never calls `store.connect`/`SaveStore.open`; `backup` and `workflow executor` refuse unless the euid owns the state dir; no code path creates the saves file as root.
4. **S5**: the path rule at config load and the file/parent checks before every open, with no window between the parent check and `aiosqlite.connect`.
5. **S6/S8**: the backup allowlist; `--out` refusals; 0700/0600; the manifest holds no content.
6. **S7**: no git call, no orchestrator wake/tool/text, no Telegram message, no question kind, no hook phase added; exfil scans still before `before_publish`, both before any push op.
7. **X1**: no path awaits `advance` for the same workflow while holding its workflow lock; no `ContextVar` lock ownership; the invocation lock is the only lock around `ainvoke`; every acting node holds the workflow lock for its whole read-decide-perform.
8. **X2/X3/X4**: the hold key cannot mask a real Core change; a terminal workflow is never resumed; `close` runs `_close_workflow` once.
9. **Pinning**: no path runs a LangGraph workflow on Python or the reverse, other than the repair.
10. **Dependencies**: pins exact, `langchain-core` ≥ 1.2.5, no forbidden distribution, licences allowed.

Output: a "Final security review" section for the execution record (the controller merges it) and the fix groups for Task 21.

---

### Task 20: Final product review

**Model:** Sonnet. **Wave:** 6. **Starts when:** waves 0-5 merged (parallel with T16, T17, T19). **Budget:** ~45 min. Read-only on code; writes findings only.

**Brief.** Review what the operator sees and does: the five doctor lines and their fix texts (do they name the exact command, with `sudo -u` where needed?), the dashboard chip and panel on desktop and phone (Task 16's screenshot), the Settings acceptance table, the `workflow.admitted` reasons, the CLI messages of `backup` and `workflow executor`, the deploy README's offline install, upgrade order, backup and restore steps (can an operator follow them without reading code?), the README's executor section, and that no Telegram text changed (parity artifacts). Each finding: severity, where, the operator's problem, the fix. End with READY or NOT READY.

---

### Task 21: Fix round, final gate and the record's actuals

**Model:** Opus for engine, executor and security fixes; Sonnet for docs and UX fixes. **Wave:** 7. **Starts when:** T19 and T20 reported; T16 and T17 merged. **Budget:** ~1.75-2h (2-3h if T19 found a Critical; ledger "Rates").

**Brief.** One fresh agent per independent finding group, in parallel, each with its failing test first (AGENTS.md), on its own branch. Merge one group at a time and run that group's tests plus every suite the merge touched (ledger lesson 8). Then the final gate and the record.

- [ ] **Step 1: Fix groups** (from T19 and T20), each committed as `fix(switchboard): M5 final fix <letter> <summary>`.
- [ ] **Step 2: Final verification** (from `switchboard/`): `uv run pytest -q && uv run ruff check . && uv run ruff format --check .`; the parity pass `SWITCHBOARD_E2E_EXECUTOR=langgraph uv run pytest tests/e2e/test_m4*_*.py -q`; `uv run pytest tests/e2e -q` twice (artifacts stable); `cd web-ui && npm test && npm run build && npm run e2e && npm run e2e:m4 && npm run e2e:m4r && npm run e2e:m5`; `cd .. && uv run switchboard openapi --out /tmp/m5-openapi.json && diff /tmp/m5-openapi.json web-ui/openapi.json` (no output).
- [ ] **Step 3: The record and the ledger.** Fill the execution record's review findings, fix round and final gate results; add the M5 actuals to `docs/superpowers/ledger.md` (from git timestamps, never memory: calendar, active by commit gaps, idle and stalls, tokens), the gap and its causes, and any lesson.
- [ ] **Step 4: Commit** (`docs(switchboard): M5 final review, fix round and ledger actuals`).

---

## Spec points found inexact against the code, and how this plan resolves them

1. **(rev. 2026-10-06) The code is all on disk now.** The old points 1 and 2 (the M4 engine not on disk; M4b's kind dispatch inlined in `advance`) are resolved: `_decide` (`engine.py:744`) already is the kind dispatch, and Task 3 aliases it (X5).
2. **`create_workflow_tx` writes no executor** (`transitions.py:76`; the column defaults to `'python'`), and the roadmap wants the executor fixed at admission: Task 2 writes it in `admit_tx`'s compare-and-set, not at creation.
3. **`Workflow.from_row` splats every column** (`records.py:85`): `executor_version` is added as a defaulted last field in the same commit as the migration.
4. **The queue pump retries every 10 s** (`app.py:389` `tick_forever` → `pump_queue` → `start_waiting_step`), and M4's final product already made the capacity check write nothing (`_still_waiting`, `engine.py:1652`): the plan adds only the wait-key no-op (E8, E33).
5. **LangGraph runs sync nodes in a thread pool and async nodes in child tasks** (pinned by Task 1's contract test): every node and the router are `async def` (E23), and acting nodes take the workflow lock themselves (X1).
6. **There is no backup procedure in the deploy README today**: Task 6 adds `switchboard backup` and Task 17 the recovery section, covering Core and the graph saves file together.
7. **The roadmap says "MIT-licensed library only"**, but LangGraph's transitive set includes Apache-2.0 and BSD wheels: the plan reads this as "the LangGraph pieces are MIT and nothing Elastic-licensed or server-side is installed", with a permissive allowlist for transitive wheels (E13), enforced by Task 1's guard.
8. **`langgraph-checkpoint-sqlite`'s exact version** is not in the local uv cache: Task 1 resolves and records it, with the network once.
9. **(rev.) The spec's §4.2 `mark_notified_tx`, §7.2 `admit_delivery`, §3.2/§5.2 "on the loop", §5.3 capacity pre-check** were inexact; the spec's revision (V7, V8, V16, V25) fixes each.

## Decisions made in this plan (not fixed by the spec)

- **E2E stubs land in wave 0** (Task 0), before any M5 code, as `xfail(strict=True)`.
- **The contract test pins library behaviour, not just versions** (Task 1): a failing contract after an upgrade is a design change, not a test to edit.
- **(rev.) Acceptance runs only when needed** (Task 8, E25): with the setting `python` and no pinned workflow, no LangGraph module is imported and no saves file is created.
- **(rev.) `advance` keeps M4's two lines for Python** and does not route Python through `PythonExecutor.run` (Task 3), so no frame is added to the M4 path; `PythonExecutor` serves the protocol, `describe` and `executor_for`.
- **`graph_threads.position` is updated after each invocation, not per node** (Task 8); per-node history comes from the saves on demand (`/graph`, Task 9).
- **The repair command is CLI-only** (Task 18): a host-side recovery for a broken install, not a dashboard action.
- **Under LangGraph the harness never rewrites a Core artifact**, even with the update flag (Task 10's `conftest.py`), so parity cannot be "fixed" by regenerating.
- **Crash hooks are one-shot, raise `m4_harness.Crash`, and survive `restart()` disarmed**; kicks are off between a crash and the restart (Task 10).
- **The browser flow gets its own config and server** (`playwright.m5.config.ts`, `m5_server.py`) (Task 16).
- **SIGKILL crashes are a live-checklist item only** (Task 17 (d)); E2E uses in-process crashes (E19).
- **(rev.) Model tiers and slim briefs** (every task header): Opus for engine, executor, graph saves and security; Sonnet for docs, E2E-only, dashboard and mechanical work.

## Self-review

**Spec coverage.** §1 executor seam → T3 (and T2's `admit_tx`); §2 graph design: nodes, router, `await_outcome`, state, the two specs, divergence, X1-X4 → T7; resumption and the wait/hold keys → T7, T8; §3 graph saves, concurrency, serializer, threads and generations → T1 (contract), T4, T8; §4 idempotency table and R1-R12 → T3/T7 (performers reused), T13 (R1-R9, R12), T15 (R10, R11 through the restore); §5 kicks, `run`, same-wait no-op, capacity, M4R's heartbeat/stalls/caps → T8, T12, T13, T14; §6 pins, licences, footprint, tracing, offline install → T1, T5, T17; §7 setting, admission choice, pinning, repair, acceptance, rollout → T2, T3, T5, T8, T14, T18, T17; §8 migration 10 and configuration → T2; §9 backup, restore, doctor, growth → T4, T5, T6, T15, T17; §10 observability → T9, T11, T16; §11 E2E: parity → T12, scenarios 1-7 → T13, T14, T15 (stubs T0), browser → T16, live → T17; §12 risks → Global Constraints, the contract test, the doctor; S1-S8 → T1, T2, T4, T5, T6, T15, T19; A1-A16 → the as-built lists of T2, T3, T5, T8, T10, T12, T13; E1-E36 → the tasks named in the spec's table.

**Placeholder scan.** No "TBD". Two deliberate holes, each with its resolution rule: the `langgraph-checkpoint-sqlite` and `langchain-core` versions (resolved and recorded in Task 1, Step 1, with the network once) and the saver's metadata serializer attribute (recorded by Task 1 failure mode 14, applied by Task 4). Code is given for every load-bearing part: dependency rules, the contract tests, the migration, the transitions, the executor protocol and `PythonExecutor`, the engine edits, the admission choice, the saves store, the graph specs, the builder (acting nodes, `await_outcome`, router), the LangGraph executor, the API models, the crash arms and saver, and the docs guards. Tasks 5, 6, 9, 11 and 18 give their behaviour as numbered failure modes with exact messages because they follow existing patterns named with their files.

**Type consistency.** `ExecutorChoice(executor, version, reason)` (T3) feeds `admit_tx(executor=, executor_version=, executor_reason=)` (T2); `Acceptance.passed/.reason` (T5) is what `choose_for_admission` and `executor_for` (T3) read through `engine.executor_status`; `SaveStore.saver` (T4) is what `compile_graph(spec, engine, saver, progress_of)` (T7) and `LangGraphExecutor` (T8) use; `LangGraphExecutor.progress` (T8) is T7's `progress_of`; `GraphSpec.name` (`deliver/1`) equals `workflows.executor_version`, `graph_threads.graph` (T2) and `spec.CURRENT[kind]` (via `executors.current_graph`, T3); `state.current_key` (T7) is both the interrupt payload's `key` and what `run` compares (T8); `records.GraphThread` (T2) feeds `ExecutorOut` (T9); `engine._executor_waits` (T3) feeds `rekick_executor_waits` (T18) and `waiting_reason` (T3); `CrashArm`/`crashing_saver_factory` (T10) plug into `build(saver_factory=)` (T8).

**Review Focus coverage.** (1) duplicate effects → T7 (nodes act only on their own action), T8 (replay), T13; (2) the graph acting on its own state → T4 (tag allowlist), T7 (Core-read routing, ids-only state, X2 in memory), T8 (resume on a changed key), T14 (stale, refused, forged), T15 (tampered and newer saves); (3) pinning → T2, T3, T8, T14, T18; (4) concurrency and locks → T1 (contract 6, 8, 9, 11), T4 (two files), T7 (async only, X1, X2), T8 (invocation lock), T13 (X1, X2 worlds), T14 (capacity); (5) dependencies and data at rest → T1, T2, T4, T5, T6, T15, T19; (6) regressions → T3 (M4's path untouched, artifacts unchanged), T12 (parity over every `m4*` scenario).

**Known risks, stated rather than hidden.**
- **X1 is the most consequential ruling.** Node-scoped locking keeps M4's in-action semantics exactly, but releases the lock between nodes; M4R's handlers can run there. T13's X1d world and the parity pass over `test_m4r_*` are the proof; the wave review after wave 3 looks at it first.
- **Library semantics may differ from the contract.** Task 1 records the actual behaviour (child tasks, resume matching, `json` revival, the metadata serializer) and Tasks 4, 7 and 8 follow it.
- **The parity pass now covers ~60 E2E files** and may expose timing differences (which kick arrives first, a lock released between nodes); fixes go into M5's executor, never into `m4*` artifacts.
- **The network is needed once** for Task 1; without it the build cannot start.
- **Thin graph, heavy dependency**: accepted and stated in the spec (§12); Python stays the default and the fallback.
