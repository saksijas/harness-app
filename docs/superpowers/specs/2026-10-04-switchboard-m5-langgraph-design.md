# Switchboard M5: LangGraph workflow execution (design)

Status: design, written unattended (2026-10-04) under the operator's authorisation for the
M4 → M4L → M4b → M5 run; every product decision the operator has not made is listed in
"Decisions made unattended — review" at the end (E1-E24). Branch `switchboard-m5-plan` off
`switchboard-m4b-plan` (`d5d77f5`). M4 is being built on `switchboard-m4` (wave 1 merged at
`ceeab3d`: records, transitions, outputs, gitops, validation, PR body and gh wrappers,
prompts, step launches, workflow questions, doctor); the engine (`workflow/engine.py`,
M4 Task 11a), agent steps, core steps and publication are not merged yet. M4L and M4b are
planned, not built. The implementation plan is
[`plans/2026-10-04-switchboard-m5-langgraph.md`](../plans/2026-10-04-switchboard-m5-langgraph.md).

Extends the [roadmap](2026-10-01-switchboard-roadmap.md) M5 section and builds on the
[M4 delivery design](2026-10-04-switchboard-m4-delivery-design.md), the M4L Linear intake
design (branch `switchboard-m4l-plan`, `docs/superpowers/specs/2026-10-04-switchboard-m4l-linear-intake-design.md`)
and the [M4b stack review design](2026-10-04-switchboard-m4b-stack-review-design.md). Where
they differ on M5, this document wins. Names below (`DeliveryEngine`, `decide`, `RECIPE`,
`Action` types, `AgentSteps`, `STEP_RUNNERS`, `PublishStep`, `records.load_view`,
`WorkflowView`, `transitions.*_tx`, `questions.*`, `WorkflowGuard`, `kinds.kind_for`,
`StackKind`, the E2E `World`) are those of the code on `switchboard-m4` where it exists
(`workflow/records.py`, `workflow/transitions.py`, `core/runs.py`, `core/migrations.py`,
`config.py`) and of the M4/M4b plans otherwise. **When the M4, M4L and M4b code lands and a
name or signature differs from what is written here, the code wins**; the implementer keeps
the intent and records the adaptation in the M5 execution record.

## Goals

1. Run delivery and stack-review workflows on **LangGraph** (the MIT library, in-process,
   no Agent Server) with its **SQLite checkpointer in a separate file**, inside the existing
   daemon.
2. **Core stays authoritative** for lifecycle, permissions, questions, receipts and every
   external effect. Graph state holds ids only: workflow version, task and step ids, output
   references and the waiting-question reference.
3. Graph nodes **request Core operations and await recorded outcomes**. No node holds a
   native worker session; an agent step is "start the run (or adopt it)", then an interrupt
   until Core records the run's turn end.
4. **No duplicate effects after any restart**: every operation identity is persisted before
   dispatch, a replayed node reuses the run, candidate, validation, publication receipt or
   question it already created, and E2E proves it at every dangerous point (after dispatch
   before checkpoint, after push before PR, after PR before checkpoint, after an answer
   before resumption).
5. **Graph interrupts are bridged to the existing durable questions.** An accepted answer
   (validated and recorded by Core) schedules resumption; nothing reaches the graph that
   did not pass Core's checks.
6. **Executor and workflow version are fixed at admission.** Workflows admitted under the
   Python executor finish under it; new workflows use LangGraph only when the operator
   chose it and the startup acceptance checks passed.
7. **Backup and recovery** cover the checkpoint file together with Core's database; doctor
   and the dashboard show the executor, the graph position and the checkpoint health.

## Non-goals

- New recipe behaviour. M5 reproduces M4's delivery recipe and M4b's stack-review recipe
  exactly; anything visible to the operator (questions, Telegram texts, PRs, artifacts) is
  unchanged. Parity is the acceptance criterion.
- LangGraph Agent Server, `langgraph-api`, `langgraph-cli`'s dev server, LangSmith, Studio,
  LangChain chat models or tools. Elastic-licensed and hosted components are excluded.
- Parallel steps, subgraphs, map-reduce fan-out (for example reviewing stack PRs in
  parallel), LLM calls inside nodes. One open step per workflow stays (M4 §1.4).
- Migrating a running workflow from Python to LangGraph. The reverse is only an operator
  repair command (§7.4).
- Pruning checkpoints (never delete anything; §9.4).
- Changing the default executor to LangGraph. M5 ships `python` as the default (E10).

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
| B8 | Checkpoints in a separate SQLite file, included in backup and recovery | roadmap M5 |
| B9 | E2E proves a restart after dispatch or publication but before checkpointing causes no duplicate effects | roadmap "Interfaces, verification, and defaults" |
| B10 | MIT library only; Elastic-licensed `langgraph-api` excluded | roadmap licensing note |
| B11 | Never delete anything; additive migrations; fakes only at external boundaries; E2E first with deterministic artifacts; no live services in tests | standing (AGENTS.md, memory) |
| B12 | Telegram carries only what needs the operator plus "PR opened" / "review ready" | M4 D15, M4b B7 |

## The design in one picture

```text
                    Core (SQLite: switchboard.db)  ── authoritative ──────────────────────┐
  admission ─► workflows.executor = python | langgraph, executor_version = deliver/1     │
                                                                                          │
  kick(wf) ◄── run_idle / run_stopped / answer accepted / queue pump / startup recovery   │
     │                                                                                    │
     ▼                                                                                    │
  DeliveryEngine.advance(wf)  (per-workflow lock, M4)                                     │
     ├── executor python    ─► PythonExecutor: M4's decide/perform loop, unchanged         │
     └── executor langgraph ─► LangGraphExecutor ─► compiled graph (thread = wf id)        │
                                  │      ▲                                                │
             route(): load_view ──┘      │ checkpoint after every node (durability sync)  │
             + decide (Core rows)        │  graph-checkpoints.sqlite (separate file)       │
                                  ▼      │                                                │
   ┌───────────────── deliver/1 graph (nodes = recipe phases) ──────────────────┐        │
   │ plan ─► plan_gate ─► build ─► freeze ─► validate ─► review ─► publish ─► finish      │
   │   ▲         │          ▲        │          │           │                   │        │
   │   └─────────┘          └────────┴──────────┴───────────┘ (corrections, cap) │        │
   │ every node: decide(view) → engine.perform(view, action) (M4 performers)    │────────┘
   │ await_outcome: interrupt({wait key, step, run, question}) ◄─ resume on kick │
   │ failure: RaiseFailure                                                       │
   └─────────────────────────────────────────────────────────────────────────────┘
   review_stack/1 graph: stack_gate ─► review_pr (×N) ─► review_combined ─► finish
```

