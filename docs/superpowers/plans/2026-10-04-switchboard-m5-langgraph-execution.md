# Switchboard M5: execution record

Companion to the [M5 LangGraph design](../specs/2026-10-04-switchboard-m5-langgraph-design.md),
the [M5 plan](2026-10-04-switchboard-m5-langgraph.md), the
[roadmap](../specs/2026-10-01-switchboard-roadmap.md) ("As built (M5)") and the
[M4R execution record](2026-10-05-switchboard-m4r-stall-recovery-execution.md). The plan
says what was intended; this record says what was built, where it deviates and why, what
was found, and what is still open. Where the plan and the code differ, the code is what is
described here. Keep it up to date when M5 code changes.

> **Partly filled in.** Task 17 wrote this record on `m5-t17` off `952718a`, the merge of
> Task 12 (every build task and the engine wave-review fix are in). "Engine wave review"
> is filled in. "Final review" (security, product, fix round, final counts) was filled in
> by the controller in Task 21; the actuals are in the ledger. The live
> checklist (L1-L5) is **pending the operator**: nothing in it has run on a host, and no
> result below is invented. At the M5 product review's request the docs also carry the
> upgrade order (install, `switchboard backup`, restart, doctor), the on/off recipe, the
> restore procedure with its mixed-restore warning, and the quiet-fallback known gap (open
> item 9); the review's own findings are Task 21's to record.

## Method

- **Branches.** The spec and plan were written on `switchboard-m5-plan` and
  `switchboard-m5-plan-2` and merged to `main` as PR #22 (`4b524d5`), the same minute as
  M4R's PR #21 (`8a4bb03`). The build branch `switchboard-m5` starts at `3a5e7fb` (the
  controller's pins commit) on `ceca4e6`, the plan's last commit, which already has M4R
  merged in; the code it was written against is `dbcbc62`. Every task ran in its own git
  worktree and branch (`m5-t<N>`) and was merged by the controller with `--no-ff`
  (wave 1 through a temporary `m5-w1`, `b6608eb`). Main was merged in twice (`f8b2b5d`,
  `c712eca`). This record and the docs were written on `m5-t17` off `952718a`.
- **Process rules** (AGENTS.md and the standing rules): failure modes written down before
  code, tests before code, E2E as the primary mechanism with a deterministic `*.e2e.json`
  artifact per scenario (the eight scenario files were committed first as strict `xfail`
  stubs, Task 0); fenced `# M5 Task <n>` blocks in shared files so merges stay mechanical;
  never delete anything (unused code is marked UNUSED); never weaken an assertion (each
  deliberate change is listed under "Tests changed on purpose"); `/usr/bin/git`;
  credential contents never read or printed; Core the only writer of `switchboard.db`.
- **Parallel rule** (AGENTS.md, "Parallel execution"): every task whose own dependencies
  had merged ran at once, each in its own worktree. Per-agent checks were the agent's own
  tests, the suites it touched, E2E and ruff; the controller ran the full suite once per
  wave (the gates below).
