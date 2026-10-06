# Switchboard M5: LangGraph workflow execution (design)

## Revision 2026-10-06 (after M4S and M4R)

This design was written on 2026-10-04 against M4-era code (`f355d08`), before M4, M4L and
M4b were merged and before M4S (security hardening) and M4R (stall recovery, caps and hook
policy) existed. It is revised here against **`dbcbc62`**, the final M4R head, which holds M4,
M4L, M4b (with its final fix round), M4S (PR #20) and M4R. The inputs were the drift audit of
the old plan (cross-cutting findings X1-X6, a per-task drift list, "spec points found
inexact", the security summary S1-S6, parallel-start safety) and a grep of today's code.
Section numbers are kept; every section changed here says "(rev. 2026-10-06)". Nothing was
removed: a statement that is now wrong was replaced where it stood, and the change is listed
below. The decisions X1-X4 were made unattended under the operator's standing instruction
("decide defaults and record them"); each names its alternative.

### What changed, and why

| # | where | change | why |
|---|---|---|---|
| V1 | status, all `path:line` | written against `dbcbc62`; "the code wins" caveats replaced by as-built names | M4, M4L, M4b, M4S and M4R are merged |
| V2 | §1.2 | `PythonExecutor.run` is `async with engine._wf_lock(wf_id): await engine._advance(wf_id)`, a zero-diff move, not a rewritten loop | `_advance` (`workflow/engine.py:686`) also handles `NotFound`, `KindNotBuilt`, the `"no open step"` log, the `_fingerprint` no-progress stop and the double-`Conflict` rule; the old sketch dropped all five |
| V3 | §1.2 | `advance` (`engine.py:679`) keeps `_wf_lock`/`_forget_lock` for Python and dispatches a LangGraph workflow to its executor, which does not hold the workflow lock across the invocation (X1) | the old rewrite replaced the re-entrant `_wf_lock` (Task 11a I1, 11b M2) with a plain lock and dropped `_forget_lock` (M9) |
| V4 | §1.2 | `decide_for` is a public alias of `_decide` (`engine.py:744`); `fail_unexpected(wf_id, action, exc)` matches `_fail_unexpected` (`:1139`); new `fingerprint(view)` and `workflow_lock(wf_id)` aliases | `_decide` answers a terminal workflow and a closed task before `kinds.kind_for` (X5); the old signature took a view |
| V5 | §1.2 | errors from `executor.run` are caught: executor and graph-store problems and `KindNotBuilt` become waiting reasons, anything else goes to `_fail_unexpected` (E29) | under the old sketch they escaped `advance` and only `_reap` logged them: a silent stall |
| V6 | §1.2, §10 | `waiting_reason` (`engine.py:2337`) names an executor problem before asking `_decide` | `_decide`'s `Wait` reason hid "executor unavailable" whenever the workflow sat at a gate |
| V7 | §7.2 | admission happens in `intake.start_delivery` (`workflow/intake.py:756`, `transitions.admit` at `:812`) and, for stacks, in `_admit_snapshot_tx` (`workflow/stack/intake.py:477`) used by `create_stack_review`, `start_stack_review` and `rerun_stack_review`; `admit_tx`'s new keywords follow M4b's `first_step`, `first_input` | `admit_delivery` only creates the draft; Linear, the orchestrator and `POST /tasks/{id}/start` call `start_delivery` directly; the old plan named only two stack callers |
| V8 | §2.2, §3.2, §5.2 | **X1**: node-scoped workflow lock plus a per-thread invocation lock | a LangGraph node runs in a child asyncio task, so the old "node runs inside `advance`'s lock" deadlocks on every close inside an action |
| V9 | §2.2, §2.3, §5.2 | **X2**: a per-invocation progress guard parks a no-progress node at `await_outcome` with a `hold` key; the double-`Conflict` rule is kept | without it a busy workspace spins ~50 nodes and ~50 saves per kick, and a persistent `Conflict` is never asked |
| V10 | §2.5, §5.2, §7, §9.3, §10 | **X3**: a terminal workflow's thread is recorded ended by Core without an invocation, and observers treat a terminal workflow as ended | `cancel`/`manual` answers, task closes and recovery move a workflow to a terminal status outside the graph, so its thread kept a live position forever |
| V11 | §2.2, §2.5 | **X4**: a `close` node performs `TaskClosed` | `TaskClosed` names no step; the old `node_for` raised `ValueError` inside LangGraph and the M4 carry-over close never ran |
| V12 | §3, §6, §8, §9, §10, §11 | LangGraph's checkpoints are called **graph saves** in Switchboard: file `graph-saves.sqlite`, module `workflow/graph/saves.py`, setting `delivery.graph_saves`, doctor line `graph saves`, position key `save_id`, scenario `m5_graph_saves` | M4R already owns "checkpoint" (the restart checkpoint: `workflow/checkpoint.py`, `restart-v1`, `run.checkpoint_unread`, "Continue (restart from checkpoint)") |
| V13 | §3.2 | the serializer is a strict subclass whose `loads_typed` refuses every type tag but `null`, `bytes`, `bytearray`, `msgpack` (S1) | `JsonPlusSerializer.loads_typed` still revives `{"lc": …}` objects under a `json` tag; the saver never writes one, so such a row is tampering |
| V14 | §6.1 | a floor `langchain-core>=1.2.5`, checked by `deps.installed_problems`; `langgraph-checkpoint-sqlite` is not in the local uv cache, so plan Task 1 needs the network once | CVE-2025-68664 (serialization injection) in older langchain-core; nothing stopped a re-lock from going lower |
| V15 | §6.1 | the licence guard evaluates environment markers | `uv.lock` has `pywin32`/`colorama` behind `sys_platform == 'win32'`; following them on macOS or Linux raises `PackageNotFoundError` |
| V16 | §5.3, E8 | the capacity pre-check is M4's `_still_waiting` (`engine.py:1652`), already used for both executors by `start_waiting_step` (`:1614`); the planned `capacity_blocked` is dropped (E33) | M4's final product added the no-write check; the old plan's names (`_Waiting`, `step_persona`, `has_free_slot`, `.account`) did not exist |
| V17 | §7.5 | acceptance runs only when needed (E25); it receives the app's `env` mapping; the self-test also pins that nodes run in child tasks | running it on every boot imports LangChain and creates the saves file even with `executor: python`, and slows every E2E world |
| V18 | §7.4 | the repair command runs only as the state dir's owner; the tick re-kicks workflows parked on an executor problem whose executor changed (E26, E27) | the old "picked up within 10 s" had no mechanism; a root-run CLI would create root-owned `-wal`/`-shm` files |
| V19 | §8 | **migration 10**; statements in a tuple; `delivery.graph_saves` must resolve under the state dir (S5) | M4b's final fix C1 took 7, M4S 8, M4R 9 (`core/migrations.py:288,297,326`); `Migration = tuple[int, tuple[str, ...]]` (`:13`); the old validator only required an absolute path |
| V20 | §9.1 | `switchboard backup` copies an allowlist (the two SQLite files, `publication/`, `repos.yaml` when it is in the state dir), runs only as the state dir's owner, and refuses an `--out` an agent could reach (E28, S6, S8) | on a laptop the state dir holds `gh/`, `linear/` (secrets), `git/`, `hooks/` (M4R logs) and `validation/`; a root-run backup locks the daemon out of its own databases |
| V21 | §9.3 | the doctor opens SQLite only with `mode=ro&immutable=1`, never `store.connect`; owner checks use `(uid_of or lookup_uid)(daemon_user)`; lines are `doctor.Check(name, ok, detail, warn)` with the fix in `detail`; wired by rebinding `run_checks` after M4R's block (`doctor.py:3877-3900`) | `store.connect` migrates and writes the install secret; the doctor runs as root on a server |
| V22 | §10 | `DeliveryOut` is at `web/models.py:481`; a stack review's executor goes on `StackSnapshotOut` (`web/stack_models.py:110`); the router mounts under `/api` (`web/api.py:795-799`); the chip lives in `web-ui/src/components/WorkflowTimeline.tsx` | the old placement named files that do not hold these models |
| V23 | §11.1 | parity covers every `test_m4*_*.py` scenario: M4, M4L, M4b, **M4S and M4R** (E30); enforced by `tests/e2e/conftest.py`, with a separate flag for companions | M4S's exfil scan and M4R's stall, cap and hook paths run inside graph nodes too; some M4S tests write artifacts outside the harness |
| V24 | §11.2 | scenarios for X1-X4 and for the security requirements; scenario 4 renamed `m5_graph_saves`; crashes reuse `m4_harness.Crash`; R1 hooks `start_step_or_wait`; R12 added | rulings need E2E proof; `workflow_fixtures.SimulatedCrash` is an `Exception` and would turn a crash into a failure question |
| V25 | §4.2 | `StackKind.finish` row corrected | there is no `mark_notified_tx`: the "review ready" notice is a `core_to_user` message row in the finish transaction (`workflow/stack/kind.py:194-219`) |
| V26 | §4.3 | R12: a crash after the exfil scan and the `before_publish` hooks passed, before the push op is journaled | M4S and M4R put both inside the publish node; a replay runs them again (at-least-once hooks, as under Python's recovery) |
| V27 | §12, decisions | E5, E8, E15, E21, E24 revised where they stand; E25-E36 added | X1-X4, naming and the security requirements are decisions |
| V28 | §5.4 (new) | the heartbeat never judges a graph wait; stall, cap and hook-config questions ride `await_outcome` like every other question (E31) | M4R's monitor judges runs only (`core/heartbeat.py`, `JUDGED = ("starting", "running")`) |
| V29 | §1.2 | `PythonExecutor` and `LangGraphExecutor` share no new state with M4R's `_capping` or M4R Task 11's `_hooks` | both stay engine-owned, as before |
| V30 | §6.2 | M5 adds no git call, no orchestrator wake, tool or text, no Telegram message and no question kind (S7) | M4S's `daemon_git` refuses writes to task worktrees; the orchestrator runs every non-user wake in a fresh session (`orchestrator/agent.py:10-11`) |

### Rulings X1-X4 (decided 2026-10-06, unattended)

**X1. The workflow lock under LangGraph: node-scoped.** LangGraph 1.0.10 on Python ≥ 3.11 runs
every node and every conditional edge in a **child asyncio task** (`RunnableSeq.ainvoke` →
`asyncio.create_task(..., context=…)`). `DeliveryEngine._wf_lock` (`engine.py:637`) lets a
caller re-enter only when it is the task that holds it. So the old design, where `advance`
holds the lock and a node runs inside it, deadlocks on every close made inside an action:

- publish: `PublishStep.run` → `finish_delivered` (`publication.py:705`) → `manager.close_task` → `after_close` → `_close_workflow` (`engine.py:1697`, takes `_wf_lock`);
- `TaskClosed` → `_close_workflow`; `Finish` → `_finish` → `finish_delivered`;
- M4b `Finish("completed")` → `StackKind.finish` → `_close_and_notify` → `close_task`;
- **M4R**: `ReadOutput` → `manager.send` (`core/runs.py:2409`) → `_resume` → the reopen hook guard (`:619-620`) → `_refuse_reopen` → `hook_config_refused` (`engine.py:1113`, takes `_wf_lock`).

**Decision.** `LangGraphExecutor` holds a **per-thread invocation lock** (its own
`asyncio.Lock` per workflow, never the workflow lock) around `aget_state` → `ainvoke` →
recording the position, so one thread is never invoked twice at a time. **Each node that
acts** (the phase nodes, `failure`, `finish`, `close`) runs its read-decide-perform inside
`async with engine.workflow_lock(wf_id)` (the public alias of `_wf_lock`). The node's own task
then owns the lock, and every re-entry listed above works by the existing task-identity rule,
unchanged. The router and `await_outcome` only read Core (and the router may write one
`graph.diverged` row in a synchronous transaction); they take no lock. Lock semantics inside
an action are therefore exactly M4's: in Python the performing task is the advance task that
holds the lock, under LangGraph it is the node task that holds it, and tasks spawned during the
action are non-owners in both. The one difference is that the lock is released between two
nodes; that is the same as between two kicks, and every node re-reads Core first. A kick
spawned inside a node calls `advance`, which waits on the invocation lock, never on the
workflow lock, so it cannot deadlock and cannot run beside the invocation.

**Alternative (rejected).** Record lock ownership in a `ContextVar` (LangGraph copies the
context into its child tasks) and make `_spawn` start tasks from a fresh context. Rejected
because *every* task created inside a node inherits the context, not only `_spawn`'s: the
Claude session pump (`runtimes/claude.py:490`), the Codex RPC loops
(`runtimes/codex_rpc.py:106-108,227`) and routine escalation (`workflow/routine.py:170`) would
carry "lock held" for their whole life and bypass the lock while an invocation holds it. A
fresh context in `_spawn` would also drop M4S's git-config guard (`core/worktrees.py:1526`
`_GUARDED`) and M4b's export keys (`workflow/stack/export.py:143`) for every kicked task.

**X2. No progress: a per-invocation guard in the executor, not in graph state.** M4's loop
stops when an action changed nothing (`_fingerprint`, `engine.py:418`; a start that met
`WorkspaceBusy`, a runner with work in flight) and asks after a second `Conflict` on the same
rows. **Decision.** A phase node takes `engine.fingerprint(view)` before and after `perform`;
unchanged → the executor's in-memory `Progress` for this invocation gets
`hold = (reason, mark hash)`, the reason being `engine._waiting.setdefault(wf_id, "in progress")`
as M4 sets it. The router sends a held invocation to `await_outcome`, which interrupts with the
key `["hold", <mark hash>]`. On the next kick the executor computes the current key the same
way (a `Wait` → its wait key; another action → `["hold", hash(fingerprint)]`) and resumes only
when it differs. A `Conflict` records its mark; a second `Conflict` on the same mark within one
invocation → `engine.fail_unexpected` (M4's rule). Proof: a busy workspace costs one node
execution and at most two saves per kick, never a `GraphRecursionError`. **Alternative
(rejected):** keep the marks in `GraphState`: state would steer behaviour (S1) and stop being
ids-only.

**X3. Terminal workflows end their thread: recorded by Core, no invocation.** **Decision.**
In-graph, the router maps a terminal `Wait` (`delivered`, `manual`, `cancelled`, `completed`)
to `END`, so a publish or finish inside the graph ends the thread there. Out of graph (a
`cancel` or `manual` answer applied in `answer()`, a task closed through the API, M4b's
recovery finishing a stack, `recover()` spawning `finish_delivered` after an R7 crash),
`advance` and `recover()` call `transitions.end_graph_thread` for a LangGraph workflow that is
terminal and whose position is not `__end__`: one `graph_threads` update and one
`graph.thread_ended` event (`by: core`, `reason: <status>`), with no LangGraph call. Observers
(`executor_out`, `/graph`, the doctor's `graph threads`) treat a terminal workflow as ended
whatever its position says. **Alternative (rejected):** invoke once so the router reaches
`END`: it resumes a graph for a finished workflow, writes saves and runs node code for nothing.

**X4. `TaskClosed` gets its own node, `close`.** **Decision.** A special node `close`, like
`failure` and `finish`, declared reachable from every node and from `START`; it performs
`TaskClosed` through `engine.perform` (→ `_close_workflow`, which re-enters the workflow lock in
the node's task, X1). **Alternative (rejected):** map `TaskClosed` to `finish`: the trace and the
divergence alarm would mix "delivered" with "the task was closed under the workflow".

X5 (`decide_for` = `_decide`) and X6 (both kinds are covered through `_perform`, which routes
`review_stack` actions through `_perform_kind`, `engine.py:758-816`) are confirmations, folded
into §1.2.

### Naming: graph saves, not checkpoints

"Checkpoint" in Switchboard means M4R's **restart checkpoint**: the prompt a stalled or capped
step restarts from (`workflow/checkpoint.py`: `DiffFacts`, `capture_diff`, `previous_session`,
`approved_plan`, `manual_checkpoint`; template `workflow/prompts/restart-v1.md`;
`prompting.restart_prompt`; event `run.checkpoint_unread`; the button "Continue (restart from
checkpoint)"). M5 never uses the word for its own things. LangGraph's checkpoints are **graph
saves**:

| thing | M5 name |
|---|---|
| the SQLite file | `<state dir>/graph-saves.sqlite` |
| the module | `workflow/graph/saves.py`: `SaveStore`, `SaveFileProblem`, `saves_path`, `strict_serde` |
| the setting | `delivery.graph_saves` |
| the doctor line | `graph saves` |
| a save's id in `graph_threads.position_json` and the API | `save_id` |
| the test file and the E2E scenario | `tests/test_graph_saves.py`; `test_m5_graph_saves.py`, artifact `m5_graph_saves` |
| docs | "graph saves (LangGraph's checkpoints)" once, then "graph saves" |

LangGraph's own API names (`checkpointer=`, `AsyncSqliteSaver`, `aput`, `aput_writes`,
`checkpoint_id` in a config, its `checkpoints` and `writes` tables inside
`graph-saves.sqlite`) appear only in code under `workflow/graph/` and in tests that wrap the
saver. No Core table, column, event, setting, API field or doctor line of M5 contains
"checkpoint".

### Security requirements (from the audit's S1-S6, plus S7-S8)

| # | requirement | where |
|---|---|---|
| S1 | **Graph saves deserializer.** `strict_serde()` returns a `JsonPlusSerializer` subclass (`pickle_fallback=False`, `allowed_json_modules=None`, `allowed_msgpack_modules=None`) whose `loads_typed` refuses every tag except `null`, `bytes`, `bytearray`, `msgpack` (a refused tag is a `SaveFileProblem`, which the executor treats as an unreadable save: a new generation, E6). `deps.installed_problems` fails when `langchain-core` < 1.2.5. Graph state is ids only, never read to decide an action, and a test proves it. A tampered save can cause at most a replay that re-reads Core or a stall until Core changes; never a duplicate effect, because Core's identities decide (§4). Blocked msgpack types come back as raw values (library behaviour), so state values are type-checked by `check_primitive` before use in the position. | §3.2, plan T1, T4, T7 |
| S2 | **No pickle.** Switchboard has no `pickle`, `marshal` or `shelve` (an AST test keeps it so); LangGraph's `pickle` path is reachable only with `pickle_fallback=True`, and a test proves a `pickle`-tagged row is refused. | plan T1, T4 |
| S3 | **No new network, process or listener surface.** No subprocess, no listening socket; `langsmith` arrives transitively and stays inert: tracing forced off before the first import, and acceptance fails when a LangSmith/LangChain key or endpoint is set. New HTTP routes are read-only `GET`s under the `/api` router (`require_login`, `require_same_origin`). New CLIs run locally. The M5 E2E fails a test on any non-loopback connection. | §6.2, §10, plan T1, T5, T9, T10 |
| S4 | **M4 invariants.** Core is the only writer of `switchboard.db` (`graph_threads` is written through `transitions`); Core's connection stays on the event-loop thread (every node and the router are `async def`); one invocation per thread (the invocation lock, X1). **No root-owned `-wal`/`-shm`:** the doctor opens both SQLite files with `file:<p>?mode=ro&immutable=1`; `backup` and `workflow executor` refuse to run (exit 2) unless the effective uid owns the state dir. | §3.2, §7.4, §9, plan T4-T6, T18 |
| S5 | **The saves file is daemon-only.** `delivery.graph_saves` must be absolute and resolve under the state dir (`db_path.parent`, 0700, denied to sandboxes by M3c home confinement); its parent must be owned by the daemon user and not group- or world-writable; the file must be a regular file (no symlink), owned by the daemon user, mode 0600. Checked at config load (the path) and before every open (owner, mode, parent): an agent can never plant a crafted save for the deserializer. | §7.1, §8, plan T2, T4, T5 |
| S6 | **Backups hold no credentials.** `switchboard backup` copies an allowlist only: `graph-saves.sqlite`, `switchboard.db` (online backup API), `publication/`, `repos.yaml` when it lives in the state dir. Never `gh/`, `linear/` (the laptop's Linear key), `git/` (`remote.gitconfig`, `trusted-config`), `hooks/`, `validation/`, account dirs, the Telegram token file. | §9.1, plan T6 |
| S7 | **M4S and M4R surfaces are untouched.** M5 adds no git call (M4S's `daemon_git`, `core/worktrees.py:160`, refuses writes to task worktrees); no orchestrator wake kind, tool or text (the orchestrator runs every non-user wake in a fresh session, `orchestrator/agent.py:10-11`; `graph.*` and `executor.acceptance` events never wake it); the exfil scans still run before the `before_publish` hooks and both before any push op (`publication.py:769-799`); the worktree hook guard and `before_run` still run inside `start_step_run` (`engine.py:910-935`); no new Telegram message (B12) and no new question kind. | §5.4, §6.2, plan T7, T8, T19 |
| S8 | **Backups are secrets.** `switchboard.db` holds the install secret (kv `install_secret`, `core/store.py:84`), run messages and question bodies. The backup dir is 0700 and its files 0600; `--out` is refused (exit 2) under `worktree_root`, any repo's path, any account's `config_dir`, the gh or Linear dir, or a parent that is group- or world-writable; the manifest records sizes and sha256 only. | §9.1, plan T6 |

### M4S and M4R interactions

| # | seam (as built) | what M5 does |
|---|---|---|
| A1 | migrations: 7 = M4b fix C1, 8 = M4S, 9 = M4R (`core/migrations.py:288-397`; the M4S comment at `:295` still says "M5 uses 9") | **M5 takes migration 10**; its fenced comment says so; M4S's comment is not edited |
| A2 | M4R's restart checkpoint (`workflow/checkpoint.py`, `restart-v1`, purpose `restart` in `records.PURPOSES`) | naming above; a `restart` step has the stalled step's kind, so it maps to the same node; no graph change |
| A3 | M4R lock takers outside the graph: `handle_stall` (`engine.py:1792`, from the tick at `app.py:222`), `_cap_running` (`:2120`, from `check_budgets`), `HookLifecycle._after_stop` (`workflow/hook_lifecycle.py:359`), `fail_open_step` (`:503`, the event hook pool's `on_fatal`) | they wait for the node-scoped lock (X1); between two nodes they may run, exactly as between two kicks today; `_after_stop` is spawned before the kick it precedes, so `asyncio.Lock`'s FIFO order still gives it the lock first |
| A4 | M4R lock taker inside an action: `hook_config_refused` on a reopen during `ReadOutput` (`core/runs.py:619-620`, `:688`) | re-enters in the node's task (X1); E2E world X1c |
| A5 | the stall question (`core/stalls.py:63` `QUESTION_ACTIONS = ("manual", "retry_step", "cancel")`), the stall restart step (purpose `restart`), the budget cap question (`core/caps.py`, `_cap_at_start` `engine.py:2186`, `extend_budget`), the hook-config question (`questions.HOOK_CONFIG_ACTIONS`, `restore_hooks`/`allow`), the exfil-scan question (`publication._ask_exfil`) | all are Core rows: the graph parks at `await_outcome` with the question id and resumes on the changed wait key after `DeliveryEngine.answer` kicks; parity runs every `test_m4r_*` and `test_m4s_*` scenario under LangGraph |
| A6 | the hook guard and `before_run` hooks inside `start_step_run` (`engine.py:927-935`) | unchanged; they run in the `StartAgentStep` node under the node-scoped lock |
| A7 | the exfil scans before `before_publish` (`publication.py:769-799`), both before the push op is journaled | unchanged; a crash after both passed and before the push op replays both (R12, at-least-once, as under Python's recovery) |
| A8 | M4R event hooks: `delivered` fires at the transition only (`publication.py:700-702`, `engine.py:1262-1266`) | a replayed `publish`/`finish` node finds `Wait("delivered")` and performs nothing, so no second `delivered` event hook |
| A9 | M4S's git-config guard is a `ContextVar` scoped per action (`worktrees.guard_scope` `:1545`, `hold` `:1554`, used at `publication.py:658,735` and `core_steps.py:398`) | unaffected: LangGraph copies the context into the node task, the scope opens and closes inside the node, and X1 changes no context |
| A10 | M4S `daemon_git` refuses writes to task worktrees | M5 makes no git call; the R4 crash hook wraps `gitops.push_sha` and calls the original |
| A11 | the orchestrator's fresh-session rule for non-user wakes; `answer_question` refuses workflow questions (`orchestrator/tools.py:1227`) | no new wake kind, tool or text; scenario 3 checks the refusal leaves the graph unchanged |
| A12 | M4R's heartbeat judges runs only (`core/heartbeat.py:74`); time waiting for the operator never counts | a graph wait or an executor wait is never a stall (E31); a stall restart happens outside the graph and the graph follows Core |
| A13 | doctor: M4R rebinds `run_checks` at the end of `doctor.py` (`_run_checks_before_m4r`, `:3877-3900`) | M5 appends the same pattern (`_run_checks_before_m5`), so neither block is edited |
| A14 | settings: `DeliverySettings` at `config.py:204` (after `validation_log_dir`, `:220`); M4R's `HeartbeatSettings`, `BudgetSettings`, `HooksSettings`; `Config.sandbox_deny_read` (`:1056`) | two fields and a validator in `DeliverySettings`; the under-the-state-dir rule in a fenced `Config` validator; `sandbox_deny_read` is not changed (the state dir is already denied, and a change would move every sandbox profile in the M4S artifacts) |
| A15 | the lifespan (`app.py:431-492`): `manager.recover()`, the heartbeat's `resume_from_snapshots`, `engine.recover()`, `event_hooks.start()`, `engine.stop()` | `await engine.start_executors()` goes after `resume_from_snapshots` and before `engine.recover()`; the store closes in `engine.stop()` |
| A16 | E2E harnesses wrap `build`: M4L `LinearWorld.start`, M4R `M4RWorld.start` (`tests/e2e/m4r_harness.py:276-284`, adds `process_probe=`) | M5 passes `saver_factory=` in `World.start`'s own `build(...)` call (`tests/e2e/m4_harness.py:543`); both wrappers pass keywords through |

### Spec points found inexact (fixed below)

- §4.2: there is no `mark_notified_tx` (V25).
- §7.2: the admitting compare-and-set is in `start_delivery`, not `admit_delivery` (V7).
- §3.2, §5.2: "the graph runs on the loop" is true, but each node is a separate asyncio task (X1).
- §5.3, E8: the capacity pre-check is already M4's `_still_waiting` (V16).

---

Status: design, written unattended (2026-10-04) under the operator's authorisation for the
M4 → M4L → M4b → M5 run, **revised 2026-10-06 against `dbcbc62`** (above). Every product
decision the operator has not made is listed in "Decisions made unattended — review" at the
end (E1-E36). The implementation plan is
[`plans/2026-10-04-switchboard-m5-langgraph.md`](../plans/2026-10-04-switchboard-m5-langgraph.md),
revised the same day.

Extends the [roadmap](2026-10-01-switchboard-roadmap.md) M5 section and builds on the
[M4 delivery design](2026-10-04-switchboard-m4-delivery-design.md), the
[M4L Linear intake design](2026-10-04-switchboard-m4l-linear-intake-design.md), the
[M4b stack review design](2026-10-04-switchboard-m4b-stack-review-design.md), the
[M4S security design](2026-10-05-switchboard-m4s-security-design.md) and the
[M4R stall recovery design](2026-10-05-switchboard-m4r-stall-recovery-design.md). Where they
differ on M5, this document wins. (rev. 2026-10-06) Names below are those of the code at
`dbcbc62`, with `path:line` under `switchboard/src/switchboard/`. If a later fix round moves a
name, the implementer keeps the intent and records the mapping in the M5 execution record.

## Goals

1. Run delivery and stack-review workflows on **LangGraph** (the MIT library, in-process,
   no Agent Server) with its **SQLite checkpointer in a separate file** (the graph saves file),
   inside the existing daemon.
2. **Core stays authoritative** for lifecycle, permissions, questions, receipts and every
   external effect. Graph state holds ids only: workflow version, task and step ids, output
   references and the waiting-question reference.
3. Graph nodes **request Core operations and await recorded outcomes**. No node holds a
   native worker session; an agent step is "start the run (or adopt it)", then an interrupt
   until Core records the run's turn end.
4. **No duplicate effects after any restart**: every operation identity is persisted before
   dispatch, a replayed node reuses the run, candidate, validation, publication receipt or
   question it already created, and E2E proves it at every dangerous point (after dispatch
   before the save, after push before PR, after PR before the save, after an answer
   before resumption).
5. **Graph interrupts are bridged to the existing durable questions.** An accepted answer
   (validated and recorded by Core) schedules resumption; nothing reaches the graph that
   did not pass Core's checks.
6. **Executor and workflow version are fixed at admission.** Workflows admitted under the
   Python executor finish under it; new workflows use LangGraph only when the operator
   chose it and the startup acceptance checks passed.
7. **Backup and recovery** cover the graph saves file together with Core's database; doctor
   and the dashboard show the executor, the graph position and the graph saves' health.

## Non-goals

- New recipe behaviour. M5 reproduces M4's delivery recipe and M4b's stack-review recipe
  exactly, with M4S's and M4R's additions (exfil scans, hook guard, hooks, stall restarts,
  caps) as they run today; anything visible to the operator (questions, Telegram texts, PRs,
  artifacts) is unchanged. Parity is the acceptance criterion.
- LangGraph Agent Server, `langgraph-api`, `langgraph-cli`'s dev server, LangSmith, Studio,
  LangChain chat models or tools. Elastic-licensed and hosted components are excluded.
- Parallel steps, subgraphs, map-reduce fan-out (for example reviewing stack PRs in
  parallel), LLM calls inside nodes. One open step per workflow stays (M4 §1.4).
- Migrating a running workflow from Python to LangGraph. The reverse is only an operator
  repair command (§7.4).
- Pruning graph saves (never delete anything; §9.4).
- Changing the default executor to LangGraph. M5 ships `python` as the default (E10).
- (rev. 2026-10-06) A heartbeat rule for graphs (E31), a new question kind, a new Telegram
  message, a new orchestrator tool (S7).

## Binding inputs

| # | rule | source |
|---|---|---|
| B1 | `langgraph` and its SQLite checkpointer inside the existing daemon; library execution and our API, no Agent Server | roadmap M5, licensing note |
| B2 | Delivery and stack-review graphs from the M4 phase contracts | roadmap M5 |
| B3 | Graph state: workflow version, task/step ids, output references, waiting-question references; Core authoritative for lifecycle and permissions | roadmap M5 |
| B4 | Nodes request Core operations and await recorded outcomes; no native worker session inside a long-running node | roadmap M5 |
| B5 | Operation identities persisted before dispatch; replayed nodes reuse runs and publication receipts | roadmap M5, M4 §18 |
| B6 | Interrupts bridged to durable questions; an accepted answer schedules resumption and never bypasses Core checks | roadmap M5 |
| B7 | Executor and workflow version assigned at admission; Python workflows finish under Python; new workflows use LangGraph after acceptance checks pass | roadmap M5 |
| B8 | Checkpoints (graph saves) in a separate SQLite file, included in backup and recovery | roadmap M5 |
| B9 | E2E proves a restart after dispatch or publication but before the save causes no duplicate effects | roadmap "Interfaces, verification, and defaults" |
| B10 | MIT library only; Elastic-licensed `langgraph-api` excluded | roadmap licensing note |
| B11 | Never delete anything; additive migrations; fakes only at external boundaries; E2E first with deterministic artifacts; no live services in tests | standing (AGENTS.md, memory) |
| B12 | Telegram carries only what needs the operator plus "PR opened" / "review ready" | M4 D15, M4b B7 |
| B13 | (rev. 2026-10-06) M4S's rulings (exfil scans, `daemon_git`, the git-config guard, the orchestrator's fresh sessions) and M4R's (heartbeat, restart checkpoint, caps, hook guard and hook phases) hold unchanged under LangGraph | M4S, M4R designs |

## The design in one picture

```text
                    Core (SQLite: switchboard.db)  ── authoritative ──────────────────────┐
  admission ─► workflows.executor = python | langgraph, executor_version = deliver/1     │
                                                                                          │
  kick(wf) ◄── run_idle / run_stopped / answer accepted / queue pump / startup recovery   │
     │          (M4R: stall restarts, cap stops, hook failures also kick)                 │
     ▼                                                                                    │
  DeliveryEngine.advance(wf)                                                              │
     ├── executor python    ─► PythonExecutor: _wf_lock + M4's _advance, unchanged        │
     └── executor langgraph ─► LangGraphExecutor (invocation lock per thread, X1)         │
                                  │ compiled graph (thread = wf id)                       │
             route(): load_view ──┘      ▲ a save after every node (durability sync)      │
             + decide_for (Core rows)    │  graph-saves.sqlite (separate file)            │
                                  ▼      │                                                │
   ┌───────────────── deliver/1 graph (nodes = recipe phases) ──────────────────┐        │
   │ plan ─► plan_gate ─► build ─► freeze ─► validate ─► review ─► publish ─► finish      │
   │   ▲         │          ▲        │          │           │                   │        │
   │   └─────────┘          └────────┴──────────┴───────────┘ (corrections, cap) │        │
   │ acting node: workflow_lock(wf) { decide_for(view) → perform(view, action) }│────────┘
   │ await_outcome: interrupt({wait or hold key, step, run, question}) ◄─ kick   │
   │ failure: RaiseFailure     close: TaskClosed (X4)     terminal → END (X3)    │
   └─────────────────────────────────────────────────────────────────────────────┘
   review_stack/1 graph: stack_gate ─► review_pr (×N) ─► review_combined ─► finish
```

---

## 1. The executor seam (design question 1)

### 1.1 Decision

| option | verdict |
|---|---|
| **A. One engine, pluggable executors.** `DeliveryEngine` stays the `WorkflowGuard` and keeps answers, failure questions, `apply_plan_tx`, recovery, M4R's stall, cap and hook handling and every performer. Only the body of `advance` moves behind a `WorkflowExecutor` chosen per workflow by `workflows.executor`. `PythonExecutor` is M4's `_advance` under `_wf_lock`, unchanged (rev. 2026-10-06); `LangGraphExecutor` runs the graph. Graph nodes call `engine.decide_for(view)` and `engine.perform(view, action)`: the same `decide`, the same `AgentSteps.start/read/raise_gate`, the same `FreezeStep`/`ValidateStep`/`PublishStep`, the same M4b kind routing (`_perform_kind`). | **Chosen (E1).** No phase logic is duplicated; both executors produce identical Core rows by construction; a bug fix in a performer fixes both. |
| B. A separate `GraphEngine` with its own guard | Rejected: `RunManager` has one `workflow_guard`; a second guard needs a dispatcher that is option A with more code. |
| C. Graph nodes re-implement each phase by calling `agent_steps`/`core_steps` directly | Rejected: duplicates `_perform`'s dispatch, M4b's kind routing, `Conflict` handling and `_fail_unexpected`; two copies drift. |

### 1.2 Interfaces (all fenced `# M5 Task <n>` in existing files) (rev. 2026-10-06)

- `workflow/executors.py` (new):
  - `class WorkflowExecutor(Protocol)`: `name: str`; `async def run(self, engine, wf_id) -> None`;
    `async def start(self) -> None`; `async def stop(self) -> None`;
    `def describe(self, engine, wf) -> dict`.
  - `EXECUTORS = {"python": "switchboard.workflow.executors:PythonExecutor", "langgraph": "switchboard.workflow.graph.executor:LangGraphExecutor"}`
    resolved lazily (like M4's `STEP_RUNNERS` and M4b's `kinds.kind_for`), so a daemon whose
    LangGraph import fails still runs every Python workflow.
  - `class ExecutorNotBuilt(RuntimeError)`; `class ExecutorUnavailable(RuntimeError)`
    (acceptance failed, the graph saves store is not open, or it failed at run time).
  - `class PythonExecutor`: `run` = `async with engine._wf_lock(wf_id): await engine._advance(wf_id)`.
    `_advance` (`engine.py:686`) is not moved or edited: every M4/M4L/M4b/M4S/M4R test and
    artifact is unchanged by construction.
  - `@dataclass(frozen=True) class ExecutorChoice: executor: str; version: str | None; reason: str`.
  - `def choose_for_admission(engine, kind: str) -> ExecutorChoice` (§7.2).
- `DeliveryEngine` (`workflow/engine.py:443`) gains, fenced:
  - `decide_for(view) -> Action`: the public name of `_decide` (`:744`), which answers a
    terminal workflow and a closed task before `kinds.kind_for` (X5).
  - `async perform(view, action)`: the public name of `_perform` (`:783`).
  - `async fail_unexpected(wf_id, action, exc)`: the public name of `_fail_unexpected` (`:1139`).
  - `fingerprint(view) -> tuple`: `_fingerprint(view, self._live_workspaces(view))` (`:418`, `:740`).
  - `workflow_lock(wf_id)`: the public name of the re-entrant `_wf_lock` (`:637`).
  - `executor_for(wf) -> WorkflowExecutor` (raises `ExecutorNotBuilt`/`ExecutorUnavailable`).
  - `executor_status: dict[str, Acceptance]` (filled by `start_executors`, §7.5) and
    `_executor_waits: set[str]` (workflows parked on an executor problem, re-kicked by the tick
    when their executor changes, §7.4).
  - `advance(wf_id)` (`:679`) becomes: read the workflow (a missing one takes the M4 path,
    which logs it); `python` → M4's body exactly (`_wf_lock` + `_advance`); `langgraph` →
    `executor_for(wf).run(self, wf_id)` **without** the workflow lock (X1); `_forget_lock` in
    `finally` either way. `ExecutorNotBuilt`, `ExecutorUnavailable` and `kinds.KindNotBuilt`
    set `self._waiting[wf_id]` to the reason and add the workflow to `_executor_waits` (never
    raise, never fail the step: the workflow is pinned and waits for the operator's repair,
    §7.4). Any other exception from a LangGraph `run` → `fail_unexpected(wf_id, Wait("executor"), exc)`
    (E29).
  - `waiting_reason(wf_id)` (`:2337`): for a LangGraph workflow in `_executor_waits`, that
    reason first; otherwise unchanged.
  - `_executors: dict[str, WorkflowExecutor]` built once; `stop()` (`:606`) also stops them
    (closing the graph saves store).
- `transitions.admit_tx` (`workflow/transitions.py:135`) gains, after M4b's `first_step` and
  `first_input`, `executor: str = "python"`, `executor_version: str | None = None`,
  `executor_reason: str = "default"`, set in the same compare-and-set that admits
  (`draft → active`); the `workflow.admitted` event gains `executor`, `executor_version`,
  `executor_reason`.
- `transitions.set_executor_tx(core, wf_id, *, to="python", by)`: the one-way repair (§7.4).
- `transitions.end_graph_thread_tx(core, wf_id, *, reason)`: X3.

### 1.3 Why this is enough to share Core operations

Every M4 action is already idempotent against Core rows (M4 §1.5: "every action first checks
for its own recorded result"), and every transition already happens inside one Core
transaction with its event. The executor only decides *when* `perform` is called. Both
executors call it with the action `decide_for` returns from the rows as they are at that
moment, under the workflow lock, so they cannot disagree about *what* to do. M5's tests pin
the remaining executor-specific part: when it is called, how often, and what happens after a
crash.

---

## 2. Graph design (design question 2)

### 2.1 Decision: phase nodes routed by Core rows

| option | verdict |
|---|---|
| **A. Row-routed phase graph.** One node per step kind of the recipe (`plan`, `plan_gate`, `build`, `freeze`, `validate`, `review`, `publish`) plus `await_outcome`, `failure`, `finish` and `close` (rev. 2026-10-06, X4). After every node a router reads Core (`load_view` + `decide_for`) and goes to the node of the step Core has open. The recipe's topology (from M4's `RECIPE`, `engine.py:221`) is the graph's declared edge set; a route outside it records a `graph.diverged` alarm and still follows Core. | **Chosen (E2).** Core decides; the graph shows and saves the recipe; parity with M4 holds by construction; a crash between a Core commit and a save cannot make the graph and Core disagree for longer than one route. |
| B. Graph-authoritative edges: nodes return an outcome ("approved", "corrections_required"), conditional edges pick the next phase, Core only validates | Rejected: two sources of truth. M4's transitions already insert the next step inside the transaction that closes the previous one (`close_and_next_tx`, `return_to_builder_tx` with the cap), so the graph would have to re-derive what Core already decided, and a replay after a crash between commit and save would have to reconcile them anyway. |
| C. One "advance" node that loops `decide`/`perform` | Rejected: a LangGraph wrapper around M4's loop with no phase-level saves, no phase position to show, and nothing for later graph work to build on. |

### 2.2 Node granularity (rev. 2026-10-06)

- **One Core action per node execution** (E3), **under the workflow lock** (X1). An acting
  node takes `engine.workflow_lock(wf_id)`, loads the view, asks `decide_for`, and acts only
  if the action belongs to it (its step kind, or `failure`/`finish`/`close`); otherwise it
  releases the lock and returns at once and the router moves on. LangGraph saves after every
  node (`durability="sync"`), so at most one Core action lies between two saves.
- **No progress (X2).** The node compares `engine.fingerprint(view)` before and after
  `perform`. Unchanged means the action met a busy workspace or a runner with work in flight:
  the executor's per-invocation `Progress.hold` is set and the router parks the thread at
  `await_outcome` with a `hold` key. A `Conflict` is swallowed once per mark (the router
  re-reads Core); a second `Conflict` on the same mark in one invocation goes to
  `fail_unexpected`, as in M4's `_advance`.
- **Agent steps** (`plan`, `build`, `review`; M4b `review_pr`, `review_combined`; an M4R
  `restart` step of any of these kinds): the node performs `StartAgentStep` (start or adopt
  the run, with M4R's cap check at start, the worktree hook guard and `before_run` hooks
  inside `start_step_run`), `ReadOutput` (read, accept or reject the output; follow-ups go
  through `RunManager.send`, which may meet M4R's reopen guard) or `StepRunEnded`. It never
  awaits the run: a running agent is a `Wait("agent working")`, which the router sends to
  `await_outcome`. **No node holds a worker session** (B4).
- **Gates** (`plan_gate`; M4b `stack_gate`): the node performs `RaiseGate` (one transaction:
  step running + question raised); the operator's wait is `await_outcome`.
- **Core steps** (`freeze`, `validate`, `publish`): the node performs `RunCoreStep`, which
  runs M4's `FreezeStep`/`ValidateStep`/`PublishStep` inline, as M4 does (bounded by M4's
  timeouts: git calls, validation command timeouts, three push and three PR attempts; M4S's
  exfil scans and M4R's `before_publish` hooks inside `PublishStep`). They are Core
  operations, not worker sessions; their own journals (candidates keyed by step,
  validation attempts, publication ops) make a replay safe (§4). Splitting publication into
  push and PR nodes was considered and rejected (E3): M4's journal already resumes at the
  right operation, and the split would change M4 code for no extra safety.
- **`failure`**: performs `RaiseFailure` (M4's handling of a closed `failed` step with no
  question).
- **`finish`**: performs `Finish` (M4: `_finish` → `finish_delivered`; M4b:
  `StackKind.finish`), then the router reaches `END` (a terminal `Wait`, X3).
- **`close`** (X4): performs `TaskClosed` (M4's carry-over: the task is done or cancelled but
  its workflow is still open) through `_close_workflow`.

### 2.3 Waits and interrupts (bridge to durable questions) (rev. 2026-10-06)

| option | verdict |
|---|---|
| **A. One interrupt node, `await_outcome`, for every wait** (agent working, capacity, a run's own question, a run failure question, a pending workflow question, including M4R's stall, cap and hook-config questions and M4S's exfil-scan question, and X2's `hold`). Its interrupt payload is ids only: `{"key", "reason", "step_id", "run_id", "question_id"}`. Core events (run idle/stopped, an accepted answer, the queue pump, recovery, M4R's stall and cap handlers) kick the engine; the executor resumes the graph **only when Core's wait key changed** (§5.3). | **Chosen (E4).** One mechanism; the durable record of every wait is Core's (the question row, the run row); the interrupt is only the graph's bookmark. |
| B. Interrupt only for operator questions; end the graph run (`END`) on other waits and start again from `START` on the next kick | Rejected: every agent turn would leave a finished graph run; the "where are we" position would be lost between kicks. |
| C. An interrupt per question kind with typed resume values carrying the answer | Rejected: the answer would travel through the graph; Core already applied it (`apply_plan_tx`) and the graph must not be a second channel for it (B6). |

The wait key of a `Wait` is `(reason, open step id, its state, its run id, the run's status,
the pending question id, the workflow status)`. The key of a `hold` (X2) is
`["hold", <hash of engine.fingerprint(view)>]`. Either changes exactly when Core recorded
something the graph must react to.

`await_outcome` re-runs from its start on resume, and LangGraph matches resume values to
`interrupt()` calls by index: in the re-run, its `interrupt()` returns the resume value
instead of pausing. So a kick whose Core change still leaves the workflow waiting costs one
extra node execution and save (the router sends it back to a fresh `await_outcome`, which
pauses). This is pinned by the contract test and accepted.

**Resumption** (design question 5): an answer goes through the existing path only
(`POST /api/questions/{id}/answer`, Telegram callbacks, both through
`RunManager.answer` → `WorkflowGuard.answer` = `DeliveryEngine.answer`, `engine.py:1374`):
Core validates it (`questions.validate`: kind, actions, plan, by-user only, stale plan
versions are 409), records it and applies its plan in one transaction (`answer_tx` +
`apply_plan_tx`), then `kick(wf)`. The executor sees a changed wait key and resumes the
interrupt with `Command(resume={"cause": "kick"})`. The resume value carries no answer and no
authority: `await_outcome` returns, the router re-reads Core, and the next node does what
Core's rows say. A refused answer (409, 422, the orchestrator's `answer_question`) changes no
row, so the wait key is unchanged and the graph is not resumed. A forged resume (a test
calling the executor with any payload) also only re-reads Core.

### 2.4 State schema

```python
class GraphState(TypedDict, total=False):
    workflow_id: str            # the thread's workflow (thread id = wf id, §3.3)
    task_id: str
    kind: str                   # "deliver" | "review_stack"
    recipe_version: int         # workflows.version (M4: 1)
    graph: str                  # "deliver/1" | "review_stack/1" (workflows.executor_version)
    step_id: str | None         # the step the last node acted on (or the open one)
    step_kind: str | None
    run_id: str | None
    candidate_id: str | None
    outputs: dict[str, str]     # latest accepted output id per kind: plan, build_report,
                                #   verdict, stack_verdict; plus "approved_plan"
    question_id: str | None     # the pending workflow question while waiting
    last_node: str              # for the divergence check (§2.6)
    last_action: str | None     # "StartAgentStep:st_…" (display only)
```

Every value is a string, an int, a bool, `None`, or a dict/list of those; a guard
(`state.check_primitive`) refuses anything else before a node returns (a bug, not data).
Nothing in the state is ever read to decide an action: nodes and the router read Core.
(rev. 2026-10-06) X2's marks and the `Conflict` mark live in the executor's per-invocation
memory, not in the state.

### 2.5 The two graphs (rev. 2026-10-06)

**`deliver/1`** (`DELIVER_V1`), edges declared from M4's `RECIPE` (`workflow/engine.py:221`):

| from | to (declared) |
|---|---|
| `plan` | `plan_gate` |
| `plan_gate` | `build`, `plan` (request changes) |
| `build` | `freeze` |
| `freeze` | `validate`, `build` (fix-up) |
| `validate` | `review`, `build` (correction or cap) |
| `review` | `publish`, `build` (correction or cap) |
| `publish` | `finish`, `build` (rebuild) |
| every phase node | itself (the next action of the same step, an M4R `restart` step), `await_outcome`, `failure`, `finish`, `close`, `END` |
| `await_outcome`, `START` | any node (an answer can open any step: `retry_step`, `return_to_builder`, `publish_anyway`, `restore_hooks`, `extend_budget`, …) |
| `finish`, `close`, `failure` | `END` (a terminal workflow), or onward per Core |

Transitions not in `RECIPE` (a rebuild, `publish_anyway`, `retry_step`, `retry_validation`,
the stale-verdict path back to `validate`, the agent-config gate after `validate`, M4R's
restart after a stall or a cap, M4S's exfil-scan return to the builder) all come through
answers or handlers outside the graph, so they leave from `await_outcome`, which is allowed.

**`review_stack/1`** (`STACK_V1`), from M4b's `StackKind` recipe (`workflow/stack/kind.py:75`):
`stack_gate → review_pr`; `review_pr → review_pr, review_combined, finish`;
`review_combined → finish`; plus the same `await_outcome`/`failure`/`finish`/`close`/`START`
rows. Admission may open at `stack_gate` or at `review_pr` (`workflow/stack/intake.py:477`),
and `START` → any node is allowed. Stack PRs are reviewed one at a time as in M4b (U7);
fan-out is a non-goal (E17).

Both graphs come from one builder (`graph/build.py`) and a `GraphSpec` table
(`graph/spec.py`), so a recipe change is a new spec version, never an edit of a shipped one
(§7.3).

### 2.6 Divergence alarm

The router knows the previous node (`state.last_node`). If Core's open step maps to a node
the spec does not declare from there, the router records `graph.diverged` (`from`, `to`,
`step_id`, the action) on the workflow, increments `graph_threads.diverged`, and **still
follows Core**. Divergence is a parity bug: the doctor reports it, the dashboard shows it,
every M5 E2E artifact asserts `diverged == 0`. It is never an operator question (E20).

---

## 3. The graph saves store (design question 3) (rev. 2026-10-06: was "Checkpointer")

### 3.1 Decision

| option | verdict |
|---|---|
| **A. The official `AsyncSqliteSaver` (`langgraph-checkpoint-sqlite`) on its own file, `<state dir>/graph-saves.sqlite`, one `aiosqlite` connection for the daemon, opened by acceptance in the lifespan, WAL, 0600 in the 0700 state dir** | **Chosen (E5).** The roadmap names it; a separate file keeps Core's database and its single writer untouched; the async API matches the daemon. |
| B. The sync `SqliteSaver` called through threads | Rejected: the graph runs under `ainvoke` on the event loop; a sync saver in a thread pool adds a second concurrency model. |
| C. A custom saver writing into Core's database | Rejected: the roadmap requires a separate file; Core's "one writer, one transaction per change" rule would mix with LangGraph's own writes. |
| D. `InMemorySaver` | Rejected: no durability. |

### 3.2 Concurrency with Core (rev. 2026-10-06)

- **Two files, two connections.** Core's `switchboard.db` keeps its single `sqlite3`
  connection, used only on the event-loop thread (M4 rule). The saver uses its own
  `aiosqlite` connection (its own thread) on its own file. A Core `BEGIN IMMEDIATE` never
  waits on a save and vice versa.
- **Each node is its own asyncio task** (LangGraph 1.0.10, Python ≥ 3.11), on the loop
  thread. Hence X1: the acting node takes the workflow lock itself.
- **Order within a node: Core first, the save second.** A node's Core transaction commits
  inside the node; LangGraph writes the save after the node returns (`durability="sync"`:
  the save is durable before the next node starts). So the save is never ahead of Core. A
  crash between the two leaves Core ahead; the replay is §4.
- **One invocation per thread at a time.** `LangGraphExecutor` holds a per-workflow
  invocation lock around `aget_state` → `ainvoke` → the position record (LangGraph does not
  serialise two `ainvoke` calls on one thread; the contract test shows it). A kick spawned
  inside a node waits on that lock. Different workflows' invocations interleave on the loop
  and share the saver connection, which serialises its writes.
- **Every node and the router are `async def`.** LangGraph runs synchronous nodes in a thread
  pool; ours would then touch `core.conn` from a thread, which M4 forbids. A test enforces it
  (E23).
- **No LangGraph `RetryPolicy`**, no parallel branches, no `Send`, no subgraphs (E23).
- **Serializer (S1)**: `strict_serde()` returns a `JsonPlusSerializer` subclass
  (`pickle_fallback=False, allowed_json_modules=None, allowed_msgpack_modules=None`) whose
  `loads_typed` refuses every type tag except `null`, `bytes`, `bytearray` and `msgpack`
  (the saver writes only those; a `json` row would revive `{"lc": …}` objects through
  langchain-core's reviver and can only be tampering). `LANGGRAPH_STRICT_MSGPACK=true` is set
  in the daemon's environment before the import. The file is daemon-owned under the 0700 state
  dir (S5), so a worker cannot write it; the strict serializer is defence in depth against the
  library's known deserialisation risk. Every load goes through the injected serializer; the
  contract test checks that `AsyncSqliteSaver` builds no other `JsonPlusSerializer` for
  metadata.

### 3.3 Threads (rev. 2026-10-06)

- `thread_id` = the workflow id (`wf_…`). One thread per workflow, `checkpoint_ns = ""`.
- `graph_threads` (Core table, §8) maps `workflow_id → thread_id, graph, generation,
  position, counters`. Only if a thread's save cannot be read (a deserialisation error, a
  refused type tag, a corrupt row) does the executor start **generation 2** with
  `thread_id = wf_…:g2` (event `graph.thread_reset` with the error); the old thread's rows stay
  (E6). A missing save (a new file, a restored older file) is not a reset: the graph starts at
  `START` and the router reads Core. A store that cannot be opened or written at all (a
  corrupt file, disk errors) is an executor problem (`ExecutorUnavailable`, E29), never a reset.
- The position is `{"node", "next", "interrupt", "save_id", "step_id", "at"}`; `node` is
  `"__end__"` once the thread ended (in-graph, or recorded by Core for a terminal workflow, X3).

---

## 4. Idempotency and replay (design question 4)

### 4.1 Decision: saves are never authoritative; M4's operation identities are reused, not duplicated

| option | verdict |
|---|---|
| **A. Rely on M4's identities, persisted before dispatch, and prove them under LangGraph replay at every dangerous point** | **Chosen (E7).** Each M4 action already writes its identity in a committed transaction before its external effect and checks it first on every call; a graph replay is "call the action again". |
| B. An M5 `graph_dispatches` journal keyed by (thread, save, node) | Rejected: a second record of the same intent that would itself need reconciliation against M4's rows; more ways to disagree, no extra safety. |

### 4.2 The identity table (what a replayed node finds) (rev. 2026-10-06)

| action (node) | identity persisted before dispatch | replay finds and reuses |
|---|---|---|
| `StartAgentStep` (plan, build, review, review_pr, review_combined; M4R `restart` steps) | the step row (inserted by the previous transition, or by M4R's stall handler); the run row with `runs.step_id`, created by `RunManager.start_step_or_wait` (`core/runs.py:793`) before the runtime session starts | `AgentSteps.start` adopts a run carrying the step id (`workflow/agent_steps.py`, M4 failure mode "adopts a run started before a crash"); `RunManager.recover` resumed the session at startup |
| `ReadOutput` | the step's state and its `step_outputs` rows | a closed step → `decide_for` no longer returns `ReadOutput` → the node does nothing |
| `RaiseGate` | `cas_step_tx(pending → running)` and the question in one transaction; one pending question per workflow (unique index) | the pending question → `Wait` |
| `RunCoreStep(freeze)` | `candidates.step_id UNIQUE` | the candidate of the step |
| `RunCoreStep(validate)` | `validations(candidate_id, attempt)` unique | an interrupted attempt → a fresh attempt (M4 §5.5); a finished one → the next step is open |
| `RunCoreStep(publish)` | `publication_ops.op_key` unique (`push:<slug>:<branch>:<sha>`, `pr:<slug>:<branch>:<base>`), inserted `pending`, set `attempted` in a committed transaction before the call; M4S's exfil-scan question and M4R's `before_publish` hooks run before any op is journaled | `succeeded` → reused; `attempted`/`uncertain` → reconcile first (`ls-remote`, `gh pr list --head`), never a blind retry; exactly one PR per branch and base; a replay before the push op re-runs the scans and the hooks (R12) |
| `Finish` (deliver) | `deliver_tx` (CAS, the "PR opened" notice row in the same transaction) | `finish_delivered` (`engine.py:1277`) is idempotent: closes the task once, posts the recorded notice once, `on_delivered` once (guarded by `intake.delivered`); the `delivered` event hooks fire at the transition only |
| `Finish` (review_stack) | M4b `StackKind.finish` (`workflow/stack/kind.py:194`): the freshness read, then one transaction that sets `completed` and records the "review ready" notice as a `core_to_user` message row (there is no `mark_notified_tx`; `stack_snapshots.notified_at` is unused) | M4b's recovery (`StackKind.recover`, `:262`) finishes a half-finished completion once |
| `TaskClosed` (`close`, X4) | the task's status; `_close_workflow` is idempotent (recovery replays it) | a cancelled workflow → `Wait("cancelled")` → `END` |
| `RaiseFailure` | one pending question per workflow | `Wait` |
| `await_outcome` | nothing (no side effect before `interrupt`) | — |
| M4L write-back | M4L's outbox ops derived from rows, unique `op_key` | the outbox pump, independent of the executor |

### 4.3 The dangerous points (each an E2E crash point, §11.2) (rev. 2026-10-06)

| point | Core state at the crash | save | after restart |
|---|---|---|---|
| R1 agent run dispatched, step not yet `running` | run row with `step_id`, session started | before the node | `RunManager.recover` resumes the run; the node replays; `start` adopts the run; one run |
| R2 output accepted, next step inserted | step `succeeded`, run `done`, next step `pending` | before the node | the node replays: `decide_for` says the next step → no-op; the router goes on; one output |
| R3 candidate frozen | candidate row | before the node | replay finds the step closed; one candidate |
| R4 push dispatched, no receipt | push op `attempted`; the remote branch updated | before the node | `PublishStep` reconciles with `ls-remote`, adopts; one push |
| R5 push receipt, PR not started | push op `succeeded`, no PR op | before the node | replay: push reused, PR created; one push, one PR |
| R6 `gh pr create` executed, no receipt | PR op `attempted`; the PR exists on GitHub | before the node | reconcile lists, adopts our PR at our SHA; one PR |
| R7 PR receipt and `deliver_tx` committed | workflow `delivered`, notice row | before the node | `recover()` spawns `finish_delivered` (task closed once, notice once) and records the thread ended (X3); the pending `publish` node is never replayed for effects; one PR |
| R8 an answer applied | question answered, next step `pending` | at `await_outcome` (interrupted) | recovery kicks; the wait key changed; resume; one next run |
| R9 a crash while the saver stores a node's pending writes (`aput_writes`) | Core committed (a candidate) | the node's writes lost; SQLite rolls back the partial write | the node replays and finds its candidate; as R3 |
| R10 saves file lost or older than Core | any | missing or older | the graph starts at `START` or replays from the older save; every node is a no-op until the open step; no duplicate effect |
| R11 saves newer than Core (an older Core backup restored with a newer saves file) | older | newer | the router re-reads Core and goes where Core is; one `graph.diverged` may be recorded; effects already on GitHub are adopted by reconciliation (op keys) |
| R12 (new) the exfil scans and the `before_publish` hooks passed, no push op yet | step `running`, a `hook_runs` row | before the node | the replayed node scans again and runs the hooks again (at-least-once, as M4's recovery does under Python), then pushes once; one push, one PR |

---

## 5. Resumption and kicks (design question 5)

### 5.1 What kicks a workflow (unchanged from M4, with M4R's additions)

`run_idle` / `run_stopped` / `task_start_failed` (the engine's `RunManager` listener,
`engine.py:2399`), an accepted answer (`DeliveryEngine.answer`), the queue pump
(`start_waiting_step`), startup recovery (`DeliveryEngine.recover`, kick-only), a busy
workspace's delayed retry (`_busy_wait`), M4R's cap stop (`_cap_running`), the end of an
inline Core step (the same invocation). (rev. 2026-10-06) M5 adds one trigger: the tick
re-kicks a workflow parked on an executor problem once its executor changed (§7.4).

### 5.2 `LangGraphExecutor.run(engine, wf_id)` (rev. 2026-10-06)

```text
(advance, before loading the executor)
if wf is terminal: end_graph_thread(wf) if not ended; return            # X3, no invocation
async with invocation lock of wf:                          # never the workflow lock (X1)
  wf      = Core row; spec, graph = compiled graph of wf.executor_version
                                                           #   missing → ExecutorNotBuilt; store closed → ExecutorUnavailable
  thread  = graph_threads row (created on first run, in a Core transaction)
  snap    = await graph.aget_state(config(thread))         # unreadable save → generation + 1
                                                           # store error → ExecutorUnavailable (E29)
  view    = load_view(core, wf_id); action = engine.decide_for(view)   # KindNotBuilt → wait reason
  key     = wait_key(view, action) if action is Wait else ["hold", hash(engine.fingerprint(view))]
  if snap.interrupts:                                      # parked at await_outcome
      if key == snap.interrupts[0].value["key"]:
          return                                           # nothing changed: no resume, no save
      input = Command(resume={"cause": "kick"})
  elif snap.next:                                          # a node was pending at a crash
      input = None                                         # replay it
  else:                                                    # new thread, or ended and reopened by Core
      input = initial_state(view)                          # START → router → Core
  progress[wf] = Progress()                                # X2: hold, conflicted (memory only)
  await graph.ainvoke(input, config, durability="sync", recursion_limit = 2 × 25)
  record the position (node, next, interrupt payload, save id) into graph_threads
  set or clear engine._waiting[wf] from the final decide (as _advance does)
```

`GraphRecursionError` (more than 50 node executions in one run) is logged as M4's "did not
settle" and the next kick continues from the save. Any other exception escaping a node is a
bug: acting nodes catch `Conflict` (X2) and every other `Exception`
(`engine.fail_unexpected`, which raises the failure question), so only `BaseException`
(cancellation at shutdown, a simulated crash in tests) leaves a node unfinished, which is
exactly the replay case. An exception that still escapes `ainvoke` (a store error, a library
bug) is caught by `advance` (E29).

### 5.3 Same-wait kicks and capacity waits (rev. 2026-10-06)

A workflow waiting for capacity is kicked every queue tick (10 s, `app.py:389`
`tick_forever` → `manager.pump_queue` → `start_waiting_step`). Under LangGraph each resume
writes saves, so (E8):

- the executor returns without resuming when the wait key is unchanged;
- M4's final product already made `start_waiting_step` (`engine.py:1614`) ask
  `_still_waiting` (`:1652`) first: with no pickable account of the step's persona runtime
  (builder accounts excluded for a review) or no global slot, it returns the `StartWaiting`
  (`core/runs.py:210`) without touching the step, claiming a workspace, writing an event or
  calling `advance`. This holds for both executors; M5 adds nothing here (E33). When a start
  may succeed, the step moves `waiting_capacity → pending` and `advance` runs, so the wait key
  changes and the graph resumes once, as expected.

### 5.4 M4R's heartbeat, stalls and caps under LangGraph (new, rev. 2026-10-06)

- The heartbeat (`core/heartbeat.py`) judges runs in `starting`/`running` only. A graph
  parked at `await_outcome`, a workflow waiting on an executor problem and a node running an
  inline Core step are not runs: none is ever a stall (E31). Inline Core steps are bounded by
  their own timeouts, as under Python.
- A stall (`handle_stall`, `engine.py:1792`) is handled outside the graph under the workflow
  lock: the first stall closes the step `failed` and opens a `restart` step of the same kind
  from the restart checkpoint; a later one raises the stall question. The engine kicks; the
  graph resumes from `await_outcome` and the router reaches the restart step's node. No
  divergence: `await_outcome` → any node is declared.
- A cap reached at a step start (`_cap_at_start`, `:2186`) raises the cap question inside the
  `StartAgentStep` node; one reached mid-run (`_cap_running`, `:2120`) is handled outside the
  graph and kicks. `extend_budget` and the other answers go through `DeliveryEngine.answer`.
- Event hooks (`HookLifecycle.fire_event`) and the event hook pool are unchanged; the pool's
  workers are created in the lifespan, not in a node.

---

## 6. Dependencies (design question 7)

### 6.1 Pins and licences (rev. 2026-10-06)

| distribution | pin | licence (package metadata) | why |
|---|---|---|---|
| `langgraph` | `==1.0.10` | MIT (`License-Expression: MIT`, read from the 1.0.10 wheel) | `StateGraph`, `interrupt`, `Command`, `durability` |
| `langgraph-checkpoint` | `==4.0.1` | MIT (read from the 4.0.1 wheel) | serializer and base saver; pinned explicitly because it owns the save format and the strict msgpack allowlist |
| `langgraph-checkpoint-sqlite` | `==` the newest 3.x release whose metadata accepts `langgraph-checkpoint==4.0.1`, recorded by plan Task 1 (expected `3.0.x`) | MIT (checked by the licence guard) | `AsyncSqliteSaver` |
| `langchain-core` | floor `>=1.2.5` (resolved exactly by `uv.lock`; 1.2.17 is in the local cache) | MIT | transitive; the floor keeps CVE-2025-68664 (serialization injection) out of any re-lock (S1); `deps.installed_problems` checks it |

(rev. 2026-10-06) `langgraph-checkpoint-sqlite` is **not** in the local uv cache (the cache
has `langgraph` 1.0.10, `langgraph-checkpoint` 4.0.1, `langchain-core` 1.2.17, `langsmith`
0.7.11, `aiosqlite` 0.22.1, `ormsgpack` 1.12.2, `langgraph-sdk` 0.3.9, `langgraph-prebuilt`
1.0.8), so plan Task 1 needs the network once to resolve and lock it. `pyproject.toml` pins
every dependency with `==` and `requires-python = ">=3.13,<3.14"`; `packaging` moves from a
dev-only to a runtime dependency (the licence guard evaluates environment markers with it).

Transitive (resolved into `uv.lock`, each checked by the licence guard against an allowlist of
MIT, BSD-2/3-Clause, Apache-2.0, ISC, PSF-2.0 and MPL-2.0, dual licences accepted when one
side is allowed; distributions behind an environment marker that does not hold on this
platform are skipped): `langchain-core`, `langsmith`, `langgraph-prebuilt`, `langgraph-sdk`,
`xxhash`, `ormsgpack`, `orjson`, `aiosqlite`, `sqlite-vec`, `tenacity`, `jsonpatch`,
`jsonpointer`, `packaging`, `requests`, `requests-toolbelt`, `zstandard`, `uuid-utils`,
`typing-extensions` (several are already present through `httpx`/`pydantic`). The guard is
run against today's lock first; an existing package with a licence expression the allowlist
does not name is added to the allowlist with a comment, never excluded silently.

**Forbidden distributions** (the guard fails if any is installed in the daemon's
environment): `langgraph-api`, `langgraph-runtime-inmem`, any `langgraph-runtime-*`,
`langgraph-cli`, `langgraph-storage`. Their licence (Elastic-2.0 for `langgraph-api`) or
purpose (a server) is out of scope (B10).

### 6.2 Footprint and safety (rev. 2026-10-06)

- Switchboard imports only `langgraph.graph`, `langgraph.types`, `langgraph.errors`,
  `langgraph.checkpoint.serde.jsonplus` and `langgraph.checkpoint.sqlite.aio`, all inside
  `workflow/graph/`, all lazily (a daemon whose import fails keeps running Python
  workflows). An AST test refuses `langchain`, `langchain_*` provider packages, `langsmith`
  and `langgraph_sdk` imports anywhere in `switchboard/`, and `pickle`, `marshal`, `shelve`
  (S2).
- **No telemetry**: the daemon sets `LANGSMITH_TRACING=false`, `LANGCHAIN_TRACING_V2=false`
  in its own environment before the first LangGraph import; acceptance fails if
  `LANGSMITH_API_KEY`, `LANGCHAIN_API_KEY`, `LANGSMITH_ENDPOINT` or `LANGCHAIN_ENDPOINT` is
  set (the fix line says to remove them from `/etc/switchboard/env`). The M5 E2E harness
  installs a socket guard that fails the test on any non-loopback connection.
- `sqlite-vec` is a native extension used by the library's vector store; Switchboard never
  loads it (no `SqliteStore`).
- **M4S and M4R surfaces (S7)**: no git call, no subprocess, no orchestrator wake, tool or
  text, no Telegram message, no question kind, no hook phase.

### 6.3 Install and deploy impact

- Online (unchanged path): `uv sync --frozen --no-dev` pulls the new wheels; about 15 new
  distributions, all with wheels for Linux x86_64/aarch64 and macOS arm64 on CPython 3.13.
- **Offline**: on a connected machine of the host's OS and architecture,
  `uv export --frozen --no-dev --no-emit-project -o requirements.lock` and
  `python3.13 -m pip download -r requirements.lock --only-binary=:all: -d wheelhouse`
  (add `--platform manylinux_2_28_x86_64 --python-version 3.13` when the machine differs);
  copy `wheelhouse/` and the lock; on the host
  `uv venv --python /opt/switchboard/python/... && uv pip sync --offline --no-index --find-links wheelhouse requirements.lock`,
  then `uv pip install --offline --no-index --no-deps .` for the project itself. The deploy
  README carries the exact commands; the doctor's `langgraph` line confirms the pins.
- Upgrade order: back up (§9), upgrade the code and environment, restart. The migration
  (§8) is additive; the executor default stays `python`, so nothing changes for the operator
  until they choose `delivery.executor: langgraph`.

---

## 7. Acceptance checks and rollout (design question 6)

### 7.1 Setting (rev. 2026-10-06)

`delivery.executor: python | langgraph` (default **`python`**, E10) and
`delivery.graph_saves: <absolute path> | null` (default `<state dir>/graph-saves.sqlite`;
when set it must resolve under the state dir, S5).

### 7.2 Admission (rev. 2026-10-06)

`choose_for_admission(engine, kind)` at `draft → active`, computed on the loop before the
admitting transaction, in every choke point:

- deliveries: `intake.start_delivery` (`workflow/intake.py:756`, whose `transitions.admit`
  at `:812` is the compare-and-set). It is called by the dashboard and CLI start, by M4L's
  Linear auto-start (`linear/intake.py:878`), by the orchestrator
  (`orchestrator/tools.py:1213`) and by `POST /api/tasks/{id}/start`
  (`web/workflow_api.py:631`). `admit_delivery` (`:681`) only creates the draft and is not
  edited.
- stack reviews: `_admit_snapshot_tx` (`workflow/stack/intake.py:477`, its `admit_tx` at
  `:500`) gains the three keywords; its three async callers compute the choice:
  `create_stack_review` (`:555`, with `start=True`), `start_stack_review` (`:663`) and
  `rerun_stack_review` (`:725`).

The rule:

1. `delivery.executor == "python"` → `ExecutorChoice("python", None, "setting")`.
2. `langgraph` and the startup acceptance passed and `GRAPHS` has a current graph for the
   kind → `ExecutorChoice("langgraph", "deliver/1" | "review_stack/1", "setting")`.
3. `langgraph` but acceptance failed (or the kind has no graph) →
   `ExecutorChoice("python", None, "langgraph unavailable: <first failed check>")`; the
   delivery is admitted under Python (both executors run the same recipe, so this is not a
   substitution of anything the operator asked of the work), and the reason is on the
   `workflow.admitted` event, the dashboard and the doctor (E10).

The choice is written by `admit_tx` in the admitting compare-and-set. A draft created before
the setting changed takes the setting in force when it is admitted ("at admission", B7).

### 7.3 Pinning across upgrades

- `workflows.executor` and `workflows.executor_version` never change after admission
  (except §7.4). Python workflows have no graph thread and are never touched by
  `LangGraphExecutor`.
- `GRAPHS` keeps every shipped graph version (`deliver/1`, `review_stack/1`, later `/2`…);
  a change to a recipe ships a new version used only by new admissions. A workflow pinned to
  a version the daemon does not have waits with "graph deliver/2 is not in this daemon"
  (`ExecutorNotBuilt`), never runs on another version.
- Save format: `langgraph-checkpoint` is pinned exactly; upgrading it is a planned change with
  its own parity run (§12).

### 7.4 Repair: one-way back to Python (rev. 2026-10-06)

`switchboard workflow executor <wf_id> python --config <dir>` (and nothing else) sets a
LangGraph workflow to Python with `set_executor_tx` (CAS `executor = 'langgraph'` → `python`,
`executor_version = NULL`, event `workflow.executor_changed` with `by: operator`), for a
daemon whose LangGraph executor is unavailable (a broken install, a corrupt saves file).
It is safe because graph state is never authoritative: the Python executor decides from the
same rows. The graph thread is kept. Python → LangGraph is refused (E12).

The command opens Core with `store.connect`, which writes (the migration check, WAL files), so
it **runs only as the state dir's owner** and exits 2 otherwise with
"run it as the daemon user: sudo -u <user> switchboard workflow executor …" (S4, E26). The
daemon picks the change up within one tick (10 s): `tick_forever` calls
`engine.rekick_executor_waits()`, which kicks each workflow in `_executor_waits` whose
`workflows.executor` is no longer the one it waited on (a bounded set, one Core read each,
E27).

### 7.5 Startup acceptance (E11, E25) (rev. 2026-10-06)

Run in the lifespan (`app.py:431`) after `manager.heartbeat.resume_from_snapshots(...)` and
before `engine.recover()`, **only when needed**: `delivery.executor == "langgraph"`, or at
least one non-terminal workflow is pinned to `langgraph`. Otherwise the status is "not
started (the setting is python and no workflow is pinned to langgraph)" and no LangGraph code
is imported. Bounded to 10 s, results kept in memory and recorded as one
`executor.acceptance` event (subject `daemon`). It receives the app's `env` mapping
(`app.py:124`); `force_tracing_off` still writes `os.environ`, because langsmith reads it.

| check | passes when |
|---|---|
| `import` | `langgraph`, `langgraph.checkpoint.sqlite.aio` import |
| `pins` | installed versions equal `deps.PINS`; `langchain-core` ≥ the floor |
| `licences` | the three direct distributions say MIT; no forbidden distribution installed |
| `tracing` | tracing variables false; no LangSmith/LangChain key or endpoint set |
| `graph saves` | the path is under the state dir; the parent is daemon-owned and not group- or world-writable; the file opens; `setup()` succeeds; `PRAGMA quick_check` is `ok`; mode 0600; owner the daemon user; WAL |
| `self-test` | an in-memory probe graph (aiosqlite `:memory:`, the strict serializer) interrupts, reports `interrupts` in `aget_state`, resumes with `Command(resume=…)`, re-runs the interrupted node from its start, honours `durability="sync"`, runs its node in a child task of the invoker (X1), and refuses a `pickle`- and a `json`-tagged payload |

All pass → LangGraph is available for new admissions (when the setting asks) and for pinned
workflows. Any fails → pinned LangGraph workflows wait with the failed check's reason and the
fix; new admissions use Python (§7.2). The doctor runs the same checks, read-only (§9.3).

### 7.6 Rollout (rev. 2026-10-06)

1. Ship M5 with `python` as default. Every M4, M4L, M4b, M4S and M4R E2E scenario also runs
   under LangGraph in CI with byte-identical artifacts (§11.1).
2. On the host: back up, upgrade, `switchboard doctor` shows `langgraph: PASS` and
   `executor: python (langgraph not started: the setting is python)`.
3. The operator sets `delivery.executor: langgraph` and restarts. Acceptance runs; new
   deliveries and stack reviews run on LangGraph; running ones finish where they started.
4. Changing the default to `langgraph` is a later decision, after real deliveries (E10).

---

## 8. Data model: the M5 migration (rev. 2026-10-06)

One additive entry in `core/migrations.py`, **version 10** (M4b's final fix C1 took 7, M4S 8,
M4R 9; `LATEST_VERSION`, `:409`, is computed). Statements are a tuple, as in every entry
(`Migration = tuple[int, tuple[str, ...]]`, `:13`):

```sql
ALTER TABLE workflows ADD COLUMN executor_version TEXT;     -- 'deliver/1' | 'review_stack/1' | NULL (python)
CREATE TABLE graph_threads (
  workflow_id TEXT PRIMARY KEY REFERENCES workflows(id),
  thread_id TEXT NOT NULL UNIQUE,          -- wf_… or wf_…:g<n>
  graph TEXT NOT NULL,                     -- 'deliver/1'
  generation INTEGER NOT NULL DEFAULT 1,
  position_json TEXT NOT NULL DEFAULT '{}',-- {"node", "next", "interrupt", "save_id", "step_id", "at"}
  invocations INTEGER NOT NULL DEFAULT 0,
  diverged INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX workflows_executor ON workflows(executor, status);
```

No name collides with M4R's tables (`run_heartbeats`, `stalls`, `run_usage`,
`task_budgets`, `budget_extensions`, `hook_runs`, `hook_allows`) or M4S's (`mcp_pins`,
`repo_guards`). `workflows.executor` already exists (M4 migration 4, default `'python'`;
`records.Workflow.executor`, `workflow/records.py:67`). Pre-M5 rows read
`executor_version = NULL`, `executor = 'python'`. New events: `workflow.executor_changed`,
`graph.thread_created`, `graph.thread_reset`, `graph.thread_ended` (X3), `graph.diverged`
(subject `workflow`), `executor.acceptance` (subject `daemon`). The graph position is updated
in place in `graph_threads` after each invocation (no event per node: the M4 transitions
already write one per change).

Configuration: `DeliverySettings.executor: Literal["python", "langgraph"] = "python"`,
`DeliverySettings.graph_saves: Path | None = None` (absolute when set, like
`validation_log_dir`), and a fenced `Config` validator: when set, `graph_saves` must resolve
under `settings.db_path.parent` (S5).

---

## 9. Backup, recovery and doctor (design question 8)

### 9.1 What a consistent backup is (rev. 2026-10-06)

Core is authoritative and the graph saves file is a resumable cache of graph positions (E7),
so **any pair of backups is restorable**; the best pair has the saves file no newer than
Core's. `switchboard backup --config <dir> --out <dir>` (new, E15):

1. refuses (exit 2, nothing written) unless the effective uid owns the state dir ("run it as
   the daemon user: sudo -u <user> switchboard backup …"), and refuses an `--out` under
   `worktree_root`, a repo's path, an account's `config_dir`, the gh or Linear dir, or with a
   group- or world-writable parent (S4, S8);
2. creates `<out>/switchboard-backup-<UTC stamp>/` (0700; a name that exists gets `-2`, …);
3. copies the graph saves file first, then Core's database, each with SQLite's online backup
   API (the source opened `file:<p>?mode=ro` through a URI; safe while the daemon runs in WAL
   mode; never `cp`); a missing saves file is recorded `absent`;
4. copies an **allowlist** of small state files as they are: the M4 `publication/` bodies and
   `repos.yaml` when it lives in the state dir. Nothing else: not `gh/`, `linear/`, `git/`,
   `hooks/`, `validation/`, the accounts, the Telegram token file (S6, E24, E28);
5. writes `manifest.json`: Switchboard version, schema version, LangGraph pins, each file's
   size and sha256, the order taken, the daemon user. Files 0600.

Backups are never pruned by Switchboard. A backup holds Core's install secret and run
messages: it is a secret (S8).

### 9.2 Restore (deploy README)

Stop the daemon; move the current `switchboard.db*` and `graph-saves.sqlite*` aside
(rename with a stamp; never delete); copy the backup's two files in; start. Recovery
re-derives everything from Core (M4 §12): LangGraph threads continue from their save or
from `START`; publication reconciles against GitHub (an effect made after the backup is
adopted through its op key, never repeated). The E2E scenario §11.2 (`m5_graph_saves`)
restores an older pair mid-delivery and proves one PR.

### 9.3 Doctor lines (new) (rev. 2026-10-06)

The doctor runs as root on a server and must never create root-owned SQLite side files: it
opens `switchboard.db` and `graph-saves.sqlite` only as
`sqlite3.connect("file:<p>?mode=ro&immutable=1", uri=True)` (it may miss the newest WAL
content, which is acceptable for these lines), never `store.connect` or `SaveStore.open`.
Owner checks use `(uid_of or lookup_uid)(daemon_user)` (`doctor.py:164`). Each line is a
`doctor.Check(name, ok, detail, warn=False)` (`doctor.py:145`): WARN is `ok=True, warn=True`
and the fix is the end of `detail` ("…; fix: …"). The lines are appended in both modes by an
M5 block at the end of `doctor.py` that rebinds `run_checks` the way M4R's block does
(`_run_checks_before_m5 = run_checks`).

| line | PASS | WARN / FAIL (fix in the detail) |
|---|---|---|
| `langgraph` | imports; pins equal; `langchain-core` ≥ floor; licences MIT; no forbidden distribution | FAIL: the mismatch; `fix: uv sync --frozen --no-dev` (or the offline steps) |
| `langgraph tracing` | tracing off, no keys | FAIL: the variable; `fix: remove it from /etc/switchboard/env` |
| `graph saves` | under the state dir; parent daemon-owned, not group/world-writable; file 0600, daemon-owned, `quick_check` ok; size | FAIL: corrupt → `fix: stop the daemon, move <file> aside (threads restart from Core), start`; FAIL: outside the state dir or a loose parent; WARN above 1 GB; PASS "absent" while the setting is python |
| `executor` | the setting and what new deliveries get | WARN: `langgraph` requested but unavailable (the failed check) |
| `graph threads` | every active LangGraph workflow has a thread; every pinned graph version is in this build; terminal workflows ignored (X3) | WARN: `diverged > 0` (names the workflows); FAIL: a pinned version missing → `fix: sudo -u <user> switchboard workflow executor <wf> python` |

### 9.4 Growth

Each node execution adds one save of a few KB (ids only). A delivery with five
correction cycles is in the low hundreds of saves; same-wait kicks add none (§5.3) and a busy
workspace adds at most two per kick (X2). Nothing is pruned in M5 (never delete); the doctor
reports the size; pruning is a later, operator-approved decision (E22).

---

## 10. Observability (design question 8, continued) (rev. 2026-10-06)

- **API**: `TaskDetailOut.delivery` (`DeliveryOut`, `web/models.py:481`, built by the
  synchronous `delivery_out(core, engine, wf)`, `web/workflow_api.py:286`, where `engine` may
  be `None`) gains a defaulted `executor: ExecutorOut | None` (`name`, `version`, `reason`,
  `available`, and for LangGraph `thread_id`, `node`, `next`, `waiting_on`
  `{reason, step_id, question_id}`, `invocations`, `diverged`, `updated_at`), read from Core
  (`graph_threads`, the `workflow.admitted` event), never from the saves file. A terminal
  workflow shows `node: "__end__"` (X3). A stack task's `TaskDetailOut.delivery` is `None`
  (M4b Task 12) and the executor belongs to the workflow, so the stack read model gets the
  field on **`StackSnapshotOut`** (`web/stack_models.py:110`, built in `web/stack_api.py`).
  `GET /api/workflows/{id}/graph`: the static spec (nodes, declared edges), the position, and
  the last 50 saves from `aget_state_history` (node, step id, save id, time). `GET
  /api/executor`: the setting, what new admissions get and why, the acceptance results, the
  saves file's size. Both are `async def` in a sub-router included under the `/api` router
  (`web/api.py:795-799`), so they inherit `require_login` and `require_same_origin`, and
  follow the `(manager, engine)` signature and "engine off → 409" convention of
  `workflow_router` and `stack_router`.
- **Dashboard**: the workflow timeline header (`web-ui/src/components/WorkflowTimeline.tsx`)
  shows an executor chip ("Python" or "LangGraph · deliver/1 · at review · waiting: agent
  working"); a collapsible graph panel lists the phases in recipe order with the current node
  highlighted and `await_outcome`'s reason; on a phone it is a vertical list. The stack review
  page (`StackReviewPage.tsx`) shows the chip. Settings (`Settings.tsx`) shows the executor
  setting and the acceptance table. A non-zero `diverged` shows a warning badge. The timeline
  renders steps, not events, so `graph.*` events do not appear there.
- **Telegram**: nothing new (B12, E20).

---

## 11. E2E scenarios (design question 9; written first) (rev. 2026-10-06)

Harness: M4's `World` (`tests/e2e/m4_harness.py:364`, which already takes `delivery: dict`)
and its subclasses (M4L `LinearWorld`, M4b `StackWorld`, M4R `M4RWorld`, the M4S worlds) gain
`executor="python" | "langgraph"` (default from `SWITCHBOARD_E2E_EXECUTOR`, else `python`),
the M5 crash hooks (`m4_harness.Crash(BaseException)`, `:1136`, raised by a `CrashingSaver`
around the real saver before a chosen save is written, by a wrapper after `github_pr.create_pr`
returned, by the git push wrapper after the remote moved, or by a patched transition after it
committed; never `tests/workflow_fixtures.SimulatedCrash`, which is an `Exception`), the socket
guard, and a companion artifact writer. A crash is: the hook raises, the kicked `advance` task
dies with nothing else written, kicks are disabled until the restart (as
`test_m4_restart_steps.py` does), then `World.restart()` rebuilds the app on the same state
dir, config, saves file, bare remote and fake `gh` state. Each scenario writes a deterministic
`tests/e2e/artifacts/m5_*.e2e.json` (ids and SHAs aliased by `Transcript`), rewritten only
with `SWITCHBOARD_UPDATE_ARTIFACTS=1`.

### 11.1 Parity

Every M4 (`test_m4_*.py`), M4L (`test_m4l_*.py`), M4b (`test_m4b_*.py`), **M4S
(`test_m4s_*.py`) and M4R (`test_m4r_*.py`)** scenario runs a second time with
`SWITCHBOARD_E2E_EXECUTOR=langgraph` and must produce **the same committed artifact byte for
byte** (the artifacts record Core-visible facts: steps, candidates, validations, receipts,
verdicts, ops, PRs, Telegram texts, Linear write-backs, stack findings, stalls, caps, hook
runs, scan findings; never the executor). A scenario that never admits a workflow runs
unchanged and writes no companion. Under LangGraph each scenario with a graph thread also
writes a companion `artifacts/m5_graph/<name>.graph.e2e.json`: the ordered distinct
`(node, step alias, action)` list, the interrupts, `diverged: 0`,
`outbound_connections: []`. A new `tests/e2e/conftest.py` enforces the rule for every artifact
writer (some M4S tests write artifacts outside the harness): under LangGraph,
`SWITCHBOARD_UPDATE_ARTIFACTS` is ignored for every non-M5 test, and companions are rewritten
only with `SWITCHBOARD_UPDATE_GRAPH_ARTIFACTS=1`. `test_m5_parity_smoke.py` runs the M4
happy path (`test_m4_delivery`) and the M4b correct-stack scenario (`test_m4b_stack_review`)
under LangGraph inside the default single-pass suite, importing their modules (not the
functions, which pytest would collect again).

### 11.2 M5 scenarios

| # | scenario (`test_m5_*.py`) | proves | artifact |
|---|---|---|---|
| 1 | **restart points**: one world per point R1-R9 and R12 (§4.3): crash, restart, finish; per point: runs started per step, outputs accepted, candidates, push updates on the bare remote (reflog), PRs in the fake `gh`, "PR opened" rows, hook runs (R12), final status, the thread ended (R7, X3) | B5, B9 | `m5_restart_points` |
| 2 | **executor pinning**: admit A under `python`; restart with `delivery.executor: langgraph`; admit B; a draft C created before the change and admitted after → LangGraph; restart mid-review; A finishes without a graph thread; B and C finish with one; one PR each; a world whose LangGraph import is broken at restart: B waits with the reason, A finishes, a new D is admitted under Python with the reason; `switchboard workflow executor B python` → B finishes under Python within one tick, one PR | B7, §7 | `m5_executor_pinning` |
| 3 | **question bridge**: the plan gate parks the graph at `await_outcome` with the question id; a stale approve (409), an orchestrator answer and a forged resume leave the position and the save count unchanged; Approve resumes and starts one build run; the cap question's `one_more_cycle`, `manual` (task becomes a draft, thread ended by Core with no invocation, X3) and `cancel` (X3) under LangGraph | B6, §2.3, X3 | `m5_questions` |
| 4 | **graph saves and backup**: (a) the saves file moved aside while stopped → threads restart from `START`, one PR, no duplicate; (b) a corrupt save row for one thread → generation 2, the old thread kept, one PR; (b2) a `json`-tagged save row → refused, generation 2, no object revived (S1); (c) a corrupt file → acceptance fails, B waits, doctor `graph saves` FAIL with the fix (read-only: no `-wal`/`-shm` created by the doctor), repair to Python finishes it; (d) `switchboard backup` mid-delivery, the delivery continues to push, the older pair is restored → one push, one PR (adopted), manifest checked, `gh/` and `linear/` absent from the backup (S6); (e) `delivery.graph_saves` outside the state dir is refused at config load (S5) | B8, §9, S1, S5, S6 | `m5_graph_saves` |
| 5 | **capacity under LangGraph**: a review waiting for a cooling Codex account for three simulated hours of ticks writes no save while nothing changes; the review starts when the cooldown ends | E8 | `m5_capacity` |
| 6 | **stack review under LangGraph**: M4b's three-PR stack: `stack_gate` (agent config), `review_pr` ×3, `review_combined`, finish; a restart between `review_pr` 2's output acceptance and its save; `forbidden_gh_calls == []` (`StackKind.finish` makes one more read-only `gh pr view` after a replay), `remote_refs_unchanged: true`; a second world closes the stack task under the open workflow (`after_close` failing once): the `close` node runs `_close_workflow` once (X4) | B2, M4b, X4 | `m5_stack_graph` |
| 7 | **rulings**: X1a a LangGraph publish closes the task without deadlock (bounded by a timeout); X1b a kick spawned inside a node (fail_step → `manager.stop` → `run_stopped` → kick) waits for the invocation lock: never two invocations of one thread; X1c M4R's reopen hook guard refusing during a `ReadOutput` follow-up raises the `hook_config` question without deadlock; X1d a stall handled by the heartbeat between two nodes is serialised with the invocation (one restart run); X2a a busy workspace: one node execution, at most two saves, no recursion error, resumed once the holder releases; X2b a persistent `Conflict` raises one failure question after the second | X1, X2 | `m5_rulings` |

**Browser flow** (`tests/e2e/m5_server.py` + `web-ui/e2e/m5.spec.ts`): a LangGraph delivery
reaches review; the task page shows the executor chip and the graph panel at `review` /
waiting; Settings shows the acceptance table; screenshot `m5-graph.png`; artifact
`m5_browser.e2e.json`.

**Live checklist** (opt-in, recorded in the execution record): on the host after the deploy,
`switchboard doctor` lines `langgraph`, `langgraph tracing`, `graph saves`, `executor`,
`graph threads`; `sudo -u switchboard switchboard backup` against the real state dir; one real
LangGraph delivery to a scratch repo with a daemon restart while the review runs.

---

## 12. Risks (rev. 2026-10-06)

| risk | mitigation |
|---|---|
| The dependency weight (`langchain-core`, `langsmith` and ~15 wheels) for a thin graph | Lazy imports confined to `workflow/graph/`; acceptance only when needed (E25); AST guard against LangChain imports; tracing forced off; licence guard; Python stays the default and the fallback |
| LangGraph semantics change (interrupt replay, `durability`, `aget_state` shape, nodes in child tasks) | Exact pins for `langgraph` and `langgraph-checkpoint`; `tests/test_langgraph_contract.py` pins every behaviour M5 relies on, including the child task (X1); the startup self-test runs it on the host; parity E2E before any pin change |
| The deserialiser is an attack surface | Daemon-only file under the 0700 state dir (S5); strict tag allowlist (no `json`, no `pickle`); strict msgpack allowlist; `langchain-core` floor; ids-only state (S1) |
| Graph and Core diverge | The router follows Core; divergence is an alarm (event, doctor, dashboard) and every artifact asserts zero |
| Lock regressions under LangGraph (X1) | Node-scoped workflow lock keeps M4's in-action re-entry; the invocation lock keeps one invocation per thread; scenario 7 proves the four lock paths |
| Root-owned SQLite side files lock the daemon out | The doctor opens read-only immutable; backup and repair refuse unless run as the state dir's owner (S4) |
| Saves growth with nothing pruned | Same-wait kicks write nothing; X2 bounds busy waits; doctor size line; pruning later |
| The parity pass doubles E2E time, and now covers M4S and M4R too | Parity is a separate CI job; the default suite runs the parity smoke and the M5 scenarios |
| A broken LangGraph install strands pinned workflows | Startup acceptance, doctor fix lines, the one-way repair to Python, picked up within one tick |
| Little immediate user value | Accepted: M5 is the executor seam and durable graph position the roadmap asks for; later graph features (parallel review, richer recipes) build on it |

---

## Decisions made unattended — review

The operator was asleep and authorised an unattended run. Each decision below was made with
the simplest safe default; the alternatives considered are listed so the operator can
overturn any of them in review. (rev. 2026-10-06) Rows E5, E8, E15, E21 and E24 were revised
where they stand; E25-E36 were added with the revision.

| # | decision | alternatives considered | where |
|---|---|---|---|
| E1 | **One engine, pluggable executors**: `DeliveryEngine` keeps the guard, answers, failures, M4R's handlers and performers; `advance` delegates to `PythonExecutor` (`_wf_lock` + M4's `_advance`, unchanged) or `LangGraphExecutor` by `workflows.executor`; graph nodes call `engine.decide_for` and `engine.perform` | (b) a separate `GraphEngine` and guard (needs a dispatcher anyway); (c) nodes re-implementing phases (duplicated logic) | §1 |
| E2 | **Row-routed phase graph**: nodes per recipe phase; the router reads Core; the recipe topology is an alarm, not a gate | (b) graph-authoritative edges (two sources of truth); (c) one loop node (no phase position) | §2.1, §2.6 |
| E3 | **One Core action per node; Core steps inline** (freeze, validate, publish run inside their node as in M4) | (b) separate push and PR nodes; (c) background validation resumed by an event (changes M4 step code) | §2.2 |
| E4 | **One interrupt node `await_outcome` for every wait**, ids-only payload; answers never travel through the graph | (b) interrupts only for questions, `END` otherwise; (c) typed interrupts carrying answers | §2.3 |
| E5 | (rev.) **Official `AsyncSqliteSaver` on `<state dir>/graph-saves.sqlite`**, one connection, WAL, 0600, strict serializer (tag and msgpack allowlists), `durability="sync"` | (b) sync saver in threads; (c) a saver in Core's DB; (d) in-memory | §3 |
| E6 | **Thread id = workflow id**; a new generation (`wf_…:g2`) only when a save cannot be read; old threads kept | (b) a thread per step; (c) a fresh thread per kick | §3.3 |
| E7 | **Saves are never authoritative; M4's operation identities are reused**, not duplicated by an M5 journal | (b) a `graph_dispatches` journal | §4 |
| E8 | (rev.) **Same-wait kicks are no-ops; the capacity pre-check is M4's `_still_waiting`** for both executors | (b) resume on every kick (saves every 10 s); (c) a LangGraph-only `capacity_blocked` (duplicates `_still_waiting`) | §5.3 |
| E9 | **Executor and graph version fixed at admission (`draft → active`)**, pinned for the workflow's life; `GRAPHS` keeps every shipped version | (b) at draft creation; (c) re-chosen per step | §7.2, §7.3 |
| E10 | **Default executor `python`**; `delivery.executor: langgraph` is opt-in; when it is unavailable, new admissions use Python with the reason recorded | (b) default `langgraph` (first real use of a new library while unattended); (c) refuse admission when LangGraph is unavailable (blocks deliveries over an optional executor); (d) percentage rollout (one operator, low volume) | §7.1, §7.2, §7.6 |
| E11 | **Acceptance = startup checks** (import, exact pins, licences, forbidden dists, tracing, graph saves integrity, an in-memory interrupt/resume self-test), on top of the CI parity runs | (b) an operator-written flag file; (c) live shadow execution of both executors (would double effects or need a dry-run mode M4 does not have) | §7.5 |
| E12 | **One-way repair `switchboard workflow executor <wf> python`** | (b) no repair (a broken install strands deliveries); (c) automatic fallback mid-flight (silently breaks pinning) | §7.4 |
| E13 | **Pins** `langgraph==1.0.10`, `langgraph-checkpoint==4.0.1`, `langgraph-checkpoint-sqlite==` newest 3.x compatible (recorded by Task 1); licence allowlist; forbidden server distributions; no LangChain imports | (b) version ranges (format drift); (c) a home-made checkpointer (drops `aiosqlite`/`sqlite-vec` but diverges from the roadmap) | §6 |
| E14 | **Offline install through a wheelhouse** built on a matching machine; the online `uv sync --frozen` path unchanged | (b) vendoring wheels in the repo (size, licences in git) | §6.3 |
| E15 | (rev.) **`switchboard backup`**: SQLite online backup, saves first then Core, an allowlist of other state files, manifest with sha256, run as the state dir's owner, never pruned; restore = move current aside, copy back, start | (b) `cp` of live files (unsafe with WAL); (c) Litestream or another replicator (a service and a dependency) | §9 |
| E16 | **Observability from Core**: `graph_threads` position updated after each invocation (no per-node events), `DeliveryOut.executor`, `StackSnapshotOut.executor`, `/api/workflows/{id}/graph`, `/api/executor`, a chip and panel on the dashboard | (b) an event per node (noise in the timeline); (c) reading saves on every task page load | §10 |
| E17 | **Stack review graph with sequential `review_pr`**, same builder | (b) parallel PR reviews with `Send` (changes M4b's one-open-step model and capacity behaviour) | §2.5 |
| E18 | **Parity = the existing scenario suites re-run under LangGraph against the same committed artifacts**, plus companion graph artifacts | (b) separate M5 copies of every scenario (drift); (c) comparing event logs (too executor-specific) | §11.1 |
| E19 | **Crashes simulated in-process** (`m4_harness.Crash` from hooks, then `World.restart()`) | (b) a subprocess daemon killed with SIGKILL (slower, flaky timing; kept for the live checklist) | §11 |
| E20 | **No new Telegram messages and no new operator questions**; divergence and acceptance failures surface on the dashboard and in the doctor | (b) a Telegram notice on divergence (noise; nothing for the operator to decide) | §2.6, §10 |
| E21 | (rev.) **Migration version 10** (M4b fix C1 took 7, M4S 8, M4R 9) | (b) compute it at merge time (no longer needed: every earlier milestone is merged) | §8 |
| E22 | **Saves are never pruned in M5**; the doctor reports size | (b) keep the last N saves per thread (a deletion the operator has not approved) | §9.4 |
| E23 | **Nodes and router are `async def` only; no `RetryPolicy`, parallel branches, `Send` or subgraphs** | (b) allow sync nodes (they run in threads and would touch Core's connection) | §3.2 |
| E24 | (rev.) **The backup is an allowlist; it excludes the gh dir, the Linear dir, `git/`, `hooks/`, `validation/` and account logins** (re-login is their recovery) | (b) include them (credentials in backup directories); (c) a denylist (a new secret dir would be copied by default) | §9.1 |
| E25 | **Acceptance runs only when needed** (setting `langgraph`, or a non-terminal LangGraph-pinned workflow) | (b) always at boot (old plan: imports LangChain and creates the saves file on every boot, slows every E2E world) | §7.5 |
| E26 | **The doctor is read-only on SQLite (`mode=ro&immutable=1`); `backup` and `workflow executor` refuse unless run as the state dir's owner** | (b) the doctor hops to the daemon user with `sudo -u` (more moving parts); (c) let root write (root-owned `-wal`/`-shm` lock the daemon out) | §7.4, §9 |
| E27 | **The tick re-kicks workflows parked on an executor problem once their executor changed** | (b) "restart the daemon to pick it up" (the repair then needs a restart) | §7.4 |
| E28 | **Backups copy an allowlist of state files** (see E24) | (b) the whole state dir minus a denylist | §9.1 |
| E29 | **Graph-store errors are executor waits (`ExecutorUnavailable`), never step failures; any other exception from a LangGraph run is `fail_unexpected`** | (b) every error a failure question (a disk problem would ask the operator to retry a step); (c) only log (a silent stall) | §1.2, §5.2 |
| E30 | **Parity covers M4S and M4R scenarios too**, enforced by `tests/e2e/conftest.py` | (b) M4/M4L/M4b only (M4S's scans and M4R's stall, cap and hook paths run in graph nodes too) | §11.1 |
| E31 | **Graph waits and executor waits are never heartbeat stalls**; no new stall cause | (b) a `graph_stuck` cause (no run to restart; the repair is the operator's) | §5.4 |
| E32 | **`langchain-core>=1.2.5` floor**, checked at acceptance | (b) trust the lock (a re-lock could go lower) | §6.1 |
| E33 | **No `capacity_blocked`**: M4's `_still_waiting` is the pre-check | (b) the old plan's LangGraph-only helper (duplicate code, names that do not exist) | §5.3 |
| E34 | **X1: node-scoped workflow lock + per-thread invocation lock** | (b) `ContextVar` lock ownership with `_spawn` from a fresh context (tasks created inside a node inherit ownership; drops M4S's git-config guard context) | revision X1, §3.2 |
| E35 | **X2: per-invocation progress guard in the executor; X4: a `close` node** | X2 (b) marks in graph state; X4 (b) map `TaskClosed` to `finish` | revision X2, X4 |
| E36 | **X3: Core records a terminal workflow's thread as ended, without an invocation**; the in-graph router also routes terminal waits to `END` | (b) invoke once to reach `END` | revision X3 |

## Open questions for the operator (rev. 2026-10-06)

None block the plan. In review, the operator may want to revisit E10 (the default executor),
E15/E24/E28 (what a backup contains), E22 (pruning saves) and E34 (X1, the most consequential
ruling). Two items need the operator before or during the build: plan Task 1 needs the
network once (`langgraph-checkpoint-sqlite` is not in the local uv cache), and the live
checklist needs the host.