---

## 1. The executor seam (design question 1)

### 1.1 Decision

| option | verdict |
|---|---|
| **A. One engine, pluggable executors.** `DeliveryEngine` stays the `WorkflowGuard` and keeps answers, failure questions, `apply_plan_tx`, recovery and every performer. Only the body of `advance` moves behind a `WorkflowExecutor` chosen per workflow by `workflows.executor`. `PythonExecutor` is M4's loop moved verbatim; `LangGraphExecutor` runs the graph. Graph nodes call `engine.decide_for(view)` and `engine.perform(view, action)`: the same `decide`, the same `AgentSteps.start/read/raise_gate`, the same `FreezeStep`/`ValidateStep`/`PublishStep`, the same M4b kind routing. | **Chosen (E1).** No phase logic is duplicated; both executors produce identical Core rows by construction; a bug fix in a performer fixes both. |
| B. A separate `GraphEngine` with its own guard | Rejected: `RunManager` has one `workflow_guard`; a second guard needs a dispatcher that is option A with more code. |
| C. Graph nodes re-implement each phase by calling `agent_steps`/`core_steps` directly | Rejected: duplicates `_perform`'s dispatch, M4b's kind routing, `Conflict` handling and `_fail_unexpected`; two copies drift. |

### 1.2 Interfaces (all names fenced `# M5 Task <n>` in M4 files)