- **Tiers and slim briefs.** Each agent got the shared-context block, its own task
  section and nothing else. By the plan's tier column: Opus for Tasks 1, 3-8, 12, 13, 15,
  19 and 21 (the deserialiser and licences, the seam, the graphs, the executor, the
  parity pass, the restart worlds, the two reviews' fix round); Sonnet for Tasks 0, 2,
  9-11, 14, 16-18 and 20 (this task was Sonnet).
- **Waves**, as merged (EDT, from `git log --reverse --format='%ci %h %s' 0e8d1db~3..952718a
  | grep -E 'Merge|M5 Task 1 step'`). A task started once its own dependencies had merged,
  so the plan's wave numbers overlap:

  | wave (plan) | tasks | merged |
  | --- | --- | --- |
  | 0 | controller: pins (`3a5e7fb`, the one online `uv lock`); T0, T2, T1 | pins 2026-10-06 12:54:53; T0 `492d88d` 12:57:32; T2 `afd932e` 13:00:57; T1 `0e8d1db` 13:04:21 |
  | gate | full suite at `0e8d1db` | 6329 passed, 25 skipped, 33 xfailed, 0 failed, no artifact drift (22m46s) |
  | 1 | T3, T4 | T3 `9dd95eb` and T4 `b6608eb`, both 13:19:38 (on `m5-w1`; `switchboard-m5` fast-forwarded to it with T18) |
  | 2 | T18 (built early), T6, T7, T5 | T18 `eaea43e` 13:22:16; T6 `ab885cb` 13:29:30; T7 `9048c6e` 13:32:22; T5 `69a1f44` 13:37:39 |
  | main in | M4R (#21) and the M5 plan (#22) | `f8b2b5d` 13:46:52 |
  | 3 | T8 | `a7052bc` 13:59:25 |
  | 4 | T9, T10 | T9 `da9f2fb` 14:11:14; T10 `ccfe974` 14:32:39 |
  | fixes off `main` | the doctor read-only open (#23) and the heartbeat guard (#24) | into M5 `762c301`, `1936f45` 14:18:04; main merged back `c712eca` 14:20:42 |
  | 5 | T11, T14, T15, T13, T12 | T11 `5f17160` 14:19:00 (early: it needed only T9); T14 `ab336ed` 15:16:46; T15 `ae4b870` 15:20:27; T13 `9801e49` 15:37:39; T12 `952718a` 16:04:20 |
  | engine wave review | fix for Tasks 3, 7, 8 | `424a92f`, merged `1b9779b` 14:36:47 (before the E2E tasks of wave 5 landed) |
  | 6 | T16 (merged early, on T10's harness), T17, T19, T20 | T16 `00fc0d5` 14:49:11; T17 this branch; **T19 and T20 (the two final reviews): findings are Task 21's to record** |
  | 7 | T21, the fix round and the final gate | **pending** |

  Wall clock from the first M5 commit (`3a5e7fb`, 12:54:53 on 10-06) to the last build
  merge (`952718a`, 16:04:20) is 3h09m. The estimate (8-10h active including the reviews
  and a fix round) is in the plan; the actuals are the controller's, in the project ledger
  (`docs/superpowers/ledger.md`), see "Ledger actuals".
- **Interruptions:** none recorded in the controller's notes for the build.
- **Reviews.** The engine wave review ran after wave 3 (see "Engine wave review"). The two
  final reviews are Tasks 19 and 20; this record does not hold their findings (see "Final
  review"). The product review's documentation requests reached Task 17 while it ran and
  are in the docs (see the banner above).
- **Network.** Once: the controller's `uv lock` and `uv sync` for Task 1's pins
  (`langgraph-checkpoint-sqlite` was not in the local uv cache). Every task and every test
  after that ran offline, and the M5 harness fails a test on any non-loopback socket.
- **Live tests: none run.** No real host, accounts, Telegram or GitHub; see "Live
  checklist".

## What shipped

Commits (`git log --no-merges 4b524d5..952718a`). "Merged" is the merge commit on
`switchboard-m5`. Counts are test functions collected at `952718a` (E2E: pytest functions;
parametrized cases count once per case).

| task | commit (merged) | scope | tests |
| --- | --- | --- | --- |
| 0 | `29e58e4` (`492d88d`) | eight `tests/e2e/test_m5_*.py` files as 33 strict-`xfail` stubs; their `ARTIFACT_KEYS` invented where the plan named none | replaced by Tasks 10, 13-15 |
| 1 | `cce2fa8` (`0e8d1db`), pins `3a5e7fb` | `pyproject.toml`/`uv.lock`; `workflow/graph/deps.py` (`PINS`, `DIRECT`, `FLOORS`, `FORBIDDEN_*`, `LICENCE_ALLOW`, tracing guard, `installed_problems`, `licence_of`, `require_langgraph`); the library contract | `test_dependency_licences.py` 17, `test_langgraph_contract.py` 14 |
| 2 | `9f7bf87` (`afd932e`) | **migration 10**; `DeliverySettings.executor` and `.graph_saves`; `Workflow.executor_version`, `GraphThread` and readers; `admit_tx` keywords, `set_executor_tx`, the graph thread writers | `test_migration_10.py` 13 |
| 3 | `3e821f6` (`9dd95eb`) | `workflow/executors.py` (the seam, `PythonExecutor`, `choose_for_admission`); `engine.advance` dispatch, public aliases, executor waits; the executor choice at admission (`intake.start_delivery`, `stack/intake`) | `test_executors.py` 26 |
| 4 | `1938a9f` (`b6608eb`) | `workflow/graph/saves.py`: the graph saves store, strict serializer, S4/S5 checks, quick check, online backup | `test_graph_saves.py` 28 |
| 18 | `06f6a6f` (`eaea43e`) | `workflow_cli.py` (`switchboard workflow executor <wf_id> python`); `engine.rekick_executor_waits`, called by the tick | `test_workflow_cli.py` 13 |
| 6 | `4331e60` (`ab885cb`) | `backup_cli.py`: `switchboard backup`, the allowlist, the manifest | `test_backup_cli.py` 18 |
| 7 | `15dc8b5` (`9048c6e`) | `workflow/graph/spec.py`, `state.py`, `build.py`: `deliver/1` and `review_stack/1`, the nodes, the router, rulings X1-X4 | `test_graph_spec.py` 23, `test_graph_build.py` 17 |
| 5 | `d5219fc` (`69a1f44`) | `workflow/graph/acceptance.py`; the five doctor lines (`doctor.py`, a block at the end); `DOCS_PENDING_M5_T17` and its strict xfail | `test_graph_acceptance.py` 16, `test_doctor.py` additions |
| 8 | `ec74efc` (`a7052bc`) | `workflow/graph/executor.py` (`LangGraphExecutor`); `engine.saver_factory`, `start_executors`; `app.build(saver_factory=None)`, the lifespan | `test_graph_executor.py` 20 |
| 9 | `6d8dc8b` (`da9f2fb`) | `graph/observe.py`, `web/executor_api.py`: `GET /api/executor`, `GET /api/workflows/{id}/graph`; `executor` on `DeliveryOut` and `StackSnapshotOut`; OpenAPI regenerated | `test_api_executor.py` 22 |
| 11 | `99d4360` (`5f17160`) | web-ui: `ExecutorChip`, `GraphPanel`, `ExecutorSettings`; chip in `WorkflowTimeline` and `StackReviewPage`, a Settings section | vitest 354 (+46) |
| 10 | `0eda558` (`ccfe974`) | `tests/e2e/m5_harness.py` (crash arms R1-R9 and R12, the crashing saver, the socket guard, effects, graph traces, companions), `tests/e2e/conftest.py`, `World(executor=, crash=)` in `m4_harness.py` | `test_m5_harness_smoke.py` 16 |
| wave fix | `424a92f` (`1b9779b`) | the engine wave review's five findings (see "Engine wave review") | `test_graph_review_fixes.py` 11 |
| 16 | `5335047` (`00fc0d5`) | `tests/e2e/m5_server.py`, `web-ui/e2e/m5.spec.ts`, `playwright.m5.config.ts`, `npm run e2e:m5` | Playwright flow, artifact `m5_browser` |
| 14 | `aa1fd76` (`ab336ed`) | E2E: executor pinning, the question bridge, capacity waits | `test_m5_executor_pinning.py` 2, `test_m5_questions.py` 4, `test_m5_capacity.py` 1 |
| 15 | `e5c9791` (`ae4b870`) | E2E: graph saves lost, tampered, restored; the stack-review graph | `test_m5_graph_saves.py` 6, `test_m5_stack_graph.py` 2 |
| 13 | `f70bdc0` (`9801e49`) | E2E: restart points R1-R9 and R12; rulings X1 and X2 | `test_m5_restart_points.py` 10, `test_m5_rulings.py` 6 |
| 12 | `af4d935` (`952718a`) | the parity pass: every M4, M4L, M4b, M4S and M4R scenario under LangGraph, plus 114 companions | `test_m5_parity_smoke.py` 2 |
| 17 | this branch (`m5-t17`) | docs: step 6e, "Upgrading to M5", item 21 and the M5 live checklist in `deploy/README.md`; the "Workflow executor (M5)" section, the commands and the tests paragraph in `README.md`; the config example; the roadmap's "As built (M5)"; the plans index; this record; `tests/test_docs_m5.py`, `tests/live/test_m5_live.py`; `test_docs_m3c.py`'s pending set and strict xfail removed | `test_docs_m5.py` 7; `tests/live/test_m5_live.py` (5 skipped by default) |

Fix branches off `main` (not tasks): PR #23 (`3f4721d`, `f9b126b`, `da5c9d5`; main `62049b4`)
and PR #24 (`67c2747`; main `e5741ce`). See "Related fixes found during M5".

**Final counts:** see "Final counts" under "Final review".

## The migration number

**Migration 10**, as planned. M4b's final fix C1 took 7, M4S took 8 and M4R 9, so M5 is the
next free number. `core/migrations.py` has one fenced block, `# M5 Task 2`. Additive only:
the column `workflows.executor_version`, the table `graph_threads` (`workflow_id`,
`thread_id`, `graph`, `generation`, `position_json`, `invocations`, `diverged`, the two
timestamps) and the index `workflows_executor`. `workflows.executor` already existed
(migration 4, default `'python'`), so every pre-M5 row reads `executor = 'python'` and
`executor_version = NULL`. `store.SCHEMA` is untouched. Rollback: an older build refuses a
schema-10 database (`SchemaTooNew`), so a rollback needs the backup taken after installing
and before the restart (deploy/README.md, "Upgrading to M5", step 3).

## "Code wins": names the plan used

| plan | as built |
| --- | --- |
| `DOCUMENTED_CHECKS` gains the five lines in Task 17 | Task 5 added them with `DOCS_PENDING_M5_T17` and a strict xfail so the doctor tests could pass first; Task 17 emptied the set and removed the marker |
| the plan named no keys for the scenario artifacts | Task 0 invented `ARTIFACT_KEYS` per stub file; Tasks 12-15 own them now |
| spec §9.3: `graph saves` WARNs above 1 GB | not built: the line shows the size and the thread count, with no size threshold; pruning is an open item |
| spec §5.2: a parked wait resumes only on a changed wait key | a parked **busy** wait is retried on every kick (Task 8's deviation), and since the wave fix it resumes once the task's reservation is free; a parked **Wait** still resumes only on a changed key |
| spec §7.5: the doctor runs the acceptance checks | the doctor never runs a graph (it runs as root): it shows the daemon's last `executor.acceptance` event and checks the rest read-only |
| an `executor` line "PASS" with the setting | as specified; with the setting on `python` and nothing pinned the line reads "python: new deliveries use the Python executor" |

## Decisions as built and deviations

Each is a place where the code differs from the spec or the plan, or fills a gap.

1. **Executor seam (Task 3).** `engine.advance` runs a Python workflow as M4's `_advance`
   under `_wf_lock`; a LangGraph workflow goes to `LangGraphExecutor`. Public aliases
   `decide_for`, `perform`, `fail_unexpected`, `fingerprint` and `workflow_lock` are the
   executor's only way in. `_executor_waits` holds workflows parked on an executor problem;
   `waiting_reason` reads it first; `_run_executor` drops a terminal workflow from it.
   `recover()` ends terminal LangGraph threads, each wrapped in try/except and logged.
   `_admit_snapshot_tx(choice=None)` means Python with the reason `default`.
2. **Strict serializer (Task 4).** Only the `null`, `bytes`, `bytearray` and `msgpack` tags
   load; every `json` row is refused (the library's `lc:1` and `lc:2`) and langchain's
   reviver is never called. `open()` replaces **both** serializer attributes the saver holds
   (`serde` and `jsonplus_serde`) and refuses the open if any attribute holds another
   serializer. `compile()` copies the saver; the copy keeps two strict serializers and shares
   the original's lock (tested). `backup_to` takes the saver's lock, because without it an
   online backup during a save's open write transaction deadlocks. It refuses to overwrite
   or follow a symlink and writes 0600. `-wal`, `-shm` and `-journal` files must be regular
   files owned by the daemon user (S4); a missing parent directory is a clear error.
   `test_langgraph_contract`'s fallback was renamed `_fallback_strict_serde` and marked
   UNUSED.
3. **`backup` (Task 6).** Files are copied with `O_NOFOLLOW` into new 0600 files; a symlink
   is skipped and listed in the manifest's `skipped`. The schema version is read from the live
   database. Each manifest entry is `copied` or `absent`. Refusals exit 2 (a group- or
   world-writable `--out`, a missing database or state dir, a non-regular database); a copy
   that fails half-way exits 1 and leaves no `manifest.json`. A read-only open of a WAL
   database leaves `-wal` and `-shm` in the state dir, owner-checked (S4), which is why only
   the state dir's owner may run it.
4. **Graphs (Task 7).** X1: each acting node takes `engine.workflow_lock(wf_id)` around
   view, decide and perform (the lock is owned by the node's task, so a re-entrant perform
   such as `_close_workflow` finishes and tasks created in a node wait). X2: the no-progress
   hold and the double-Conflict mark live in a per-invocation `Progress` reached through
   `progress_of(wf)`; the router sends a hold to `await_outcome`, which pauses with the key
   `["hold", mark_hash]`; none of it is in saved state. X3: `node_for` sends a terminal
   workflow's Wait to END, `await_outcome` never pauses for a terminal workflow, and END is
   never a divergence. X4: `TaskClosed` runs once in the `close` node, under the lock, and
   the thread ends. **Deviation:** after `fail_unexpected` on a second Conflict the node runs
   the normal "did anything change" check, so an unchanged view parks on a hold (the brief's
   version looped to the recursion limit). `await_outcome` has no side effects, so the
   executor sets `engine._waiting[wf]` from the pause's reason (as M4's `_advance` does), and
   `waiting_reason` and the artifacts match the Python path. `NotFound` in `await_outcome`
   or the router propagates to the executor; only acting nodes park it as not-decidable.
   `state.STEP_ACTIONS` is an extra; `last_action` is `<Action>:<step_id|status|reason>`.
5. **Acceptance and doctor (Task 5).** Doctor reads `switchboard.db` and the saves file with
   `immutable=1` (S4), so it never creates a side file and does not see the WAL; its lines
   say "the newest writes are not shown" when a `-wal` is not empty. It reads `spec.GRAPHS`
   lazily. The lines appear in both modes from a block at the end of `doctor.py` that rebinds
   `run_checks`.
6. **Executor (Task 8).** FM3b (below): the executor resumes only when the thread has a
   pending interrupt; otherwise it replays the pending node with `None` or starts from the
   initial state. A per-workflow invocation lock, never the workflow lock; its entries are
   dropped when unused. A terminal workflow waiting for the lock is recorded ended (X3) and
   not invoked. A closed or failing store gets a `SELECT 1` probe and then a wait with
   `ExecutorUnavailable`, with no new thread generation per kick. `NotFound` is caught in
   `_run`, logged, and never raised as a failure question. After recording
   `executor.acceptance` (subject `("daemon", "langgraph")`) it runs
   `PRAGMA wal_checkpoint(PASSIVE)`, so the doctor shows this start's result and not the
   previous one. The store is opened through `partial(SaveStore.open,
   saver_factory=engine.saver_factory)`; `history()` goes through the saves API. The
   lifespan calls `start_executors(env=env)` after `resume_from_snapshots` and before
   `recover()`. `RECURSION_LIMIT` is 50.
7. **Read models (Task 9).** `ExecutorOut.reason` is the admission reason; unavailability is
   `waiting_on.reason`, for non-terminal workflows only. A graph node's `edges` are its
   recipe edges; `await_outcome` points to every other node; `failure`, `finish` and `close`
   have none. "Not started" is acceptance `[]` with the reason "langgraph unavailable: not
   started". `saves_bytes` is the store's size or `None`. History is the newest 50 points
   (node, step id, save id and next only). Importing the API never imports LangGraph
   (subprocess test).
8. **Harness (Task 10).** The executor is chosen by the keyword, then `delivery.executor`,
   then `SWITCHBOARD_E2E_EXECUTOR`, then Python. Under LangGraph, `World.start` always passes
   the crashing saver factory (only `wf_` threads). R12's hook is
   `[sys.executable, "-c", "pass"]`. `conftest.py` enforces the artifact rule, the socket
   guard and the automatic companions for `test_m5_*` and any LangGraph test; it skips the
   companion check on a failed test.
9. **Parity (Task 12).** `parity_env(monkeypatch)` before an M4 scenario is called from an
   M5 test. A Task 12 block at the **end** of `m5_harness.py` redefines `companion` and
   `write_companion` (M4 companions drop the "agent working" pauses; `m5_*` keep all of
   them): it must stay last. `test_m4_routine` and `test_m4s_agent_context` were adapted
   (fenced timing; see "Tests changed on purpose").
10. **Restart worlds (Task 13).** R2 and R3 crash in `aput`, after LangGraph applied the
    node's writes, so after the restart `aget_state` shows `next=()` and the executor starts
    the thread again from Core's initial state (the companion shows a second `__start__`
    save and no row for the lost node): Core decides, so nothing is done twice. R9 crashes in
    `aput_writes`, loses the node's writes, and is **replayed**. R7's workflow is already
    `delivered`, so no invocation runs and `recover()` records the thread at `__end__` (X3,
    `ended_by: core`). X2a: two node executions and three saves (the first start creates the
    worktree, which is progress), then the workflow parks with no node and no save per kick.
    X1b, X1c and X1d's triggers were adapted to what the engine exposes.
11. **Pinning, questions, capacity (Task 14).** A capacity pause has the reason `capacity`
    (M4's text is composed on read). `graph.thread_ended` (by `core`) is written only when
    Core ends a thread (X3); a normal delivery runs to `__end__` with no event. No engine bug.
12. **Graph saves worlds (Task 15).** The harness got `wait_parked` (agents act only after
    the graph has paused), which fixed a race in a companion. No engine bug. World d (a
    backup restored mid-delivery): publication pushes the same SHA again (a no-op; the
    receipt is not adopted) and Telegram sends a second "PR opened" notice, because the
    restored database lost the first (see "For the final review").
13. **Repair (Task 18).** `workflow_cli.py` refuses a missing state dir or database with one
    line, exit 2, and creates nothing; `cli.py` has two fences (the parser and the dispatch in
    `main()`, between github and linear); `engine.rekick_executor_waits` is called by
    `tick_forever`.
14. **Dashboard (Task 11).** The chip sits in the `WorkflowTimeline` header; the graph panel
    is collapsed by default, LangGraph workflows only, one request per opening; an older
    server (no `executor`) shows nothing; every component is read-only.

## Tests changed on purpose

| test | change | why |
| --- | --- | --- |
| `test_migration_5`, `test_migration_8`, `test_migration_9`, `test_migration_m4b` | pinned to drop `executor_version`; migration 9's tests build version 9 on a raw connection | migration 10 adds the column, so an old schema is built explicitly (Task 2) |
| `test_executors.py` | stubs `current_graph` to `<kind>/1` and points `EXECUTORS["langgraph"]` at a missing module or `FakeExecutor` | `workflow/graph/` did not exist when Task 3 merged; the stubs are bounded and the LangGraph-never-loads tests stay |
| `test_langgraph_contract.py` | its fallback renamed `_fallback_strict_serde`, UNUSED; it imports `strict_serde` | Task 4 provided the real one |
| `test_doctor.py` | tests that keep the daemon's connection open now merge the WAL (a checkpoint) before doctor runs | PR #23: doctor's immutable open does not read the WAL |
| `test_m4s_git_config_guard.py` | the plant now comes after the build run's one due probe has returned; a new world `heartbeat_probe` | PR #24: the old plant raced the heartbeat's git probe; no assertion changed |
| `test_m4_routine`, `test_m4s_agent_context` | fenced timing adaptations | Task 12: they depended on timing the graph's extra saves change; their Core artifacts are unchanged |
| `test_graph_build.py` | its direct node and router calls pass the config | wave fix: nodes read the workflow id from `config["configurable"]` |
| `test_graph_executor.py` (the busy test) | now pins no node and no save per busy kick on LangGraph | wave fix: a held busy workspace resumes once the reservation is free |
| `test_docs_m3c.py` | `DOCS_PENDING_M5_T17` emptied, the strict xfail and its `import pytest` removed (Task 17) | the five lines are documented, so the test is a plain guard |
| `tests/test_heartbeat.py` | import order (ruff I001) | pre-existing on `main`, fixed in PR #24 |

## E2E artifacts

`tests/e2e/artifacts/m5_*.e2e.json`, sha1 prefixes at `952718a` (they do not change in Task
17), and `tests/e2e/artifacts/m5_graph/<name>.graph.e2e.json`, the graph companions: 30
from the M5 scenarios and 114 from the parity pass, 144 in all (Task 12's notes counted
113 parity companions; the directory holds 114, one more than the notes, not traced).

| scenario | test | artifact | sha1 |
| --- | --- | --- | --- |
| restart points R1-R9, R12 | `test_m5_restart_points.py` (10) | `m5_restart_points` | `b3b975de790e` |
| rulings X1a-d and X2a-b | `test_m5_rulings.py` (6) | `m5_rulings` | `325a5c240402` |
| executor pinning (Python then LangGraph; LangGraph unavailable and the repair) | `test_m5_executor_pinning.py` (2) | `m5_executor_pinning` | `61b4a72ba3ef` |
| the question bridge (plan gate; cap: one more cycle, manual, cancel) | `test_m5_questions.py` (4) | `m5_questions` | `66f99c31ffee` |
| capacity wait writes no save | `test_m5_capacity.py` (1) | `m5_capacity` | `ac803456baef` |
| graph saves (a moved aside, b corrupt save, b2 `json` tag, c corrupt file and repair, d backup and restore, e path outside the state dir) | `test_m5_graph_saves.py` (6) | `m5_graph_saves` | `146f10076880` |
| the stack-review graph (a review with a restart; a close) | `test_m5_stack_graph.py` (2) | `m5_stack_graph` | `b832e1750540` |
| phone (Playwright) | `web-ui/e2e/m5.spec.ts`, `tests/e2e/m5_server.py` | `m5_browser` | `c13508009ad6` |
| harness smoke | `test_m5_harness_smoke.py` (16) | `m5_harness_smoke` | `7f56a460e547` |
| parity smoke | `test_m5_parity_smoke.py` (2) | none (companions only) | none |

**The parity pass (Task 12).** 117 of 117 M4, M4L, M4b, M4S and M4R scenarios run under
`SWITCHBOARD_E2E_EXECUTOR=langgraph` and reproduce their committed Core artifact byte for
byte; each one that ran a graph writes a companion. Every M5 scenario ran with the socket
guard, so no test made a non-loopback connection. The browser flow was stable over repeated
runs (3/3, then 10/10).

## Task 1's recorded facts

The library contract tests (`test_langgraph_contract.py`) pin what LangGraph does today, so
the design's assumptions are facts.

| failure mode | fact | consequence |
| --- | --- | --- |
| FM3 | resuming a finished thread is a no-op | the executor never resumes a finished thread |
| FM3b | `Command(resume=...)` on a thread with **no** save runs the graph from the start, to the first interrupt | the executor checks for a pending interrupt before resuming (Task 8) |
| FM11 | nodes and routers run in child tasks that inherit contextvars | justifies ruling X1 (the node takes the lock itself; no `ContextVar` lock ownership) |
| FM13 | `langchain-core` 1.6.7: a `json`-tagged `lc:1` row revives real objects (a `HumanMessage`), a secret row becomes `None`, a not-implemented row raises; `lc:2` stays a dict | the strict serializer refuses every `json` row (Task 4) |
| FM14 | `AsyncSqliteSaver` 3.0.3 holds `serde` (ours) and `jsonplus_serde` (its own default, never called); metadata is read with plain `json.loads` | Task 4 replaces both attributes |
| copy | `compile()` may copy the saver and its serializer to widen the allowed types; a subclass survives the copy | the strict serializer stays a subclass; tested after `compile()` |

**Resolved pins.** `langgraph` 1.0.10, `langgraph-checkpoint` 4.0.1,
`langgraph-checkpoint-sqlite` 3.0.3 (the newest 3.x that accepts checkpoint 4.0.1; not in
the local uv cache, hence the one online `uv lock`) and `langchain-core` **1.6.7** (the
plan expected only the 1.2.5 floor, CVE-2025-68664; the cache had 1.2.17). `FLOORS` keeps
the floor in the guard for any re-lock.

**Transitive licences.** The lock gained 24 distributions, all inside the guard's
allowlist; versions and licences from the installed metadata at `952718a`:

| distribution | version | licence |
| --- | --- | --- |
| `aiosqlite` | 0.22.1 | MIT |
| `charset-normalizer` | 3.5.2 | MIT |
| `distro` | 1.9.0 | Apache Software License |
| `jsonpatch` | 1.33 | BSD License |
| `jsonpointer` | 3.1.1 | BSD License |
| `langchain-core` | 1.6.7 | MIT |
| `langchain-protocol` | 0.0.19 | MIT |
| `langgraph` | 1.0.10 | MIT |
| `langgraph-checkpoint` | 4.0.1 | MIT |
| `langgraph-checkpoint-sqlite` | 3.0.3 | MIT |
| `langgraph-prebuilt` | 1.0.13 | MIT |
| `langgraph-sdk` | 0.3.15 | MIT |
| `langsmith` | 0.14.4 | MIT |
| `orjson` | 3.12.0 | MPL-2.0 AND (Apache-2.0 OR MIT) |
| `ormsgpack` | 1.12.2 | Apache-2.0 OR MIT |
| `requests` | 2.34.2 | Apache Software License |
| `requests-toolbelt` | 1.0.0 | Apache Software License |
| `sqlite-vec` | 0.1.9 | MIT License, Apache License, Version 2.0 |
| `tenacity` | 9.1.4 | Apache Software License |
| `urllib3` | 2.8.0 | MIT |
| `uuid-utils` | 0.17.1 | BSD-3-Clause |
| `websockets` | 17.2 | BSD-3-Clause |
| `xxhash` | 4.0.1 | BSD-2-Clause |
| `zstandard` | 0.25.0 | BSD-3-Clause |

The guard's allowlist gained three entries, each with the package it is for: `MIT-0`
(cffi 2.1.1, an existing package), orjson's compound expression and sqlite-vec's free-text
licence. The tracing variables it checks include `LANGSMITH_TRACING_V2` and
`LANGCHAIN_HANDLER` (langsmith reads `<NS>_TRACING_V2` before `<NS>_TRACING`, and
langchain-core refuses a traced call when `LANGCHAIN_TRACING` or `LANGCHAIN_HANDLER` is on
without V2). `uv export --frozen --no-dev --no-emit-project` was run offline in Task 17: 67
pinned requirement lines, with the four pins above.

## Related fixes found during M5

Two bugs outside M5's own code were found while building it. Each went to `main` as its own
PR, off `main`, and was merged into M5 (the operator merges PRs immediately).

1. **Doctor's read-only open created root-owned SQLite side files (PR #23).** Found by
   Task 5, in shipped M4S: `doctor._read_only_db` (the `mcp pins` line on a server with
   `allow_mcp`, and the laptop `git config guard` line) opened the database with plain
   `mode=ro`. On a stopped WAL database that makes SQLite create `-wal` and `-shm`,
   root-owned when doctor runs as root, and the daemon then cannot open its own database.
   `3f4721d` opens `mode=ro&immutable=1`; the trade-off is that writes still in a live
   `-wal` are not seen, so the two lines end with "the newest writes are not shown" when a
   `-wal` is not empty. `f9b126b` makes Core run `PRAGMA wal_checkpoint(PASSIVE)` after a pin,
   an unpin or a recorded `.git/config` hash, so a change the operator just made does not
   show as a false FAIL. Merged to `main` as `62049b4`.
2. **M4R's heartbeat git probe bypassed the laptop `.git/config` guard (PR #24, security).**
   Found by the wave-1 gate as an intermittent failure of `test_m4s_git_config_guard` (the
   planted filter ran: `PWNED`). The probe (`HeartbeatMonitor._start_probes` to
   `git_fingerprint` to `gitops._git_raw`, in an `asyncio.to_thread` worker) never called
   `guard_git_config` nor held `worktrees.guarded`, because M4R merged after M4S: on a
   laptop a filter a build run planted mid-turn ran as the operator at the next probe (every
   60 s), deterministically. `67c2747`: the probe awaits `guard_git_config` on the loop, then
   runs under `guarded`; a refusal is a failed probe (never a stall). A new deterministic
   world `heartbeat_probe` fails 5 of 5 with the fix reverted; the old scenario failed 4 of
   20 under load before and 0 of 30 after. Merged to `main` as `e5741ce`.

Task 13 to Task 15's scenarios found no engine bug; the findings that did matter are the
engine wave review's (below) and the R2/R3 behaviour (decision 10).

## Operator decisions

2026-10-06, recorded in the plan (`ceca4e6`):

- **Network once.** Allowed for Task 1's `uv lock`, run by the controller, not an agent, to
  fetch `langgraph-checkpoint-sqlite`. The controller ran `uv lock` and `uv sync` once
  (`3a5e7fb`); everything after stayed offline.
- **X1 kept.** Each acting node takes the workflow lock itself, and a per-thread invocation
  lock prevents re-entry. The rulings X1-X4 themselves were decided unattended on 2026-10-06
  (spec revision).
- **Naming and backups.** "Graph saves" (never "checkpoints") and the backup allowlist (the
  two SQLite files, `publication/`, `repos.yaml`) are confirmed.

## Live checklist

**Pending the operator.** Nothing below has run on a host. The steps are in deploy/README.md
("M5 live checklist"); the opt-in tests are `tests/live/test_m5_live.py` (L1, L2). Paste
real output in the "Result" column when it runs, with the date and the host. A mismatch is
an open item, never an adjusted fake.

| # | check | expected | how | result |
| --- | --- | --- | --- | --- |
| L1 | after the deploy, `switchboard doctor` shows `langgraph`, `langgraph tracing`, `graph saves`, `executor`, `graph threads` | each PASS or an accepted WARN with its fix | `test_m5_live.py -k l1`, as root | pending the operator |
| L2 | `sudo -u switchboard switchboard backup --out /var/backups/switchboard` against the real state dir, then `PRAGMA integrity_check` on both copies | `ok` for both; the manifest lists the two files, `publication/` and `repos.yaml`, nothing from `gh/`, `linear/`, `git/` | `test_m5_live.py -k l2`, as the daemon user | pending the operator |
| L3 | `delivery.executor: langgraph`; one real delivery to a scratch repo, `systemctl restart switchboard` while the review runs | one PR, one notice, one thread | by hand | pending the operator |
| L4 | a second scratch delivery; `systemctl kill -s KILL switchboard` during publication, then start | one PR, one branch update (the real counterpart of the in-process crash worlds, spec E19) | by hand | pending the operator |
| L5 | the offline install: the wheelhouse steps of step 6e on a host with no route to PyPI | `switchboard doctor` shows `langgraph` PASS | by hand | pending the operator |

Task 17 ran L1 and L2 once against a throwaway state dir on the build machine to check the
tests themselves (not the host): both passed, with the five doctor lines PASS ("python: new
deliveries use the Python executor", "0 active workflows on langgraph, none diverged") and
an `ok` integrity check on the copy. That is a check of the test, not a result for the
host. L5's `uv export` step was run offline; the download and the offline sync have not been.

Things the live run is most likely to change (each fails safe today): the offline commands
(L5: a platform or marker detail on the host), whether `--out` under `/var/backups` needs
the one-time `install -d` of step 6e (L2), and how long a restart takes to resume a thread
(L3: the executor's first kick waits for the tick).

## Open items and accepted risks

1. **The default executor stays `python`.** Changing it is a later decision, after real
   deliveries have run on LangGraph (spec §7.6, E10).
2. **Graph saves are never pruned.** A save is a few KB; a delivery with five correction
   cycles is in the low hundreds. The doctor line shows the size and no threshold (spec §9.3's
   1 GB WARN is not built). Pruning is a later, operator-approved decision (E22).
3. **The live checklist (L1-L5) is pending the operator.**
4. **Langchain message types still revive from a `msgpack` save** (they are on LangGraph's
   built-in safe list); Switchboard puts none in a save, and a test documents it (Task 4).
5. **A crash inside the save write (R2, R3) restarts the thread from Core's initial state**,
   a second `__start__` save, not a replay of the node (decision 10): Core decides, so no
   effect is repeated, but the companion shows the extra start.
6. **`backup` and the repair need the daemon user.** Run as root they refuse with one line.
   An operator who runs the backup from a root cron job must use `sudo -u switchboard`.
7. **Task 12's block at the end of `m5_harness.py` must stay last.** It redefines
   `companion` and `write_companion`.
8. **The `# M5 Task <n>` fences** in shared files stay until the next milestone has rebuilt
   around them.
9. **Known gap: the fallback to Python is quiet.** When LangGraph's startup acceptance fails,
   new deliveries are admitted on Python with the failed check as the reason. The reason is
   on the `workflow.admitted` event and shows in Settings (the executor section) and in
   doctor's `executor` line, but not on the task's executor chip (it says Python, as for any
   Python workflow) and not in Telegram. Documented in both READMEs and the upgrade recipe
   (read the `executor` line after setting `langgraph` and after every upgrade); a visible
   signal is a later decision.
10. **Code changes the M5 product review asked for are left to the fix round** (Task 21),
    not made in this docs task: a `backup --help` epilog, the doctor fix texts, and a
    checkpoint after the repair command.

## For the final review

Items the two final reviews (Tasks 19 and 20) should look at first. None is decided.

1. **`websockets` 17.2 is now installed** (a dependency of `langgraph-sdk`), so uvicorn
   auto-detects it and `switchboard serve` loads its WebSocket support (deprecation
   warnings in `test_serve`). The daemon has no WebSocket route and opens no new listener.
   Decide: pin uvicorn's `ws` to `none`, or accept (Task 8 notes).
2. **After a backup restore, Telegram sends "PR opened" twice.** The restored database lost
   the first notice; publication pushes the same SHA again (a no-op) and the PR is created
   once. Task 15, world d. Documented in deploy/README.md as a known quirk.
3. **The latency tail after a node that starts a run.** More than 50 ms while the graph is
   still writing its saves; a latency question, not a correctness one (Task 12).
4. **A rare companion flake.** `test_m4_routine`'s second world under load: unverified, a
   suspicion that the conftest's numbering of unnamed worlds is involved (Task 12).
5. **Doctor's `immutable` reads can be stale.** Doctor opens both databases read-only and
   immutable (S4), so it does not see the WAL: while the daemon runs, the newest writes are
   not shown, and the lines say so. PR #23's trade-off, and Task 8's `wal_checkpoint(PASSIVE)`
   after the acceptance event, narrow it.

## Engine wave review

Run after wave 3 (Task 8) over the engine seam, the graphs and the executor (Tasks 3, 7 and
8), before the E2E tasks landed. Five findings: two Important (I1, I2) and three Minor
(M3-M5). All five were fixed in **`424a92f`** ("M5 engine wave review findings (Tasks 3, 7,
8)", merged `1b9779b`, 2026-10-06 14:36:47), with `tests/test_graph_review_fixes.py` (11
tests: three probes plus one test per finding, written failing first) and the two test
adjustments under "Tests changed on purpose".

| # | finding | severity | fixed by |
| --- | --- | --- | --- |
| I1 | S1: the nodes, `await_outcome` and the router took the workflow id from graph state, which a save carries; a save naming another workflow could point a node at it | Important | the id is read from `config["configurable"]["workflow_id"]`, which the executor sets from the thread it invokes (a `KeyError` if missing); the state's `workflow_id` is a label only. A save whose label names another workflow starts a new generation (`wf_...:g2`, E6), its rows kept |
| I2 | E29: a workflow waiting on `ExecutorUnavailable` was only re-kicked when its executor changed, so it never resumed when the saves store came back | Important | `rekick_executor_waits` also retries an `ExecutorUnavailable` wait on the same executor once the executor's `_store_alive()` probe passes, at most one retry per workflow in flight (so at most one per tick) |
| M3 | pinning: a workflow repaired to Python during a running LangGraph invocation could still be acted on by that invocation | Minor | a repaired workflow is never acted on: the node does nothing, `await_outcome` never pauses, the router ends the thread, `_invoke` returns early, and both paths hand the workflow to Python with a kick |
| M4 | X2: a "workspace busy" hold was resumed on every kick (Task 8's deviation), re-entering nodes and writing saves while the workspace was held | Minor | a busy hold resumes only once the task's reservation is free (read without writing); until then the kick re-arms M4's busy timer and writes no save; it resumes when the holder releases (Task 13's X2a pins it) |
| M5 | `recover()` selected terminal LangGraph threads that were already at `__end__` | Minor | `recover()` selects only terminal LangGraph threads not already at `__end__` |

The finding descriptions are the commit message's items read back (the review's own text is
not in the controller's notes): each "finding" cell states the behaviour the fix changes.

## Final review

Both reviews ran read-only at `952718a` on M5's whole range, after the wave 5 gate. The fix
round ran as three parallel groups, each on its own files, from `377f629`.

### Security review (Task 19, Opus): READY WITH FIXES, no Critical or Important

**Verified, with probes in the controller's scratchpad:**
- **S1:** the strict serializer is on both saver attributes and on LangGraph's compile-time
  copy. json/pickle saves and pending writes are refused. Forged msgpack that tries to
  construct `subprocess.Popen` or call `os.system` never runs. A forged LangChain object in
  the metadata stays a dict. All five engine-review fixes (`424a92f`) are present.
- **S2:** no `pickle`, `marshal` or `shelve`.
- **S3:** zero `connect`, `sendto` or `getaddrinfo` calls at runtime, with hostile
  LangSmith/LangChain/OTEL settings. `langgraph_sdk` and `websockets` are never imported at
  runtime. Both new routes are `GET`s on the guarded router.
- **S4 and S5:** immutable read-only opens; owner and 0600 checks on the saves file and its
  side files; the backup and repair commands refuse a non-owner.
- **S6 and S8:** backups copy the allowlist only, never follow symlinks, 0700/0600.
- **S7:** `publication.py`, the runtimes, the channels and the orchestrator are unchanged.
  There are no new user messages or question kinds. `daemon_git` only gained a checkpoint.
  The heartbeat guard (#24) holds in the worker thread.
- **Dependencies:** exact pins, `langchain-core` 1.6.7 (floor 1.2.5), no forbidden
  distribution, licence test green.

**Findings (all Minor), and the fixes:**

| # | finding | fixed by |
| --- | --- | --- |
| M1 | uvicorn auto-loaded `websockets`, so an Upgrade request was parsed before `require_login` | B: `ws="none"` in both `uvicorn.Config` calls; tested live |
| M2 | on a laptop, `backup --out` could sit inside the sandbox's read allowlist | A: laptop `--out` must be under `$HOME` and outside the allowlist |
| M3 | a backup could copy itself (an `--out` inside `publication/`) | A: refuse any `--out` inside the state dir; the walk skips its own root |
| M4 | `--out` was checked by mode, not owner (symlink race) | A: owner check on `--out` and its parent; created without following symlinks |
| M5 | a forged non-string `last_node` raised a failure question | B: the router treats a non-string as `START` |
| M6 | the E2E socket guard missed `getaddrinfo` and `sendto` | B: both are guarded and recorded |

### Product review (Task 20, Sonnet): READY WITH FIXES

Every failure the reviewer forced either fell back to python or waited, with no errors.
The doctor lines on fresh and upgraded (schema 9 → 10) configs read correctly.

| # | finding | fixed by |
| --- | --- | --- |
| P1-1 | no M5 operator docs | Task 17: upgrade (backup before the restart), on/off recipe, repair, the five doctor lines |
| P1-2 | restore undocumented; a naive restore mixes data | Task 17: "Restoring from a backup (M5)"; A: `backup --help` epilog and a closing "to restore" line |
| P2-1 | after a repair, doctor still said "run the repair" | A: the repair runs `checkpoint_passive` after its write |
| P2-2 | doctor fix texts were prose | B: runnable commands (`uv sync --frozen --no-dev`, `systemctl`, `mv` of the file with its `-wal`/`-shm`, the real env file, restart) |
| P2-3 | the "unavailable" text stuttered and had no next step | B: "the LangGraph executor is unavailable: <cause>; see `switchboard doctor` (executor)"; C: chip "LangGraph unavailable", cause in the tooltip |
| P2-4 | a Python fallback was invisible on the task | C: "Python (fallback)" chip with its reason; Task 17 documents the gap |
| minors | triple "agent working", `await_outcome` jargon, `(setting)`, self-referencing `next`, long save ids, the startup deprecation warning | C (dashboard wording), B (the warning) |

Accepted, not fixed (each recorded under open items):
- the ~50 ms tail after a node that starts a run (no operator impact)
- a second "PR opened" notice after restoring a backup taken before the PR (cosmetic)
- the rare `test_m4_routine.4` companion flake under load (test-only)
- `m4r_usage_caps.token_cap`'s interrupt order reads oddly
- the daemon-side fix texts (`saves._fix`, the daemon's tracing fix, `REINSTALL`) still use the older wording in `GET /api/executor`

### Fix round (Task 21)

| group | commit | merged | files |
| --- | --- | --- | --- |
| A (Opus): backup and repair | `afe4276` | on `switchboard-m5` | `backup_cli.py`, `workflow_cli.py`; 19 new backup tests (they failed first); one deliberate change: E2E world d backs up under `$HOME` |
| B (Opus): server, graph, doctor | `796af60` | `95a335c` | `serve.py`, `graph/build.py`, doctor texts, `executors.unavailable_reason`, `deps.require_langgraph`, the E2E socket guard; `test_m5_fix_b.py` (16, 13 failed first); regenerated `m5_executor_pinning`, `m5_graph_saves` (reason and doctor text only) |
| C (Sonnet): dashboard wording | `5d66594` | on `switchboard-m5` | `web-ui/src` (new `lib/executor.ts`); vitest 354 → 385; regenerated `m5_browser` (sha1 `bd11bce`) |

**Behaviour change:** on a laptop, `switchboard backup` refuses an `--out` outside `$HOME`
(for example `/tmp`, or an external volume). Servers back up to `/var/backups/switchboard`
as before.

### Final counts

Final gate at `95a335c` (every build task, the wave-review fix and fix groups A, B and C
merged), 2026-10-06:

- **Full suite:** 6657 passed, 25 skipped, 29 deselected (live), **1 failed** (33m14s).
  `test_dependency_licences::test_no_langchain_langsmith_sdk_or_pickle_imports` failed:
  fix B silences the import-time deprecation warning by importing LangChain's warning
  *class* in `workflow/graph/deps.py`, and the guard forbids every `langchain*` import. Fix
  B's checks didn't include this test.
  - Ruling: the warning class revives nothing and traces nothing. The guard now allowlists
    exactly that one name, from that one module, in that one file, and the allowlist is
    pinned by its own test.
  - Any other LangChain import still fails: a probe import of `langchain_core.load` made
    the guard fail.
  - Fixed in `fdd2503`.
- **`tests/e2e` second pass:** 170 passed. **LangGraph parity pass** (every `test_m4*`
  under `SWITCHBOARD_E2E_EXECUTOR=langgraph`): 117 passed. Artifact drift after both
  passes: none.
- **ruff:** clean. **OpenAPI:** the generated schema equals `web-ui/openapi.json`.
- **Web UI:** vitest 385 passed; build ok.
- **Browser flows:** `e2e` 1, `e2e:m4` 2, `e2e:m4l` 1, `e2e:m4r` 1 and `e2e:m5` 1 passed.
  - `e2e:m4b` failed on its artifact: Task 11's executor chip now shows "Python" on the
    stack review's cards (5 lines added, nothing else). `e2e:m4b` was not among Task 11's
    checks.
  - The artifact is regenerated in `fdd2503`, and `e2e:m4b` passes.
- **After `fdd2503`:** `test_dependency_licences` 18 passed, `e2e:m4b` passed, the docs tests
  passed. The rest of the head since `95a335c` is docs and the main merge (#25, #26).
- **Live checklist (L1-L5):** pending the operator.

## Ledger actuals

The estimate is in the plan ("Estimate", written before any work). The actuals are in
`docs/superpowers/ledger.md` ("M5 LangGraph"): the build, reviews and fix round took about
4h of wall-clock time on 2026-10-06 (12:54 → about 17:00 EDT, one pause under 90 minutes),
and about 325M tokens across 29 agents, planning included. The estimate was 8-10h active,
11-13h calendar, and 0.45-0.65B tokens.

## Post-implementation cleanup proposal

Propose only; nothing below is deleted. The standing rule: propose what to delete, delete
only after the operator approves.

- **Branches and worktrees, after the PR merges:** `m5-t0` to `m5-t18`, `m5-w1`,
  `m5-wave-fix`, the integration branch `switchboard-m5`, `switchboard-m5-plan`,
  `switchboard-m5-plan-2`, the fix branches `switchboard-fix-doctor-ro-db` and
  `switchboard-fix-guard-flake` (both already merged to `main`), and the matching directories
  under `.claude/worktrees/`. Everything on them is in `switchboard-m5`'s history.
- **UNUSED code:** `_fallback_strict_serde` in `tests/test_langgraph_contract.py`, once the
  contract tests have run against a second `langgraph-checkpoint` version.
- **Fences:** the `# M5 Task <n>` comment fences in shared files can stay until the next
  milestone has rebuilt around them.
- **Scratch:** the controller's briefing files and notes for M5, the throwaway state
  directories the E2E harness makes, and the `requirements.lock` and `wheelhouse/` of a
  trial offline install.
- **Server:** keep every `*.aside-<stamp>` file a restore or a repair made until the
  operator has checked the new ones; keep `/var/backups/switchboard` (backups are never
  pruned by Switchboard).
- **Kept on purpose:** the artifacts under `tests/e2e/artifacts/m5_*` and
  `tests/e2e/artifacts/m5_graph/`, this record, and `follow-up 013` (parallel plan
  execution), which M5 does not ship.