- `workflow/executors.py` (new):
  - `class WorkflowExecutor(Protocol)`: `name: str`; `async def run(self, engine, wf_id) -> None`
    (called inside the engine's per-workflow lock); `async def start(self) -> None`;
    `async def stop(self) -> None`; `def describe(self, engine, wf_id) -> dict`.
  - `EXECUTORS = {"python": PythonExecutor, "langgraph": "switchboard.workflow.graph.executor:LangGraphExecutor"}`
    resolved lazily (like M4's `STEP_RUNNERS` and M4b's `KINDS`), so a daemon whose
    LangGraph import fails still runs every Python workflow.
  - `class ExecutorNotBuilt(RuntimeError)`; `class ExecutorUnavailable(RuntimeError)`
    (acceptance failed at startup).
  - `class PythonExecutor`: `run` = the body of M4 Task 11a's `advance` loop
    (`MAX_STEPS_PER_ADVANCE`, `load_view`, `decide_for`, `Wait` bookkeeping, `perform`,
    `Conflict` → re-decide, other exceptions → `fail_unexpected`), moved, not rewritten.
  - `@dataclass(frozen=True) class ExecutorChoice: executor: str; version: str | None; reason: str`.
  - `def choose_for_admission(engine, kind: str) -> ExecutorChoice` (§7.2).
- `DeliveryEngine` (M4 Task 11a's class) gains, fenced:
  - `decide_for(view) -> Action`: `kind.decide(view)` for a kind other than `deliver`
    (M4b's `kinds.kind_for`), else `decide(view)`. Extracted from M4b's edit of `advance`.
  - `async perform(view, action)`: the public name of `_perform` (kept as an alias).
  - `async fail_unexpected(view, action, exc)`: the public name of `_fail_unexpected`.
  - `executor_for(wf) -> WorkflowExecutor` (raises `ExecutorNotBuilt`/`ExecutorUnavailable`,
    turned by `advance` into the waiting reason).
  - `advance(wf_id)` becomes: take the lock; load the workflow; skip terminal workflows; call
    `executor_for(wf).run(self, wf_id)`; on `ExecutorNotBuilt`/`ExecutorUnavailable` set
    `self._waiting[wf_id]` to the reason and return (never raise, never fail the step: the
    workflow is pinned and waits for the operator's repair, §7.4).
  - `executors: dict[str, WorkflowExecutor]` built once; `stop()` also stops them.
- `transitions.admit_tx` gains `executor: str = "python"` and `executor_version: str | None = None`,
  set in the same compare-and-set that admits (`draft → active`); the `workflow.admitted`
  event gains `executor`, `executor_version`, `executor_reason`.
- `transitions.set_executor_tx(core, wf_id, *, to="python", by)`: the one-way repair (§7.4).

### 1.3 Why this is enough to share Core operations

Every M4 action is already idempotent against Core rows (M4 §1.5: "every action first checks
for its own recorded result"), and every transition already happens inside one Core
transaction with its event. The executor only decides *when* `perform` is called. Both
executors call it with the action `decide_for` returns from the rows as they are at that
moment, so they cannot disagree about *what* to do. M5's tests pin the remaining
executor-specific part: when it is called, how often, and what happens after a crash.

---

## 2. Graph design (design question 2)

### 2.1 Decision: phase nodes routed by Core rows

| option | verdict |
|---|---|
| **A. Row-routed phase graph.** One node per step kind of the recipe (`plan`, `plan_gate`, `build`, `freeze`, `validate`, `review`, `publish`) plus `await_outcome`, `failure` and `finish`. After every node a router reads Core (`load_view` + `decide_for`) and goes to the node of the step Core has open. The recipe's topology (from M4's `RECIPE`) is the graph's declared edge set; a route outside it records a `graph.diverged` alarm and still follows Core. | **Chosen (E2).** Core decides; the graph shows and checkpoints the recipe; parity with M4 holds by construction; a crash between a Core commit and a checkpoint cannot make the graph and Core disagree for longer than one route. |
| B. Graph-authoritative edges: nodes return an outcome ("approved", "corrections_required"), conditional edges pick the next phase, Core only validates | Rejected: two sources of truth. M4's transitions already insert the next step inside the transaction that closes the previous one (`close_and_next_tx`, `return_to_builder_tx` with the cap), so the graph would have to re-derive what Core already decided, and a replay after a crash between commit and checkpoint would have to reconcile them anyway. |
| C. One "advance" node that loops `decide`/`perform` | Rejected: a LangGraph wrapper around M4's loop with no phase-level checkpoints, no phase position to show, and nothing for later graph work to build on. |

### 2.2 Node granularity

- **One Core action per node execution** (E3). A node loads the view, asks `decide_for`, and
  acts only if the action belongs to it (its step kind, or `failure`/`finish`); otherwise it
  returns at once and the router moves on. LangGraph checkpoints after every node
  (`durability="sync"`), so at most one Core action lies between two checkpoints.
- **Agent steps** (`plan`, `build`, `review`; M4b `review_pr`, `review_combined`): the node
  performs `StartAgentStep` (start or adopt the run), `ReadOutput` (read, accept or reject
  the output; follow-ups go through `RunManager.send`) or `StepRunEnded`. It never awaits the
  run: a running agent is a `Wait("agent working")`, which the router sends to
  `await_outcome`. **No node holds a worker session** (B4).
- **Gates** (`plan_gate`; M4b `stack_gate`): the node performs `RaiseGate` (one transaction:
  step running + question raised); the operator's wait is `await_outcome`.
- **Core steps** (`freeze`, `validate`, `publish`): the node performs `RunCoreStep`, which
  runs M4's `FreezeStep`/`ValidateStep`/`PublishStep` inline, as M4 does (bounded by M4's
  timeouts: git calls, validation command timeouts, three push and three PR attempts). They
  are Core operations, not worker sessions; their own journals (candidates keyed by step,
  validation attempts, publication ops) make a replay safe (§4). Splitting publication into
  push and PR nodes was considered and rejected (E3): M4's journal already resumes at the
  right operation, and the split would change M4 code for no extra safety.
- **`failure`**: performs `RaiseFailure` (M4's handling of a closed `failed` step with no
  question).
- **`finish`**: performs `Finish` (M4: `finish_delivered` path; M4b: `StackKind.finish`),
  then the router reaches `END` (a terminal `Wait`).

### 2.3 Waits and interrupts (bridge to durable questions)

| option | verdict |
|---|---|
| **A. One interrupt node, `await_outcome`, for every wait** (agent working, capacity, a run's own question, a run failure question, a pending workflow question). Its interrupt payload is ids only: `{"key", "reason", "step_id", "run_id", "question_id"}`. Core events (run idle/stopped, an accepted answer, the queue pump, recovery) kick the engine; the executor resumes the graph **only when Core's wait key changed** (§5.3). | **Chosen (E4).** One mechanism; the durable record of every wait is Core's (the question row, the run row); the interrupt is only the graph's bookmark. |
| B. Interrupt only for operator questions; end the graph run (`END`) on other waits and start again from `START` on the next kick | Rejected: every agent turn would leave a finished graph run; the "where are we" position would be lost between kicks. |
| C. An interrupt per question kind with typed resume values carrying the answer | Rejected: the answer would travel through the graph; Core already applied it (`apply_plan_tx`) and the graph must not be a second channel for it (B6). |

The wait key is `(reason, open step id, its state, its run id, the run's status, the pending
question id, the workflow status)`. It changes exactly when Core recorded something the
graph must react to.

**Resumption** (design question 5): an answer goes through the existing path only
(`POST /api/questions/{id}/answer`, Telegram callbacks, both through
`RunManager.answer` → `WorkflowGuard.answer` = `DeliveryEngine.answer`): Core validates it
(`questions.validate`: kind, actions, plan, by-user only, stale plan versions are 409),
records it and applies its plan in one transaction (`answer_tx` + `apply_plan_tx`), then
`kick(wf)`. The executor sees a changed wait key and resumes the interrupt with
`Command(resume={"cause": "kick"})`. The resume value carries no answer and no authority:
`await_outcome` returns, the router re-reads Core, and the next node does what Core's rows
say. A refused answer (409, 422, the orchestrator) changes no row, so the wait key is
unchanged and the graph is not resumed. A forged resume (a test calling the executor with
any payload) also only re-reads Core.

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

### 2.5 The two graphs

**`deliver/1`** (`DELIVER_V1`), edges declared from M4's `RECIPE` (`workflow/engine.py`):

| from | to (declared) |
|---|---|
| `plan` | `plan_gate` |
| `plan_gate` | `build`, `plan` (request changes) |
| `build` | `freeze` |
| `freeze` | `validate`, `build` (fix-up) |
| `validate` | `review`, `build` (correction or cap) |
| `review` | `publish`, `build` (correction or cap) |
| `publish` | `finish`, `build` (rebuild) |
| every phase node | itself (the next action of the same step), `await_outcome`, `failure`, `finish` |
| `await_outcome`, `START` | any node (an answer can open any step: `retry_step`, `return_to_builder`, `publish_anyway`, …) |
| `finish` | `END` |

**`review_stack/1`** (`STACK_V1`), from M4b's `StackKind` recipe:
`stack_gate → review_pr`; `review_pr → review_pr, review_combined, finish`;
`review_combined → finish`; plus the same `await_outcome`/`failure`/`finish`/`START` rows.
Stack PRs are reviewed one at a time as in M4b (U7); fan-out is a non-goal (E17).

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

## 3. Checkpointer (design question 3)

### 3.1 Decision

| option | verdict |
|---|---|
| **A. The official `AsyncSqliteSaver` (`langgraph-checkpoint-sqlite`) on its own file, `<state dir>/graph-checkpoints.sqlite`, one `aiosqlite` connection for the daemon, opened in the lifespan, WAL, 0600 in the 0700 state dir** | **Chosen (E5).** The roadmap names it; a separate file keeps Core's database and its single writer untouched; the async API matches the daemon. |
| B. The sync `SqliteSaver` called through threads | Rejected: the graph runs under `ainvoke` on the event loop; a sync saver in a thread pool adds a second concurrency model. |
| C. A custom saver writing into Core's database | Rejected: the roadmap requires a separate file; Core's "one writer, one transaction per change" rule would mix with LangGraph's own writes. |
| D. `InMemorySaver` | Rejected: no durability. |

### 3.2 Concurrency with Core

- **Two files, two locks.** Core's `switchboard.db` keeps its single `sqlite3` connection,
  used only on the event-loop thread (M4 rule). The checkpointer uses its own `aiosqlite`
  connection (its own thread) on its own file. A Core `BEGIN IMMEDIATE` never waits on a
  checkpoint write and vice versa.
- **Order within a node: Core first, checkpoint second.** A node's Core transaction commits
  inside the node; LangGraph writes the checkpoint after the node returns (`durability="sync"`:
  the checkpoint is durable before the next node starts). So the checkpoint is never ahead of
  Core. A crash between the two leaves Core ahead; the replay is §4.
- **One invocation per thread at a time.** `DeliveryEngine.advance` holds the per-workflow
  `asyncio.Lock` around `executor.run`, so a thread is never invoked twice concurrently.
  Different workflows' invocations interleave on the loop and share the saver connection,
  which serialises its writes.
- **Every node and the router are `async def`.** LangGraph runs synchronous nodes in a thread
  pool; ours would then touch `core.conn` from a thread, which M4 forbids. A test enforces it
  (E23).
- **No LangGraph `RetryPolicy`**, no parallel branches, no `Send`, no subgraphs (E23).
- **Serializer**: `JsonPlusSerializer(pickle_fallback=False, allowed_json_modules=None,
  allowed_msgpack_modules=None)` (strict msgpack: only LangGraph's own types and the library's
  safe list), and `LANGGRAPH_STRICT_MSGPACK=true` is set in the daemon's environment before
  the import. The file is daemon-owned in a 0700 directory, so a worker cannot write it; the
  strict serializer is defence in depth against the library's known deserialisation risk.

### 3.3 Threads

- `thread_id` = the workflow id (`wf_…`). One thread per workflow, `checkpoint_ns = ""`.
- `graph_threads` (Core table, §8) maps `workflow_id → thread_id, graph, generation,
  position, counters`. Only if a thread's checkpoint cannot be read (a deserialisation error,
  a corrupt row) does the executor start **generation 2** with `thread_id = wf_…:g2` (event
  `graph.thread_reset` with the error); the old thread's rows stay (E6). A missing checkpoint
  (a new file, a restored older file) is not a reset: the graph starts at `START` and the
  router reads Core.

---

## 4. Idempotency and replay (design question 4)

### 4.1 Decision: checkpoints are never authoritative; M4's operation identities are reused, not duplicated

| option | verdict |
|---|---|
| **A. Rely on M4's identities, persisted before dispatch, and prove them under LangGraph replay at every dangerous point** | **Chosen (E7).** Each M4 action already writes its identity in a committed transaction before its external effect and checks it first on every call; a graph replay is "call the action again". |
| B. An M5 `graph_dispatches` journal keyed by (thread, checkpoint, node) | Rejected: a second record of the same intent that would itself need reconciliation against M4's rows; more ways to disagree, no extra safety. |

### 4.2 The identity table (what a replayed node finds)

| action (node) | identity persisted before dispatch | replay finds and reuses |
|---|---|---|
| `StartAgentStep` (plan, build, review, review_pr, review_combined) | the step row (inserted by the previous transition); the run row with `runs.step_id`, created by `RunManager.start_step` before the runtime session starts | `AgentSteps.start` adopts a run carrying the step id (M4 failure mode "adopts a run started before a crash"); `RunManager.recover` resumed the session at startup |
| `ReadOutput` | the step's state and its `step_outputs` rows | a closed step → `decide_for` no longer returns `ReadOutput` → the node does nothing |
| `RaiseGate` | `cas_step_tx(pending → running)` and the question in one transaction; one pending question per workflow (unique index) | the pending question → `Wait` |
| `RunCoreStep(freeze)` | `candidates.step_id UNIQUE` | the candidate of the step |
| `RunCoreStep(validate)` | `validations(candidate_id, attempt)` unique | an interrupted attempt → a fresh attempt (M4 §5.5); a finished one → the next step is open |
| `RunCoreStep(publish)` | `publication_ops.op_key` unique (`push:<slug>:<branch>:<sha>`, `pr:<slug>:<branch>:<base>`), inserted `pending`, set `attempted` in a committed transaction before the call | `succeeded` → reused; `attempted`/`uncertain` → reconcile first (`ls-remote`, `gh pr list --head`), never a blind retry; exactly one PR per branch and base |
| `Finish` (deliver) | `deliver_tx` (CAS, the "PR opened" notice row in the same transaction) | `finish_delivered` is idempotent: closes the task once, posts the recorded notice once, `on_delivered` once (guarded by `intake.delivered`) |
| `Finish` (review_stack) | M4b `StackKind.finish` (freshness, `completed`, `mark_notified_tx`) | M4b's recovery finishes a half-finished completion once |
| `RaiseFailure` | one pending question per workflow | `Wait` |
| `await_outcome` | nothing (no side effect before `interrupt`) | — |
| M4L write-back | M4L's outbox ops derived from rows, unique `op_key` | the outbox pump, independent of the executor |

### 4.3 The dangerous points (each an E2E crash point, §10.2)

| point | Core state at the crash | checkpoint | after restart |
|---|---|---|---|
| R1 agent run dispatched, step not yet `running` | run row with `step_id`, session started | before the node | `RunManager.recover` resumes the run; the node replays; `start` adopts the run; one run |
| R2 output accepted, next step inserted | step `succeeded`, run `done`, next step `pending` | before the node | the node replays: `decide_for` says the next step → no-op; the router goes on; one output |
| R3 candidate frozen | candidate row | before the node | replay finds the step closed; one candidate |
| R4 push dispatched, no receipt | push op `attempted`; the remote branch updated | before the node | `PublishStep` reconciles with `ls-remote`, adopts; one push |
| R5 push receipt, PR not started | push op `succeeded`, no PR op | before the node | replay: push reused, PR created; one push, one PR |
| R6 `gh pr create` executed, no receipt | PR op `attempted`; the PR exists on GitHub | before the node | reconcile lists, adopts our PR at our SHA; one PR |
| R7 PR receipt and `deliver_tx` committed | workflow `delivered`, notice row | before the node | `finish` replays `finish_delivered`: task closed once, notice once; one PR |
| R8 an answer applied | question answered, next step `pending` | at `await_outcome` (interrupted) | recovery kicks; the wait key changed; resume; one next run |
| R9 a crash while the saver stores a node's pending writes (`aput_writes`) | Core committed (a candidate) | the node's writes lost; SQLite rolls back the partial write | the node replays and finds its candidate; as R3 |
| R10 checkpoint file lost or older than Core | any | missing or older | the graph starts at `START` or replays from the older checkpoint; every node is a no-op until the open step; no duplicate effect |
| R11 checkpoint newer than Core (an older Core backup restored with a newer checkpoint file) | older | newer | the router re-reads Core and goes where Core is; one `graph.diverged` may be recorded; effects already on GitHub are adopted by reconciliation (op keys) |

---

## 5. Resumption and kicks (design question 5)

### 5.1 What kicks a workflow (unchanged from M4)

`run_idle` / `run_stopped` (the engine's `RunManager` listener), an accepted answer
(`DeliveryEngine.answer`), the queue pump (`start_waiting_step`), startup recovery
(`DeliveryEngine.recover`, kick-only), the end of an inline Core step (the same `advance`).
M5 adds no new trigger.

### 5.2 `LangGraphExecutor.run(engine, wf_id)`

```text
thread  = graph_threads row (created on first run, in a Core transaction)
snap    = await graph.aget_state(config(thread))          # unreadable → generation + 1
view    = load_view(core, wf_id); action = engine.decide_for(view)
if snap.interrupts:                                        # parked at await_outcome
    if action is Wait and wait_key(view, action) == snap.interrupts[0].value["key"]:
        return                                             # nothing changed: no checkpoint
    input = Command(resume={"cause": "kick"})
elif snap.next:                                            # a node was pending at a crash
    input = None                                           # replay it
else:                                                      # new thread, or ended
    input = initial_state(view)                            # START → router → Core
await graph.ainvoke(input, config, durability="sync", recursion_limit = 2 × 25)
record the position (node, next, interrupt payload, checkpoint id) into graph_threads
```

`GraphRecursionError` (more than 50 node executions in one run) is logged as M4's "did not
settle" and the next kick continues from the checkpoint. Any other exception escaping a node
is a bug: nodes catch `Conflict` (route again) and every other `Exception`
(`engine.fail_unexpected`, which raises the failure question), so only `BaseException`
(cancellation at shutdown, a simulated crash in tests) leaves a node unfinished, which is
exactly the replay case.

### 5.3 Same-wait kicks and capacity waits

A workflow waiting for capacity is kicked every queue tick (10 s, M4 Task 8's
`start_waiting_step`). Under LangGraph each resume writes checkpoints, so (E8):

- the executor returns without resuming when the wait key is unchanged;
- for a LangGraph workflow whose open step is `waiting_capacity`, `start_waiting_step` first
  asks `capacity.select_account(...)` with the step's persona runtime, preferred accounts and
  excluded accounts (the same call `waiting_reason` uses) and the global slot limit; with no
  pickable account it returns `_Waiting(runtime, "account")` without touching the step or the
  graph. With one, it proceeds as M4 does. The Python executor keeps M4's behaviour exactly.

---

## 6. Dependencies (design question 7)

### 6.1 Pins and licences

| distribution | pin | licence (package metadata) | why |
|---|---|---|---|
| `langgraph` | `==1.0.10` | MIT (`License-Expression: MIT`, read from the 1.0.10 wheel) | `StateGraph`, `interrupt`, `Command`, `durability` |
| `langgraph-checkpoint` | `==4.0.1` | MIT (read from the 4.0.1 wheel) | serializer and base saver; pinned explicitly because it owns the checkpoint format and the strict msgpack allowlist |
| `langgraph-checkpoint-sqlite` | `==` the newest 3.x release whose metadata accepts `langgraph-checkpoint==4.0.1`, recorded by plan Task 1 (expected `3.0.x`) | MIT (checked by the licence guard) | `AsyncSqliteSaver` |

Transitive (resolved into `uv.lock`, each checked by the licence guard against an allowlist of
MIT, BSD-2/3-Clause, Apache-2.0, ISC, PSF-2.0 and MPL-2.0, dual licences accepted when one
side is allowed): `langchain-core`, `langsmith`, `langgraph-prebuilt`, `langgraph-sdk`,
`xxhash`, `ormsgpack`, `orjson`, `aiosqlite`, `sqlite-vec`, `tenacity`, `jsonpatch`,
`jsonpointer`, `packaging`, `requests`, `requests-toolbelt`, `zstandard`, `uuid-utils`,
`typing-extensions` (several are already present through `httpx`/`pydantic`).

**Forbidden distributions** (the guard fails if any is installed in the daemon's
environment): `langgraph-api`, `langgraph-runtime-inmem`, any `langgraph-runtime-*`,
`langgraph-cli`, `langgraph-storage`. Their licence (Elastic-2.0 for `langgraph-api`) or
purpose (a server) is out of scope (B10).

### 6.2 Footprint and safety

- Switchboard imports only `langgraph.graph`, `langgraph.types`,
  `langgraph.checkpoint.serde.jsonplus` and `langgraph.checkpoint.sqlite.aio`, all inside
  `workflow/graph/`, all lazily (a daemon whose import fails keeps running Python
  workflows). An AST test refuses `langchain`, `langchain_*` provider packages, `langsmith`
  and `langgraph_sdk` imports anywhere in `switchboard/`.
- **No telemetry**: the daemon sets `LANGSMITH_TRACING=false`, `LANGCHAIN_TRACING_V2=false`
  in its own environment before the first LangGraph import; acceptance fails if
  `LANGSMITH_API_KEY`, `LANGCHAIN_API_KEY`, `LANGSMITH_ENDPOINT` or `LANGCHAIN_ENDPOINT` is
  set (the fix line says to remove them from `/etc/switchboard/env`). The M5 E2E harness
  installs a socket guard that fails the test on any non-loopback connection.
- `sqlite-vec` is a native extension used by the library's vector store; Switchboard never
  loads it (no `SqliteStore`).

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

### 7.1 Setting

`delivery.executor: python | langgraph` (default **`python`**, E10) and
`delivery.graph_checkpoints: <absolute path> | null` (default `<state dir>/graph-checkpoints.sqlite`).

### 7.2 Admission

`choose_for_admission(engine, kind)` at `draft → active` (M4 `admit_delivery`, which M4L
also uses; M4b `start_stack_review` and `rerun_stack_review`):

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
- Checkpoint format: `langgraph-checkpoint` is pinned exactly; upgrading it is a planned
  change with its own parity run (§12).

### 7.4 Repair: one-way back to Python

`switchboard workflow executor <wf_id> python --config <dir>` (and nothing else) sets a
LangGraph workflow to Python with `set_executor_tx` (CAS `executor = 'langgraph'` → `python`,
`executor_version = NULL`, event `workflow.executor_changed` with `by: operator`), for a
daemon whose LangGraph executor is unavailable (a broken install, a corrupt checkpoint file).
It is safe because graph state is never authoritative: the Python executor decides from the
same rows. The graph thread is kept. Python → LangGraph is refused (E12).

### 7.5 Startup acceptance (E11)

Run in the lifespan before `engine.recover()`, bounded to 10 s, results kept in memory and
recorded as one `executor.acceptance` event (subject `daemon`):

| check | passes when |
|---|---|
| `import` | `langgraph`, `langgraph.checkpoint.sqlite.aio` import |
| `pins` | installed versions equal `deps.PINS` |
| `licences` | the three direct distributions say MIT; no forbidden distribution installed |
| `tracing` | tracing variables false; no LangSmith/LangChain key or endpoint set |
| `checkpoint file` | opens; `setup()` succeeds; `PRAGMA quick_check` is `ok`; mode 0600; owner the daemon user; WAL |
| `self-test` | an in-memory probe graph (aiosqlite `:memory:`, the strict serializer) interrupts, reports `interrupts` in `aget_state`, resumes with `Command(resume=…)`, re-runs the interrupted node from its start, honours `durability="sync"`, and refuses a pickle-tagged payload |

All pass → LangGraph is available for new admissions (when the setting asks) and for pinned
workflows. Any fails → pinned LangGraph workflows wait with the failed check's reason and the
fix; new admissions use Python (§7.2). The doctor runs the same checks.

### 7.6 Rollout

1. Ship M5 with `python` as default. Every M4, M4L and M4b E2E scenario also runs under
   LangGraph in CI with byte-identical artifacts (§10.1).
2. On the host: back up, upgrade, `switchboard doctor` shows `langgraph: PASS` and
   `executor: python (langgraph acceptance passed)`.
3. The operator sets `delivery.executor: langgraph` and restarts. New deliveries and stack
   reviews run on LangGraph; running ones finish where they started.
4. Changing the default to `langgraph` is a later decision, after real deliveries (E10).

---

## 8. Data model: the M5 migration

One additive entry in `core/migrations.py`, version = the next free version after M4b's
(expected **7**: M4 is 4, M4L 5, M4b 6; plan Task 2 reads `MIGRATIONS[-1]`):

```sql
ALTER TABLE workflows ADD COLUMN executor_version TEXT;     -- 'deliver/1' | 'review_stack/1' | NULL (python)
CREATE TABLE graph_threads (
  workflow_id TEXT PRIMARY KEY REFERENCES workflows(id),
  thread_id TEXT NOT NULL UNIQUE,          -- wf_… or wf_…:g<n>
  graph TEXT NOT NULL,                     -- 'deliver/1'
  generation INTEGER NOT NULL DEFAULT 1,
  position_json TEXT NOT NULL DEFAULT '{}',-- {"node", "next", "interrupt", "checkpoint_id", "at"}
  invocations INTEGER NOT NULL DEFAULT 0,
  diverged INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX workflows_executor ON workflows(executor, status);
```

`workflows.executor` already exists (M4 migration 4, default `'python'`). Pre-M5 rows read
`executor_version = NULL`, `executor = 'python'`. New events: `workflow.executor_changed`,
`graph.thread_created`, `graph.thread_reset`, `graph.diverged` (subject `workflow`),
`executor.acceptance` (subject `daemon`). The graph position is updated in place in
`graph_threads` after each invocation (no event per node: the M4 transitions already write
one per change).

Configuration: `DeliverySettings.executor: Literal["python", "langgraph"] = "python"`,
`DeliverySettings.graph_checkpoints: Path | None = None` (absolute when set, like
`validation_log_dir`).

---

## 9. Backup, recovery and doctor (design question 8)

### 9.1 What a consistent backup is

Core is authoritative and the checkpoint file is a resumable cache of graph positions (E7),
so **any pair of backups is restorable**; the best pair has the checkpoint file no newer than
Core's. `switchboard backup --config <dir> --out <dir>` (new, E15):

1. creates `<out>/switchboard-backup-<UTC stamp>/` (0700; a name that exists gets `-2`, …);
2. copies the checkpoint file first, then Core's database, each with SQLite's online backup
   API (`sqlite3.Connection.backup`, safe while the daemon runs in WAL mode; never `cp`);
3. copies the small state files that are not in SQLite as they are (`repos.yaml` under the
   state dir on a server, the M4 `publication/` bodies); the gh dir and accounts are not
   copied (their own logins; re-login is the recovery);
4. writes `manifest.json`: Switchboard version, schema version, LangGraph pins, each file's
   size and sha256, the order taken, the daemon user.

Backups are never pruned by Switchboard.

### 9.2 Restore (deploy README)

Stop the daemon; move the current `switchboard.db*` and `graph-checkpoints.sqlite*` aside
(rename with a stamp; never delete); copy the backup's two files in; start. Recovery
re-derives everything from Core (M4 §12): LangGraph threads continue from their checkpoint or
from `START`; publication reconciles against GitHub (an effect made after the backup is
adopted through its op key, never repeated). The E2E scenario §10.2 (`m5_checkpoints`)
restores an older pair mid-delivery and proves one PR.

### 9.3 Doctor lines (new)

| line | PASS | WARN / FAIL (with `fix:`) |
|---|---|---|
| `langgraph` | imports; pins equal; licences MIT; no forbidden distribution | FAIL: the mismatch; `fix: uv sync --frozen --no-dev` (or the offline steps) |
| `langgraph tracing` | tracing off, no keys | FAIL: the variable; `fix: remove it from /etc/switchboard/env` |
| `graph checkpoints` | file 0600, daemon-owned, `quick_check` ok, size | FAIL: corrupt → `fix: stop the daemon, move <file> aside (threads restart from Core), start`; WARN above 1 GB |
| `executor` | the setting and what new deliveries get | WARN: `langgraph` requested but unavailable (the failed check) |
| `graph threads` | every active LangGraph workflow has a thread; every pinned graph version is in this build | WARN: `diverged > 0` (names the workflows); FAIL: a pinned version missing → `fix: switchboard workflow executor <wf> python` |

### 9.4 Growth

Each node execution adds one checkpoint of a few KB (ids only). A delivery with five
correction cycles is in the low hundreds of checkpoints; same-wait kicks add none (§5.3).
Nothing is pruned in M5 (never delete); the doctor reports the size; pruning is a later,
operator-approved decision (E22).

---

## 10. Observability (design question 8, continued)

- **API**: `TaskDetailOut.delivery` (M4's `DeliveryOut`) gains `executor: ExecutorOut`
  (`name`, `version`, `reason`, and for LangGraph `thread_id`, `node`, `next`, `waiting_on`
  `{reason, step_id, question_id}`, `invocations`, `diverged`, `updated_at`), read from Core
  (`graph_threads`), no checkpoint read. M4b's stack-review read model gains the same field.
  `GET /api/workflows/{id}/graph`: the static spec (nodes, declared edges), the position, and
  the last 50 checkpoints from `aget_state_history` (node, step id, checkpoint id, time). `GET
  /api/executor`: the setting, what new admissions get and why, the acceptance results, the
  checkpoint file's size.
- **Dashboard**: the task timeline header shows an executor chip ("Python" or "LangGraph ·
  deliver/1 · at review · waiting: agent working"); a collapsible graph panel lists the
  phases in recipe order with the current node highlighted and `await_outcome`'s reason; on a
  phone it is a vertical list. Settings shows the executor setting and the acceptance table.
  A non-zero `diverged` shows a warning badge.
- **Telegram**: nothing new (B12, E20).

---

## 11. E2E scenarios (design question 9; written first)

Harness: M4's `World` (and M4L's and M4b's `World` subclasses) gains `executor="python" |
"langgraph"` (default from `SWITCHBOARD_E2E_EXECUTOR`, else `python`), the M5 crash hooks
(`SimulatedCrash(BaseException)` raised by a `CrashingSaver` around the real saver before a
chosen checkpoint is written, by the fake `gh` after it performed a create, by the git push
wrapper after the remote moved, or by a patched transition after it committed), the socket
guard, and a companion artifact writer. A crash is: the hook raises, the kicked `advance`
task dies with nothing else written, then `World.restart()` rebuilds the app on the same
state dir, config, checkpoint file, bare remote and fake `gh` state (M4 Task 18's restart).
Each scenario writes a deterministic `tests/e2e/artifacts/m5_*.e2e.json` (ids and SHAs
aliased by `Transcript`), rewritten only with `SWITCHBOARD_UPDATE_ARTIFACTS=1`.

### 11.1 Parity

Every M4 (`test_m4_*.py`), M4L (`test_m4l_*.py`) and M4b (`test_m4b_*.py`) scenario runs a
second time with `SWITCHBOARD_E2E_EXECUTOR=langgraph` and must produce **the same committed
artifact byte for byte** (the artifacts record Core-visible facts: steps, candidates,
validations, receipts, verdicts, ops, PRs, Telegram texts, Linear write-backs, stack
findings; never the executor). Under LangGraph each also writes a companion
`artifacts/m5_graph/<name>.graph.e2e.json`: the ordered distinct `(node, step alias, action)`
list, the interrupts, `diverged: 0`, `outbound_connections: []`. `test_m5_parity_smoke.py`
runs the M4 happy path and the M4b correct-stack scenario under LangGraph inside the default
single-pass suite.

### 11.2 M5 scenarios

| # | scenario (`test_m5_*.py`) | proves | artifact |
|---|---|---|---|
| 1 | **restart points**: one world per point R1-R9 (§4.3): crash, restart, finish; per point: runs started per step, outputs accepted, candidates, push updates on the bare remote (reflog), PRs in the fake `gh`, "PR opened" rows, final status | B5, B9 | `m5_restart_points` |
| 2 | **executor pinning**: admit A under `python`; restart with `delivery.executor: langgraph`; admit B; a draft C created before the change and admitted after → LangGraph; restart mid-review; A finishes without a graph thread; B and C finish with one; one PR each; a world whose LangGraph import is broken at restart: B waits with the reason, A finishes, a new D is admitted under Python with the reason; `switchboard workflow executor B python` → B finishes under Python, one PR | B7, §7 | `m5_executor_pinning` |
| 3 | **question bridge**: the plan gate parks the graph at `await_outcome` with the question id; a stale approve (409), an orchestrator answer and a forged resume leave the position and the checkpoint count unchanged; Approve resumes and starts one build run; the cap question's `one_more_cycle`, `manual` (task becomes a draft, thread ends) and `cancel` under LangGraph | B6, §2.3 | `m5_questions` |
| 4 | **checkpoints and backup**: (a) the checkpoint file moved aside while stopped → threads restart from `START`, one PR, no duplicate; (b) a corrupt checkpoint row for one thread → generation 2, the old thread kept, one PR; (c) a corrupt file → acceptance fails, B waits, doctor `graph checkpoints` FAIL with the fix, repair to Python finishes it; (d) `switchboard backup` mid-delivery, the delivery continues to push, the older pair is restored → one push, one PR (adopted), manifest checked | B8, §9 | `m5_checkpoints` |
| 5 | **capacity under LangGraph**: a review waiting for a cooling Codex account for three simulated hours of ticks writes no checkpoint while nothing changes; the review starts when the cooldown ends | E8 | `m5_capacity` |
| 6 | **stack review under LangGraph**: M4b's three-PR stack: `stack_gate` (agent config), `review_pr` ×3, `review_combined`, finish; a restart between `review_pr` 2's output acceptance and its checkpoint; `forbidden_gh_calls == []`, `remote_refs_unchanged: true` | B2, M4b | `m5_stack_graph` |

**Browser flow** (`tests/e2e/m5_server.py` + `web-ui/e2e/m5.spec.ts`): a LangGraph delivery
reaches review; the task page shows the executor chip and the graph panel at `review` /
waiting; Settings shows the acceptance table; screenshot `m5-graph.png`; artifact
`m5_browser.e2e.json`.

**Live checklist** (opt-in, recorded in the execution record): on the host after the deploy,
`switchboard doctor` lines `langgraph`, `langgraph tracing`, `graph checkpoints`, `executor`;
`switchboard backup` against the real state dir; one real LangGraph delivery to a scratch
repo with a daemon restart while the review runs.

---

## 12. Risks

| risk | mitigation |
|---|---|
| The dependency weight (`langchain-core`, `langsmith` and ~15 wheels) for a thin graph | Lazy imports confined to `workflow/graph/`; AST guard against LangChain imports; tracing forced off; licence guard; Python stays the default and the fallback |
| LangGraph semantics change (interrupt replay, `durability`, `aget_state` shape) | Exact pins for `langgraph` and `langgraph-checkpoint`; `tests/test_langgraph_contract.py` pins every behaviour M5 relies on; the startup self-test runs it on the host; parity E2E before any pin change |
| The checkpoint deserialiser is an attack surface | Daemon-only file in a 0700 dir; strict msgpack allowlist; no pickle; ids-only state |
| Graph and Core diverge | The router follows Core; divergence is an alarm (event, doctor, dashboard) and every artifact asserts zero |
| Checkpoint growth with nothing pruned | Same-wait kicks write nothing; capacity pre-check; doctor size line; pruning later |
| M4/M4L/M4b land with different names | "The code wins"; M5 starts after they merge; the plan names each seam and its intent |
| Parity runs double CI time | Parity is a separate CI job; the default suite runs the parity smoke and the M5 scenarios |
| A broken LangGraph install strands pinned workflows | Startup acceptance, doctor fix lines, the one-way repair to Python |
| Little immediate user value | Accepted: M5 is the executor seam and durable graph position the roadmap asks for; later graph features (parallel review, richer recipes) build on it |

---

## Decisions made unattended — review

The operator was asleep and authorised an unattended run. Each decision below was made with
the simplest safe default; the alternatives considered are listed so the operator can
overturn any of them in review.

| # | decision | alternatives considered | where |
|---|---|---|---|
| E1 | **One engine, pluggable executors**: `DeliveryEngine` keeps the guard, answers, failures and performers; `advance` delegates to `PythonExecutor` (M4's loop, moved) or `LangGraphExecutor` by `workflows.executor`; graph nodes call `engine.decide_for` and `engine.perform` | (b) a separate `GraphEngine` and guard (needs a dispatcher anyway); (c) nodes re-implementing phases (duplicated logic) | §1 |
| E2 | **Row-routed phase graph**: nodes per recipe phase; the router reads Core; the recipe topology is an alarm, not a gate | (b) graph-authoritative edges (two sources of truth); (c) one loop node (no phase position) | §2.1, §2.6 |
| E3 | **One Core action per node; Core steps inline** (freeze, validate, publish run inside their node as in M4) | (b) separate push and PR nodes; (c) background validation resumed by an event (changes M4 step code) | §2.2 |
| E4 | **One interrupt node `await_outcome` for every wait**, ids-only payload; answers never travel through the graph | (b) interrupts only for questions, `END` otherwise; (c) typed interrupts carrying answers | §2.3 |
| E5 | **Official `AsyncSqliteSaver` on `<state dir>/graph-checkpoints.sqlite`**, one connection, WAL, 0600, strict msgpack serializer, `durability="sync"` | (b) sync saver in threads; (c) a saver in Core's DB; (d) in-memory | §3 |
| E6 | **Thread id = workflow id**; a new generation (`wf_…:g2`) only when a checkpoint cannot be read; old threads kept | (b) a thread per step; (c) a fresh thread per kick | §3.3 |
| E7 | **Checkpoints are never authoritative; M4's operation identities are reused**, not duplicated by an M5 journal | (b) a `graph_dispatches` journal | §4 |
| E8 | **Same-wait kicks are no-ops; capacity pre-check for LangGraph waiting steps** | (b) resume on every kick (checkpoint churn every 10 s) | §5.3 |
| E9 | **Executor and graph version fixed at admission (`draft → active`)**, pinned for the workflow's life; `GRAPHS` keeps every shipped version | (b) at draft creation; (c) re-chosen per step | §7.2, §7.3 |
| E10 | **Default executor `python`**; `delivery.executor: langgraph` is opt-in; when it is unavailable, new admissions use Python with the reason recorded | (b) default `langgraph` (first real use of a new library while unattended); (c) refuse admission when LangGraph is unavailable (blocks deliveries over an optional executor); (d) percentage rollout (one operator, low volume) | §7.1, §7.2, §7.6 |
| E11 | **Acceptance = startup checks** (import, exact pins, licences, forbidden dists, tracing, checkpoint integrity, an in-memory interrupt/resume self-test), on top of the CI parity runs | (b) an operator-written flag file; (c) live shadow execution of both executors (would double effects or need a dry-run mode M4 does not have) | §7.5 |
| E12 | **One-way repair `switchboard workflow executor <wf> python`** | (b) no repair (a broken install strands deliveries); (c) automatic fallback mid-flight (silently breaks pinning) | §7.4 |
| E13 | **Pins** `langgraph==1.0.10`, `langgraph-checkpoint==4.0.1`, `langgraph-checkpoint-sqlite==` newest 3.x compatible (recorded by Task 1); licence allowlist; forbidden server distributions; no LangChain imports | (b) version ranges (format drift); (c) a home-made checkpointer (drops `aiosqlite`/`sqlite-vec` but diverges from the roadmap) | §6 |
| E14 | **Offline install through a wheelhouse** built on a matching machine; the online `uv sync --frozen` path unchanged | (b) vendoring wheels in the repo (size, licences in git) | §6.3 |
| E15 | **`switchboard backup`**: SQLite online backup, checkpoints first then Core, manifest with sha256, never pruned; restore = move current aside, copy back, start | (b) `cp` of live files (unsafe with WAL); (c) Litestream or another replicator (a service and a dependency) | §9 |
| E16 | **Observability from Core**: `graph_threads` position updated after each invocation (no per-node events), `DeliveryOut.executor`, `/api/workflows/{id}/graph`, `/api/executor`, a chip and panel on the dashboard | (b) an event per node (noise in the timeline); (c) reading checkpoints on every task page load | §10 |
| E17 | **Stack review graph with sequential `review_pr`**, same builder | (b) parallel PR reviews with `Send` (changes M4b's one-open-step model and capacity behaviour) | §2.5 |
| E18 | **Parity = the M4/M4L/M4b scenario suites re-run under LangGraph against the same committed artifacts**, plus companion graph artifacts | (b) separate M5 copies of every scenario (drift); (c) comparing event logs (too executor-specific) | §11.1 |
| E19 | **Crashes simulated in-process** (`SimulatedCrash` from hooks, then `World.restart()`) | (b) a subprocess daemon killed with SIGKILL (slower, flaky timing; kept for the live checklist) | §11 |
| E20 | **No new Telegram messages and no new operator questions**; divergence and acceptance failures surface on the dashboard and in the doctor | (b) a Telegram notice on divergence (noise; nothing for the operator to decide) | §2.6, §10 |
| E21 | **Migration version = the next free after M4b** (expected 7) | — | §8 |
| E22 | **Checkpoints are never pruned in M5**; the doctor reports size | (b) keep the last N checkpoints per thread (a deletion the operator has not approved) | §9.4 |
| E23 | **Nodes and router are `async def` only; no `RetryPolicy`, parallel branches, `Send` or subgraphs** | (b) allow sync nodes (they run in threads and would touch Core's connection) | §3.2 |
| E24 | **The backup excludes the gh dir and account logins** (re-login is their recovery) | (b) include them (credentials in backup directories) | §9.1 |

## Open questions for the operator

None block the plan. In review, the operator may want to revisit E10 (the default executor),
E15/E24 (what a backup contains) and E22 (checkpoint pruning).
