# Switchboard M4R: stall recovery, caps and hook policy (design)

Status: design, written unattended (2026-10-05) on branch `switchboard-m4r-plan` off `main`
(`7b289eb`, M4b merged). It builds on M4S (security hardening), which is being built now.
Every product decision taken without the operator is listed in "Decisions made unattended —
review" with its alternatives. The implementation plan is
[`plans/2026-10-05-switchboard-m4r-stall-recovery.md`](../plans/2026-10-05-switchboard-m4r-stall-recovery.md).

Inputs:
- follow-up 006 (this milestone), with the outside reviewer's **binding hook policy**
  (H1-H4 below);
- the stall-detector and work-report parts of follow-up 001, and the Symphony lifecycle
  mapping of follow-up 011;
- the read-only audit of `switchboard-m4b` at `5b4ad16`, section B, rows 7-10 (kept in the
  session scratchpad as `ro2-audit.md`; quoted below as **A-7 … A-10** with their file:line
  evidence);
- the operator's scope for M4R (2026-10-05), O1-O6 below;
- the code on `main` at `7b289eb` (identical to `origin/switchboard-m4b` at `97b6fa6`) and the
  M4S spec and plan.

Paths: `sb/` = `switchboard/src/switchboard/`, `dep/` = `switchboard/deploy/`. "Server" means
server mode (`worker_user` = `sbworker`, `codex_worker_user` = `sbcodex`). "Laptop" means no
worker users.

**Once M4S lands, its code wins over the names used here.** The plan says where to look.

## Goals

1. A run that stops making progress is noticed by Core **while it happens**, from signals Core
   measures itself, never from the agent's own story.
2. A long, quiet but legitimate command (a 25-minute test suite) is never a stall.
3. The first stall of a step is recovered without the operator: the run is stopped and the step
   restarts once, in the same worktree, from a checkpoint.
4. The second stall asks the operator **one** question: continue, scrap or take over. It names
   the recorded cause and the one action most likely to unblock it.
5. Every task has a wall-time cap and a token and cost cap. Usage from both runtimes is
   recorded. Reaching a cap asks the operator; nothing ever stops silently.
6. Repo lifecycle hooks are fatal or non-fatal per hook, with the reviewer's defaults. Hooks live
   only in operator config, and an agent can never register or change one.

## Non-goals

- The full work report and the periodic digest of follow-up 001 (completed, slow, blocked,
  issues). M4R records the facts the digest will read (stalls with causes, usage, caps, hook
  runs) and shows them per task. The digest, its timing and its Telegram summary stay in 001.
- Per-repo or per-persona caps. Caps are per task, from settings. A per-repo override is a
  follow-up.
- A quota scheduler across accounts (follow-up 007). M4R only names a usage limit as a stall
  cause and offers the existing "retry on another account".
- Changing how validation runs. Required and optional checks keep M4's semantics; M4R only
  states them in the hook policy (§9.2).
- Networked hooks. Workspace hooks run in the validation sandbox, offline, as M4S keeps
  validation (§9.4).
- Dashboard pages beyond one task card and one run line (§12).

## Operator scope (binding, 2026-10-05)

| # | scope |
|---|---|
| O1 | **Heartbeat.** Core measures a heartbeat per run from the last tool call, the last git change in the worktree and the last output. Thresholds are settings. A long, quiet but legitimate command must not count as a stall: use running-tool state and process liveness. |
| O2 | **First stall.** Record a stall event, stop the run, restart once in the same worktree. The checkpoint prompt is the approved plan, the current diff and the last step's context. |
| O3 | **Second stall.** One Telegram/dashboard question: continue / scrap / take over. Record the cause. |
| O4 | **Caps.** Wall time and tokens/cost per task. Record usage from both runtimes (today it is discarded). A cap reached raises a question and never stops silently. Reuse M4's cap-question pattern. |
| O5 | **Hook policy.** Repo setup and teardown hooks get a fatal/non-fatal flag with the reviewer's defaults. Hooks live in operator config behind the agent-config gate; agents cannot register them. |
| O6 | **001, the parts that fit.** The stall notice carries the recorded cause and the one action that unblocks it. The full digest stays in 001. |

**Outside reviewer's hook policy (binding, follow-up 006, 2026-10-05):**

| # | rule |
|---|---|
| H1 | Configured per hook: each hook says whether it is fatal or non-fatal. |
| H2 | Fatal by default: anything lifecycle-critical, or that mutates git or gates a merge: workspace setup, checkout, required tests, the push/PR step. A failed fatal hook fails the run. |
| H3 | Non-fatal by default: side effects that may fail without killing the task: notifications (Telegram, Slack), metrics, optional lint. A failure is recorded and the run continues. |
| H4 | No agent-registered hooks. Agents can never register or change hooks. Hooks live in operator config, behind the agent-config gate. |

## What exists today (audit section B)

| row | today | gap |
|---|---|---|
| A-7 heartbeat | `runs.last_activity_at` is touched on every stream message, tool call and agent message (`sb/core/service.py:535-557`; Claude `sb/runtimes/claude.py:269-271`; Codex `sb/runtimes/codex.py:620`). `check_stalls` runs every 10 s tick (`sb/app.py:336`) and fails `running` runs idle for `stall_minutes` (20, `sb/config.py:361`) with `error_kind="stalled"` (`sb/core/runs.py:1699-1710`). | Liveness is "any message", not progress. No git signal. A 25-minute silent test suite is a false stall. A model looping on tool calls with no diff is never stalled. No counter. |
| A-8 restart | A **daemon restart** resumes every `running` run by session id with `RESTART_PROMPT` (`sb/core/runs.py:543-574`). Operator `retry` resumes the same session. `retry_step` rebuilds a step and a build resumes its last session or hands off with a summary (`sb/workflow/engine.py:316-345`, `sb/workflow/agent_steps.py:390-424`). | Nothing restarts after a stall: it always waits for the operator. No checkpoint. A fresh session gets no "plan + diff so far". |
| A-9 question | Every run failure (a stall included) raises a run `failure` question (`retry`/`stop`, `sb/core/runs.py:1119-1145`). A stopped step then raises the workflow failure question (`retry_step`/`manual`/`cancel`, `sb/workflow/engine.py:84`). | It fires on the **first** stall. Reaching manual or cancel takes **two** questions. The question does not say what stalled or why. |
| A-10 caps | Count caps exist: correction cycles 5, output retries 2, fix-ups 2, rebuilds 2 (`sb/config.py:146-153`). Timeouts exist for validation, snapshots, wakes and routine answers. | No per-task wall clock, token or cost cap. Claude `ResultMessage.usage`/`total_cost_usd` are dropped (`sb/runtimes/claude.py:284-289`). Codex token usage is ignored (`sb/runtimes/codex.py:639`). Nothing is recorded per run. |

Hooks today: Switchboard runs no lifecycle hooks of its own. A repo's agent-CLI hooks
(`.claude/settings.json`, `.codex/hooks.json`, `.codex/config.toml [hooks]`) are detected and
described (`sb/core/agent_setup.py:204-224`, `:342-383`) and load in the CLI. A change to them
in a candidate goes through M4's agent-config gate before any **reviewer** loads them. The
build worktree itself is not covered: a builder that writes a hook into
`.claude/settings.json` has it loaded by the **next** build session in that worktree (a
correction cycle, a retry, a daemon-restart resume, and an M4R restart). §10 closes this.

## Decisions made unattended — review

Each row is a decision the operator did not make. The pick is the simplest safe option. The
alternatives are what the operator might prefer. Rows marked **(root)** change what the
operator installs as root. The others are code or settings and are cheap to change later.

| # | question | pick | alternatives considered | where |
|---|---|---|---|---|
| R1 | What is a stall? | Six Core-measured causes, evaluated every tick: `silent` (no output, no tool call, no worktree change and no tool running), `tool_hung` (a tool running with its process tree idle on CPU), `tool_overrun` (a tool running past a hard limit), `session_gone` (the agent process died mid-turn), `no_progress` (build runs: tools and output continue but the worktree has not changed), `tool_loop` (the same few tool calls repeated). A seventh label, `usage_limit`, replaces the cause when the run's account is limited at that moment. | (b) one "no message for N minutes" timer (today): misses loops, false-positive on long tests; (c) ask the agent for a progress report: the agent's own story, which 001 rules out. | §3 |
| R2 | How is a long quiet command told from a hang? | **Running-tool state plus process liveness.** While a tool is open (started, not finished) and the agent process is alive, the run is not `silent`. The tool is `tool_hung` only when its process tree has used **no CPU** for `tool_idle_minutes` (15), and `tool_overrun` past `tool_max_minutes` (90) whatever the CPU. If CPU cannot be measured on the host, only `tool_overrun` applies. | (b) a list of known-slow commands (`pytest`, `npm test`): matches agent-written command strings; (c) a longer silent timeout: delays every real stall. | §3.3 |
| R3 | How is "git changed" measured? | The daemon hashes `git status --porcelain=v2 -z --untracked-files=all` plus `HEAD` plus the size and mtime of each dirty path, every `git_probe_seconds` (60), with M4's pinned read-only git env. Build runs only. | (b) a filesystem watcher (inotify/FSEvents): a new dependency per platform, and noisy on caches; (c) count commits only: a builder edits for a long time before committing. | §3.2 |
| R4 | Default thresholds | `silent_minutes` 20 (today's `stall_minutes`, which stays the default source); `no_progress_minutes` 45 of agent time, open-tool time excluded; `tool_loop`: the last 12 tool calls have at most 2 distinct (tool, summary) pairs and no worktree change; `tool_idle_minutes` 15; `tool_max_minutes` 90; `session_gone_seconds` 120; `git_probe_seconds` 60. | Shorter thresholds: more false stalls on slow repos. Longer: the overnight run's lesson (ledger lesson 2) says stalls cost more than slow tasks. All are settings. | §3.4 |
| R5 | Restart: resume the session or start a fresh one? | **A fresh session** with a Core-composed checkpoint prompt, every cause. The old session id is recorded on the stall row. | (b) resume the same session (what a daemon restart does): keeps context, but a looping or confused context comes back with it; (c) resume for infrastructure causes (`silent`, `session_gone`), fresh for model causes (`no_progress`, `tool_loop`): two paths to test for a small saving. | §5 |
| R6 | What counts as "the second stall"? | Per **step lineage**: a stalled step and the restart step it produced share a lineage (the first step's id). The first stall in a lineage restarts; every later one asks. A later, different step (the next correction cycle) starts a new lineage. Manual runs: per run. | (b) per task: a stall in the plan step would use up the build's restart; (c) per run: an M4 retry creates a new run, so a lineage would never reach two. | §5.1 |
| R7 | How does a step restart? | Core closes the stalled step `failed` (error `stalled`) and inserts the next step of the same kind with purpose **`restart`** in one transaction, with no question. Its input is the stalled step's input plus `restart: {stall_id, lineage, cause}`. The build restart reuses the build worktree. A plan or review restart gets a fresh detached checkout at the same SHA (M4 never reuses one). | (b) apply the existing `retry_step` plan entry automatically: `retry` resumes the last build session, the opposite of R5; (c) keep the step open and swap its run: breaks M4's one-run-per-attempt records. | §5.2 |
| R8 | Is the operator told about the first stall? | **Yes**, one Telegram notice without buttons and a dashboard line: what stalled, the cause, "restarted once from the checkpoint". `heartbeat.notify_first_stall` (default true) turns it off. | (b) silent until the second stall: the overnight run is the case where the operator wanted to know as it happened (001). | §6.1 |
| R9 | The second-stall question | **One workflow question** with three actions, labelled for stalls: `retry_step` "Continue (restart from checkpoint)", `cancel` "Scrap the delivery", `manual` "Take over". No run question is raised before it. Its body carries the cause, the evidence and the recommended action, which is listed first. A stack review (M4b) offers Continue and Cancel only (its kind filter). | (b) keep M4's two questions (run, then workflow): the audit's A-9 gap; (c) new action ids `continue`/`scrap`/`take_over`: the engine already applies the three it has. | §6.2 |
| R10 | What does "Continue" do, and after it? | Another restart from a fresh checkpoint, with the operator's optional note. The lineage keeps counting, so the next stall asks again. Never a second automatic restart. | (b) Continue resumes the stalled session: R5's reasons. | §6.2 |
| R11 | The "one action that unblocks it" | A fixed table from cause to action and sentence (§6.3), filled from recorded facts only. For `usage_limit` it is "retry on another account" when another account is free, else "wait until <reset>". | (b) let the orchestrator suggest the action: an LLM's story, and the orchestrator may not answer failure questions anyway. | §6.3 |
| R12 | What does the wall-time cap measure? | **Agent time**: the sum of the time any run of the task is `starting` or `running`. Time waiting for the operator, for capacity or between steps is not counted. | (b) calendar time since admission: an operator who answers the plan gate in the morning would hit the cap overnight; (c) per step: a cap per step type multiplies the settings. | §7.2 |
| R13 | Which tokens and which dollars? | **Tokens** = uncached input + output + cache writes, from both runtimes. Cache reads are recorded but not counted. **Cost** = Claude's reported `total_cost_usd`, taken as a running total per connection and turned into deltas (reset on `ConversationResetMessage`). Codex reports no cost: its cost is estimated only when `budget.codex_usd_per_mtok` is set; otherwise the task's cost is marked **incomplete** and the dashboard says so. | (b) a built-in Codex price table: prices change and subscription accounts have no per-token price; (c) count cache reads: a long build would hit any token cap through cheap reads. | §7.1 |
| R14 | Default caps | On by default: `max_task_minutes` 180, `max_task_tokens` 20 000 000, `max_task_cost_usd` 60. `extend_percent` 50. These are guesses: usage was never recorded before M4R. The execution record lists real usage of the first deliveries, and the operator tunes them. | (b) off by default: the cap the operator asked for would not exist on an upgraded server; (c) tight caps: spurious questions before any data exists. | §7.3 |
| R15 | What happens at a cap? | The run is **interrupted** (graceful turn interrupt), then stopped, and the step fails with the **cap question**, the M4 pattern: `extend_budget` (raise the reached cap by `extend_percent`, then restart from the checkpoint), `publish_draft` (when a candidate exists), `manual`, `cancel`. A step that would **start** over a cap raises the same question instead. A manual run gets a run question: `retry` (extend and continue) or `stop`. | (b) a notice only, the run keeps going: that is not a cap; (c) wait for the turn to end: a Claude turn can run for an hour. | §7.4 |
| R16 | Where do hooks live? | **Operator config only.** Workspace hooks per repo in `repos.yaml` (`hooks:`), event hooks in `switchboard.yaml` (`hooks.events:`). Switchboard never reads a hook from a repo file, an API body or an orchestrator tool. `repos.yaml` writes through the API and CLI (`repo add`) refuse a `hooks` key. | (b) a committed `.switchboard/hooks.yaml` read from the default branch: operator-merged, but one PR away from an agent writing it; (c) hooks in the database, edited in the dashboard: one more write surface to protect. | §9.1 |
| R17 | Phases and defaults | Workspace phases `after_create`, `before_run`, `before_publish` are **fatal** by default; `after_run`, `before_remove` are **non-fatal**. Event hooks are **non-fatal** by default. Core's own checkout and push/PR are fatal and not configurable. Validation `required: true` checks gate the merge and `required: false` checks are advisory, unchanged from M4. | (b) every hook fatal by default: a broken Slack webhook would stop deliveries; (c) every hook non-fatal: a failed setup would let a build run on a broken workspace. | §9.2 |
| R18 | **(root)** Where do workspace hooks run? | In the **validation sandbox, offline**, with the build worktree writable: on servers `check-worker` gains a `hook` mode that accepts the build worktree (`<worktrees>/<repo>/<task>`) instead of a check checkout; on laptops the daemon's own bwrap/sandbox-exec runner. Same masks, same fixed env, no network (M4S E4). | (b) as the daemon user: runs repo code (Makefiles the builder edited) with the daemon's secrets; (c) inside the builder's network namespace with the repo's egress hosts: new root code for a case nobody asked for; dependency fetching stays the builder's job. | §9.4 |
| R19 | Event hooks | Run as the daemon user, from an absolute path outside every agent-writable directory, with a fixed env and a JSON payload of Switchboard-written fields only on stdin (no agent text, Linear titles replaced by `agent_title`). Timeout 30 s. `fatal: true` is allowed only for events of an open step (`stalled`, `cap_reached`, `question`); for terminal events (`delivered`, `cancelled`, `failed`) it is a config error. | (b) run them in the sandbox: a notifier needs the network and its own token; (c) no event hooks: H3 names notifications and metrics as hooks the operator expects. | §9.5 |
| R20 | A builder-written agent-CLI hook | Before every start or resume of a run in a **build worktree**, Core compares the hook definitions in the worktree's `.claude/settings.json`, `.claude/settings.local.json`, `.codex/hooks.json` and `.codex/config.toml` with those of the base commit (or with a set the operator allowed for this task). A difference refuses the start with a `hook_config` workflow question: `restore_hooks` (Core restores those files from the base commit, then the step goes on), `allow` (the operator registers them for this task), `manual`, `cancel`. | (b) refuse with no way forward but manual: a legitimate hook change in the product would block every correction cycle; (c) start the CLI with all hooks disabled: the CLI flag that does it may also turn off Switchboard's own `PreToolUse` policy hook (M4S); (d) gate at publication only (M4): the hook would already have run in the next build session. | §10 |
| R21 | Migration number | **M4b took 7 and M4S takes 8, so M4R takes 9 and M5 moves to 10.** | — | §11 |
| R22 | Where does the heartbeat live? | In memory in the monitor, with a snapshot row per run (`run_heartbeats`) written at most once per git probe and at every stall. A daemon restart resumes from the snapshot. | (b) a column on `runs`: `Run.from_row` takes every column, so a new column touches every reader; (c) memory only: the dashboard and a restart lose it. | §11 |
| R23 | `stall_minutes` | Kept. It is the default of `heartbeat.silent_minutes`. `check_stalls` stays as a thin call into the monitor. | (b) delete it: never delete. | §8 |
| R24 | Which runs get a heartbeat? | Every agent run the RunManager owns: manual runs, plan, build and review steps, stack-review runs. The orchestrator brain is not a run and keeps its 600 s wake timeout. `no_progress` applies to build runs only. | (b) build runs only: a hung reviewer would wait 20 minutes and then fail into two questions, as today. | §3 |
| R25 | How much of 001? | The stall notice and question (cause, evidence, unblock), a per-task **Health** card (agent time, tokens, cost against caps; stalls; hook runs) and `GET /api/tasks/{id}/health`. The digest, its timing and the "slow" analysis stay in 001. | (b) the full work report: a milestone of its own. | §12 |

## The design in one picture

```text
 runtimes (Claude SDK, Codex app-server)
   tool started / finished · output · usage · process pid
        │ RuntimeCallbacks (tool_state, usage)                    tick (10 s)
        ▼                                                            │
 RunManager ──► HeartbeatMonitor ◄── git probe (60 s, build runs) ───┤
                 │  per run: last output, last tool, open tools,     │
                 │  last worktree change, CPU of the process tree    │
                 ▼                                                    │
             verdict: ok | stall(cause, evidence)          BudgetMeter ◄─┘
                 │                                          agent time, tokens, cost per task
                 ▼                                                    │
            StallPolicy                                         cap reached
   lineage count 1 ─► record · stop · restart step (purpose restart, fresh session,
                      checkpoint = approved plan + current diff + last step's context)
                      · notice "restarted once"
   lineage count ≥2 ─► record · stop · ONE question: Continue | Scrap | Take over
                      (cause, evidence, the one action that unblocks it)
                                                                      ▼
                                              cap question: Extend | Publish draft | Take over | Cancel

 hooks (operator config only)
   repos.yaml hooks:      after_create · before_run · before_publish (fatal)   after_run · before_remove (non-fatal)
                          run in the validation sandbox, offline, build worktree writable
   switchboard.yaml hooks.events: stalled · cap_reached · question · delivered · failed (non-fatal)
                          daemon user, absolute operator path, Switchboard-written JSON on stdin
   agent-CLI hooks in the worktree ≠ base commit ─► start refused ─► Restore | Allow | Take over | Cancel
```

---

## 1. Failure modes this design answers

Written first (AGENTS.md). Each line names where it is handled and the scenario that proves it.

| # | failure | handled by | scenario |
|---|---|---|---|
| F1 | The agent process hangs with no output and no tool running | `silent` (§3.4) | 1 |
| F2 | A tool hangs waiting for input or a lock (an editor, a prompt, a dead socket) | `tool_hung`: open tool, no CPU (§3.3) | 2 |
| F3 | A legitimate 25-minute test suite runs silently | open tool + CPU advancing: no stall (§3.3) | 2 |
| F4 | A tool runs forever while burning CPU (an infinite loop in a test) | `tool_overrun` (§3.3) | 2 |
| F5 | The model loops on the same reads or commands | `tool_loop` (§3.4) | 3 |
| F6 | The model keeps working but changes nothing for an hour | `no_progress` (build) (§3.4) | 3 |
| F7 | The CLI exits mid-turn without a result | `session_gone` (§3.4) | 4 |
| F8 | The account hits a usage limit and the run sits | `usage_limit` label, unblock "another account" (§6.3) | 4 |
| F9 | The restart stalls the same way | second stall asks once (§6.2) | 1 |
| F10 | The daemon restarts between the first and second stall | lineage count is in the database (§5.1) | 6 |
| F11 | A restart prompt loses the correction the stalled step was making | the restart recomposes the stalled step's own prompt (§5.3) | 1 |
| F12 | Agent-written text in the checkpoint steers the restart | fenced as data, capped (§5.3) | 1 |
| F13 | A loop burns quota for hours | token, cost and agent-time caps (§7) | 7 |
| F14 | A cap stops work and nobody knows | every cap raises a question; never a silent stop (§7.4) | 7 |
| F15 | Usage is counted twice (running totals summed) or lost at a session reset | per-connection deltas, reset handling (§7.1) | 7 |
| F16 | A broken notifier stops deliveries | event hooks non-fatal by default (§9.2) | 8 |
| F17 | A failed setup hook lets a build run on a broken workspace | `after_create`/`before_run` fatal by default (§9.2) | 8 |
| F18 | A hook runs builder-written code with the daemon's secrets or network | workspace hooks run in the offline validation sandbox (§9.4) | 8 |
| F19 | An agent registers a hook through a repo file, an API body or the orchestrator | operator config only; worktree hook guard (§9.1, §10) | 9 |
| F20 | A builder writes `.claude/settings.json` hooks that load in the next session | worktree hook guard before every build start (§10) | 9 |
| F21 | The heartbeat itself crashes the tick or blocks the event loop | git and process probes in threads, per-run try, bounded (§3.5) | 2, 6 |

## 2. Signals per runtime

### 2.1 Claude (`sb/runtimes/claude.py`, SDK 0.2.162)

| signal | source | today |
|---|---|---|
| output | any message from `receive_messages()` | `activity` |
| tool started | `ToolUseBlock` in an `AssistantMessage` (`id`, `name`, `input`) | `tool_use` (no id) |
| tool finished | `ToolResultBlock` in a `UserMessage` (`tool_use_id`) | ignored |
| usage | `ResultMessage.usage`, `.model_usage`, `.total_cost_usd` | dropped (`:284-289`) |
| connection reset | `ConversationResetMessage` (zeroes the running totals) | ignored |
| rate limit | `RateLimitEvent.rate_limit_info` | ignored |
| process | the SDK transport's child process id | not read |

`total_cost_usd` and `model_usage` are **running totals per connection** (the SDK's own
`ConversationResetMessage` docstring says a reset "zeroes the running totals reported on
subsequent ResultMessage objects (e.g. `total_cost_usd`)"). M4R keeps a segment per
connection: a new segment starts at every `_open` and at every reset message, and each
`ResultMessage` records the delta from the previous one in its segment. `usage` (per query)
is used only when `model_usage` is missing. Live item L1 confirms both.

The pid comes from the transport's child process through one guarded accessor
(`_session_pid`), pinned in a test against the locked SDK version. If the attribute moves,
the accessor returns `None` and only `tool_overrun` applies to open tools (§3.3). On a server
the pid is the `sudo` hop's. Every hop `exec`s, so the CLI and its tools are that pid or its
descendants.

### 2.2 Codex (`sb/runtimes/codex.py`, app-server)

| signal | source | today |
|---|---|---|
| output | every notification | `activity` |
| tool started | `item/started` for `commandExecution`, `fileChange`, `mcpToolCall` (item `id`) | `tool_use` (no id) |
| tool finished | `item/completed` for the same id | item dropped from `session.items` only |
| command output | `item/commandExecution/outputDelta` | `activity` only |
| usage | `thread/tokenUsage/updated` (`tokenUsage.total`, `.last`) | ignored (`:639`) |
| process | the app-server's process group (`CodexRpc._pgid`, one per session) | not read |

Codex reports token totals per thread. M4R records the delta of `total` per thread, with
`last` kept in `raw_json`. Live item L2 pins the field names for codex-cli 0.159.3.

### 2.3 New runtime callbacks

`RuntimeCallbacks` gains two methods, both "never raise", with no-op defaults in the fakes:

```python
async def tool_state(self, run_id: str, tool_id: str, state: Literal["open", "closed"],
                     name: str) -> None: ...
async def usage(self, run_id: str, sample: UsageSample) -> None: ...
```

`WorkerRuntime` gains `session_pid(run_id) -> int | None`. `tool_use` stays as it is, so M4's
timeline and the orchestrator's activity view do not change.

## 3. Heartbeat (O1)

### 3.1 State per run

`HeartbeatMonitor` (`sb/core/heartbeat.py`) keeps, per run in `starting` or `running`:

| field | updated by |
|---|---|
| `last_output_at` | `activity` (any stream message) |
| `last_tool_at` | `tool_state` open or closed |
| `open_tools` | `{tool_id: (name, opened_at)}` from `tool_state` |
| `recent_tools` | the last 12 `(tool, summary)` pairs from `tool_use` |
| `last_git_change_at`, `git_fingerprint` | the git probe (§3.2), build runs only |
| `agent_seconds_since_git` | the tick: elapsed time with no tool open, reset at a git change |
| `pid`, `cpu_seconds`, `cpu_changed_at` | the process probe (§3.3) |

A snapshot is written to `run_heartbeats` at most once per git probe and at every stall
(R22). On daemon start, `running` runs resume their heartbeat from the snapshot with every
clock reset to "now", so a restart never fires stalls by itself. A run that leaves
`starting`/`running` (idle, waiting for a question, done, failed, stopped) drops out of the
monitor; its row stays.

### 3.2 Git probe (R3)

For build runs only, every `git_probe_seconds`:

```text
git -c core.fsmonitor=false … status --porcelain=v2 -z --untracked-files=all
git rev-parse HEAD
stat (size, mtime_ns) of every path the status lists
fingerprint = sha256(HEAD, status bytes, stats)
```

- It uses M4's pinned read-only git env (`worktrees.readonly_git_env`, hooks and fsmonitor
  off, `GIT_OPTIONAL_LOCKS=0`) in `asyncio.to_thread`, with a 20 s timeout.
- A changed fingerprint sets `last_git_change_at` and zeroes `agent_seconds_since_git`.
- A probe that times out or fails is recorded on the heartbeat as `git_probe: failed` and
  counts as "no change". It never stalls a run by itself.
- `.switchboard/` is excluded (`:(exclude).switchboard`), so a run writing only its output
  file is not "progress" for `no_progress`. It is still output.

### 3.3 Open tools and process liveness (R2)

- A tool is **open** from `tool_state(open)` until `tool_state(closed)`. An open tool
  suspends `silent` while the agent process is alive.
- **Process probe** (`sb/core/procprobe.py`): `alive(pid)` and `tree_cpu_seconds(pid)`, the
  user+system CPU of the pid and every descendant.
  - Linux: `/proc/<pid>/stat` for each process whose ppid chain reaches `pid`.
  - macOS: `ps -A -o pid=,ppid=,time=`, run with a 5 s timeout.
  - It runs in a thread at most once per git probe interval, for runs with an open tool
    only.
  - Reading another user's `/proc` entries works unless `/proc` is mounted with `hidepid`;
    doctor checks it (§13).
- With an open tool:
  - CPU advanced since the last probe: `cpu_changed_at = now`; not stalled.
  - CPU flat for `tool_idle_minutes`: **`tool_hung`**.
  - Open for `tool_max_minutes`, whatever the CPU: **`tool_overrun`**.
  - CPU unmeasurable (`None`: no pid, permission, unsupported host): only `tool_overrun`.
- Process gone (`alive` false) while the run is `running`, or the runtime has no session
  for a `running` run (`has_session` false, not opening, not moving), for
  `session_gone_seconds`: **`session_gone`**.

A note on Claude's own limit: Claude's Bash tool kills a foreground command after its
timeout (2 minutes by default, 10 at most unless the operator raises
`BASH_MAX_TIMEOUT_MS`). Long suites usually run with `run_in_background`, and the agent polls
them with `BashOutput`, which is tool activity. Codex commands have no such limit, which is
why the long-command scenario uses Codex. Live item L4 records the real behaviour.

### 3.4 Rules (R1, R4)

Evaluated every tick (10 s) for each run in the monitor, in this order. The first match is
the verdict:

| # | cause | condition |
|---|---|---|
| 1 | `session_gone` | §3.3 |
| 2 | `tool_overrun` | an open tool older than `tool_max_minutes` |
| 3 | `tool_hung` | an open tool with CPU flat for `tool_idle_minutes` |
| 4 | `silent` | no open tool, and `now - max(last_output_at, last_tool_at, last_git_change_at) ≥ silent_minutes` |
| 5 | `tool_loop` | the last `loop_window` (12) tool calls hold at most `loop_distinct_max` (2) distinct `(tool, summary)` pairs, and no git change and no agent text message since the first of them |
| 6 | `no_progress` | build run, `agent_seconds_since_git ≥ no_progress_minutes` |

A verdict carries `cause`, a one-line `detail` written by Core (for example "a Bash command
has run 32 min; its processes used no CPU for the last 15 min"), and `evidence`: the
heartbeat fields, the open tool's name and age, the last three tool names, and the account
state. Tool *summaries* stay in the dashboard; Telegram gets tool names only (§6.4).

**Account enrichment.** If the run's account has an active cooldown, is unusable, or reported
a rejected rate limit (Claude `RateLimitEvent`, Codex rate-limit notification) in the last
`silent_minutes`, the verdict's label becomes `usage_limit`, and the original cause is kept as
`underlying`.

### 3.5 Safety of the monitor itself

- All probes run in threads. SQLite stays on the loop. One run's probe or evaluation error
  is logged and recorded on its heartbeat (`probe_error`); it never stops the tick or other
  runs.
- At most `max_concurrent_runs` probes per tick; a probe still running is not started again.
- A run is judged at most once per tick, and a stall is handled under the run's existing
  question lock, so a stall and an operator action never race.

## 4. What a stall does

```text
verdict = stall(cause)                      (tick)
  └─ StallPolicy.handle(run, verdict)
       ├─ step run:   lineage = stalled step's lineage
       │    count = stalls in lineage (from the DB) + 1
       │    record stall row + `run.stalled` event          ┐ one transaction
       │    stop the run (session closed, reservation released) ┘ (stop is awaited first)
       │    count == 1 and heartbeat.auto_restart:
       │        close step failed("stalled") + insert restart step   (one tx, no question)
       │        notice "restarted once" (R8); event hook `stalled`
       │    count >= 2 (or auto_restart off):
       │        close step failed("stalled") + ONE failure question (R9)
       │        event hook `stalled`
       └─ manual run: lineage = run id; same counting
            count == 1: clear session_id, resume with the manual checkpoint (§5.4)
            count >= 2: run failure question with the stall body (retry | stop)
```

The run's status becomes `failed` with `error_kind="stalled"`, as today, but
`RunManager.failed` is not called for it. M4R calls a new `RunManager.stall_stop(run_id, …)`
that closes the session and records the status with no run question. The step and its
question are the workflow's.

## 5. Restart from a checkpoint (O2)

### 5.1 Lineage and counting (R6)

- `lineage` is the id of the first step in a chain of restarts. A restart step carries
  `input.restart.lineage`. A step without it is its own lineage.
- Count = the number of `stalls` rows with that lineage. It is in the database, so a daemon
  restart between two stalls still asks on the second (F10).
- An operator `retry_step` from a stall question keeps the lineage (its input carries
  `restart`). A `retry_step` from any other failure starts a new lineage.

### 5.2 The restart step (R7)

- Purpose **`restart`** joins `records.PURPOSES`. `steps.purpose` is free text in the schema
  (migration 4), so no migration is needed for it.
- `launch_for`, for purpose `restart`:
  - never resumes a session and never hands off (`resume_session=None`);
  - `preferred_accounts` is the stalled run's account, unless the cause is `usage_limit`,
    in which case no account is preferred;
  - the build restart uses the workflow's build worktree (the same path; M4 keeps it);
  - a plan or review restart uses a fresh detached checkout at the same SHA.
- `before_run` hooks (§9) run before the restart's run starts, and the worktree hook guard
  (§10) runs too. A failure there raises its own question; the stall row records
  `outcome: restart_refused`.

### 5.3 The checkpoint prompt (template `restart-v1.md`)

Core composes it from recorded facts and git. It has four parts:

1. **What happened**, Core-written: "A previous session of this step stopped making
   progress (cause, detail). You are a fresh session. The worktree is as that session left
   it. Do not repeat <last tool name> without a change of approach."
2. **The approved plan**: the plan output the operator approved at the plan gate (its text
   and acceptance criteria), as the build prompt has it today. For a review or plan step,
   the step's own inputs instead.
3. **The current diff**, read by Core in a thread with the pinned read-only git env:
   - `git diff --stat <start_sha>..HEAD`, full;
   - `git status --porcelain=v1`, at most 200 lines;
   - `git diff <start_sha>` (committed and uncommitted), at most 24 KiB, cut at a file
     boundary, with a line saying how much was left out.
   It is fenced as `diff_untrusted`, because the builder wrote it.
4. **The last step's context**:
   - the stalled step's **own prompt, recomposed** from its input: the build prompt, or the
     correction packets for a correction, or the fix-up for a fix-up (F11);
   - the stalled run's last summary or last agent message, at most 2000 characters, fenced
     as `previous_session_untrusted`;
   - the names and summaries of its last 10 tool calls, fenced the same way;
   - the operator's note, when a "Continue" carries one.

Every agent-written part goes through `prompting.fence()` (F12). The template is versioned
and its sha256 recorded with the step, like every M4 prompt.

### 5.4 Manual runs

A manual run has no workflow, no plan and no step. Its first stall:
- records the stall row (lineage = run id);
- stops the session;
- sets `session_id` to NULL (the old id is on the stall row and in the event);
- resumes the run with a checkpoint built from the task's prompt (M4's `build_prompt(task)`,
  which `_deliver` already restates for a fresh session), the current diff of the task
  worktree and the last summary.

Its second stall raises the run `failure` question with the stall body. Its actions are
`retry` (another checkpoint restart, labelled "Continue") and `stop` (labelled "Stop: the
worktree is kept for you"). `requeue` is offered as today.

## 6. Telling the operator (O3, O6)

### 6.1 First stall (R8)

A recorded `core_to_user` message (M4's model, so a daemon restart re-sends it), no buttons:

```text
⏸ Build of "<agent_title>" stalled: a command ran 32 min with no CPU for 15 min (tool_hung).
Restarted once from the checkpoint (plan, 4 changed files). Details: <link>
```

### 6.2 Second stall (R9, R10)

One workflow `failure` question, `error_kind="stalled"`:

```text
⛔ Build of "<agent_title>" stalled again (tool_hung): a command ran 31 min with no CPU for 15 min.
Most likely fix: Take over — the command seems to wait for input or a lock.
[Take over] [Continue (restart from checkpoint)] [Scrap the delivery]
Details: <link>
```

Body:

```json
{"error_kind": "stalled",
 "detail": "...",
 "stall": {"id": "stl_…", "seq": 2, "lineage": "st_…", "cause": "tool_hung",
           "underlying": null, "evidence": {...}, "previous": [{"seq": 1, "cause": "tool_hung"}]},
 "recommended": "manual",
 "actions": ["manual", "retry_step", "cancel"],
 "labels": "stall",
 "plan": {"retry_step": {"next": "build", "purpose": "restart", "input": {...}}}}
```

- `actions` lists the recommended action first. `labels: "stall"` selects the stall labels
  in `action_labels.json` (`stall.retry_step`, `stall.manual`, `stall.cancel`), the way M4b
  selects `review_stack.cancel`.
- The answer is the operator's only (M4's USER_ONLY rule); the orchestrator is refused.
- `retry_step` accepts an operator note, as M4's retry does, and the note goes into the
  checkpoint.

### 6.3 Cause → the one action that unblocks it (R11)

| cause | detail (Core-written) | recommended action | sentence |
|---|---|---|---|
| `silent` | "no output, tool call or change for N min" | Continue | "The session went quiet; a fresh session usually picks up." |
| `tool_hung` | "a <tool> call ran N min with no CPU for M min" | Take over | "The command seems to wait for input or a lock." |
| `tool_overrun` | "a <tool> call has run N min (limit M)" | Take over | "If it is a long suite, raise heartbeat.tool_max_minutes." |
| `session_gone` | "the agent process exited mid-turn" | Continue | "If it repeats, run `switchboard doctor` (account login)." |
| `no_progress` | "N min of tool calls with no change to the worktree" | Continue (with a note) | "Say what to do differently in the note." |
| `tool_loop` | "the last 12 tool calls repeat 2 actions" | Continue (with a note) | "Say what to do differently in the note." |
| `usage_limit` | "<account> is limited until <time>" | Retry on another account / wait | "<other> is free" or "it resets at <time>" |

For `usage_limit`, a step question offers `retry_step` with a plan entry that excludes the
limited account. The sentence names the free account, or the reset time when none is free.
Every value in the table comes from the heartbeat, the stall row or account state, never from
agent text.

### 6.4 What never reaches Telegram

Tool summaries and arguments, file names from the diff, the agent's messages and Linear
titles. Telegram gets the task's `agent_title`, tool **names**, counts, durations, account
aliases and times. The dashboard shows the rest, fenced and escaped as today.

## 7. Usage and caps (O4)

### 7.1 Recording usage (R13)

`UsageSample` (runtime → RunManager → `core/usage.py`):

```python
@dataclass(frozen=True)
class UsageSample:
    segment: str            # one per connection (Claude) or thread (Codex) lifetime
    seq: int                # per segment
    kind: Literal["running_total", "delta"]
    input_tokens: int       # uncached
    output_tokens: int      # reasoning included (Codex reports it separately too)
    cache_read_tokens: int
    cache_write_tokens: int
    reasoning_tokens: int
    cost_usd: float | None  # Claude only; None for Codex
    raw: dict               # the runtime's numbers, for the record
```

- `core/usage.record(run, sample)` turns running totals into deltas against the previous
  sample in the same segment. A total that goes **down** starts a new segment (a reset the
  runtime missed) and is recorded as its own value, never as a negative delta.
- It inserts one `run_usage` row and updates `task_budgets` (tokens, cost) in the same
  transaction.
- Codex cost: `budget.codex_usd_per_mtok` `{input, cached_input, output}` gives an estimate
  (`cost_source: estimated`). Without it, `cost_source: none` and the task's
  `cost_complete` becomes false.
- Tokens counted toward the cap: `input + output + cache_write`.

### 7.2 Agent time (R12)

Each tick adds the elapsed tick time to `task_budgets.agent_seconds` for every task with a
run in `starting` or `running`. The clock is Core's (injected in tests). A daemon outage adds
nothing, because no tick ran.

### 7.3 Caps (R14)

```yaml
budget:
  max_task_minutes: 180        # agent time
  max_task_tokens: 20000000
  max_task_cost_usd: 60.0      # Claude reported + Codex estimated (when priced)
  extend_percent: 50           # what "Extend" adds to the cap that was reached
  codex_usd_per_mtok: null     # {input: 1.25, cached_input: 0.125, output: 10.0}
```

The effective cap = the setting + the sum of `budget_extensions` rows for that task and kind.
A setting of `0` turns that cap off (doctor WARNs).

### 7.4 Reaching a cap (R15)

- **Checked** every tick for tasks with a running run, and in `_start_agent_step` before
  any agent step starts.
- **While a run is running:**
  - interrupt it (`runtime.interrupt`) and wait up to 30 s for the turn to end;
  - stop it with `error_kind="budget"`;
  - `fail_step` with the **cap question**.
- **At a step start:** the step does not start, and the same question is raised on it.
- **The cap question** (`error_kind="budget"`, `labels: "budget"`):
  - `extend_budget`: insert a `budget_extensions` row for the reached kind (+50% of the
    current effective cap), then restart the step from the checkpoint (purpose `restart`,
    the lineage kept). Label "Extend by 50% and continue".
  - `publish_draft`: only when the workflow has a candidate. It is M4's cap entry, reused.
  - `manual`, `cancel`.
  - The body names which cap, the used and allowed values, and the top three runs by tokens
    (step kind, account, tokens), so the operator sees where it went.
- **One question per task at a time.** `task_budgets.cap_question_id` holds it; a second
  cap reached while it is open adds a line to the same question's dashboard view and asks
  nothing new.
- **A manual run:** a run `failure` question with `error_kind="budget"`, actions `retry`
  (extend and continue) and `stop`.
- **Nothing stops silently** (F14). Every stop for a cap has its question in the same
  transaction as the step's failure, and its notice is a recorded message row.

## 8. Settings

`switchboard.yaml`:

```yaml
heartbeat:
  silent_minutes: null          # null: stall_minutes (20)
  no_progress_minutes: 45
  loop_window: 12
  loop_distinct_max: 2
  tool_idle_minutes: 15
  tool_max_minutes: 90
  session_gone_seconds: 120
  git_probe_seconds: 60
  auto_restart: true            # false: every stall asks
  notify_first_stall: true
budget: {…}                     # §7.3
hooks:
  events: []                    # §9.5
```

Validation: `tool_idle_minutes < tool_max_minutes`; `silent_minutes ≥ 5`;
`git_probe_seconds` 15-600; `loop_distinct_max < loop_window`; each budget value ≥ 0. Every
nested model forbids unknown keys, like M4's.

## 9. Hooks (O5, H1-H4)

### 9.1 Where hooks live (R16, H4)

- Workspace hooks: `repos.yaml`, per repo, key `hooks`.
- Event hooks: `switchboard.yaml`, key `hooks.events`.
- Nothing else: Switchboard reads no hook from a repo file, the database, an API body or an
  orchestrator tool.
- `RepoAdds` (the dashboard and CLI `repo add` path that writes `repos.yaml`) refuses a body
  with a `hooks` key, and the orchestrator has no tool that writes configuration.
- On a server `/etc/switchboard` is root-owned and the daemon reads it. Workers cannot reach
  it (M4S namespaces and existing masks). Doctor checks that the config files are not
  writable by the worker users (§13).

### 9.2 The policy table (H1-H3, R17)

| lifecycle point | what runs | fatal? | configurable? |
|---|---|---|---|
| checkout (build worktree, detached checkouts) | Core (`worktrees.ensure_worktree_at`, `add_detached`) | **fatal** | no: Core |
| `after_create` | workspace hooks, once after the build worktree is created | **fatal** by default (setup) | yes |
| `before_run` | workspace hooks, before every build run starts, including restarts and correction cycles | **fatal** by default | yes |
| required checks | validation `required: true` | **gate**: a failure is a correction cycle and the candidate cannot publish | M4, unchanged |
| optional lint | validation `required: false` | **non-fatal**: recorded as advisory | M4, unchanged |
| `after_run` | workspace hooks, after a build run ends (done, failed, stopped) | non-fatal by default | yes |
| `before_publish` | workspace hooks, on the frozen candidate's check checkout, before Core pushes | **fatal** by default (gates the push) | yes |
| push / PR | Core (`PublishStep`) | **fatal** | no: Core |
| `before_remove` | workspace hooks, before a worktree is released | non-fatal by default | yes |
| events: `stalled`, `cap_reached`, `question`, `delivered`, `cancelled`, `failed` | event hooks | non-fatal by default; `fatal: true` only on `stalled`, `cap_reached`, `question` | yes |

**Fatal** means: the step fails with a `hook_failed` question (`retry_step`, `manual`,
`cancel`; `retry_validation` for `before_publish`), and the run does not start or the push does
not happen. **Non-fatal** means: a `hook_runs` row with `outcome: failed`, a WARN line on the
task's Health card, and the work goes on.

### 9.3 Workspace hook config

```yaml
- alias: platform
  path: /srv/switchboard/repos/platform
  hooks:
    - name: bootstrap
      phase: after_create
      run: [make, bootstrap-offline]     # argv, never a shell string
      cwd: .
      timeout_seconds: 600               # 1..3600
      # fatal: true                      # default by phase (§9.2)
    - name: lint-report
      phase: after_run
      run: [uv, run, --offline, ruff, check, --exit-zero, .]
```

- The same validators as `ValidationCommand`: name regex, argv words, relative `cwd` without
  `..` or `.git`, at most 20 hooks per repo, names unique.
- A workspace hook gets no agent input. Its environment is the sandbox's fixed one, plus
  `SB_HOOK_PHASE`, `SB_TASK_ID` and `SB_REPO`.
- **A failed hook's output is builder-influenced** (it runs repo code). Its tail goes through
  the validation output normaliser, and the dashboard shows it fenced. It never reaches
  Telegram.

### 9.4 Where workspace hooks run (R18, root)

- **Server:** `check-worker hook <worktree> <cwd> <timeout> 0 -- <argv>`. It is the same
  wrapper as validation, with a mode that accepts the **build worktree**
  (`<worktrees>/<repo>/t_<12 hex>`) instead of a `.c<N>.check` checkout. Same masks, same
  fixed env, PID namespace, read-only `/`, `--unshare-net` always (M4S). `before_publish`
  uses `run` mode on the candidate's existing check checkout.
- **Laptop:** the daemon's bwrap (Linux) or sandbox-exec (macOS) runner from
  `workflow/validation.py`, with the build worktree as the writable root.
- **Every phase** waits for the task's workspace reservation. No agent run is in the
  worktree while a hook runs.
- The hook runner reuses `validation.runner_for` and its preflight. A missing sandbox is a
  fatal `infra` failure of the hook's step, whatever the hook's `fatal` flag, because the
  hook could not run safely at all.

### 9.5 Event hooks (R19)

```yaml
hooks:
  events:
    - name: slack
      on: [stalled, cap_reached, delivered, failed]
      command: /usr/local/libexec/switchboard-hooks/slack-notify
      timeout_seconds: 30            # 1..120
      # fatal: false                 # default; true only for stalled/cap_reached/question
```

- `command` must be absolute. At load and at every run it must be a regular file that is not
  group- or world-writable, owned by root or the daemon user, and outside `worktree_root`,
  every repo path, `/tmp`, `/var/tmp`, the worker homes and the account dirs (the M4S pin
  rule).
- It runs as the daemon user, with `env -i` plus `PATH=/usr/local/bin:/usr/bin:/bin`,
  `HOME` and `LANG`. No Switchboard secret is passed. The script reads its own token from its
  own file.
- **stdin** is one JSON object written by Switchboard only:

  ```json
  {"event": "stalled", "task_id": "t_…", "title": "<agent_title>", "repo": "platform",
   "workflow_id": "wf_…", "step": "build", "cause": "tool_hung",
   "link": "https://…/tasks/t_…", "at": "2026-10-05T03:12:00Z"}
  ```

  It never carries agent text, tool summaries or Linear titles.
- Event hooks run in a background task off the tick, at most 4 at a time. A slow hook never
  delays the engine.
- A fatal event hook that fails while the step is open raises `hook_failed` on that step.
  Otherwise it is recorded only.

## 10. The worktree hook guard (R20, H4)

**Problem.** The agent CLIs read hook definitions from the run's working directory at session
start: Claude from `.claude/settings.json` and `.claude/settings.local.json` through
`setting_sources=["project"]`, and Codex from `.codex/hooks.json` and the `hooks` table of
`.codex/config.toml`. A builder can write those files, and its **next** session in the same
worktree runs those hooks. That includes a correction cycle, a retry, a daemon-restart resume
and an M4R restart. Those hooks are an agent registering a hook (H4).

**Rule.** Before every start or resume of a run whose cwd is a build worktree:

1. Core reads the hook definitions (`agent_setup._hooks`, the parser M3b already has) from
   those four files in the worktree, **and** from the same paths at the base commit
   (`git show <start_sha>:<path>`; a missing file means no hooks).
2. It canonicalises both (sorted JSON of event, matcher and command) and compares their
   sha256.
3. If they are equal, or equal to a fingerprint the operator allowed for this task
   (`hook_allows`), the run starts.
4. Otherwise the start is refused before any CLI starts. The step fails with a `hook_config`
   question that lists the added or changed hooks (event, matcher, command cut to 200
   characters, on the dashboard; counts only on Telegram):
   - `restore_hooks`: Core runs `git checkout <start_sha> -- <file>` for each changed file
     that exists at base, and moves aside each file that does not
     (`<file>.switchboard-moved-<n>`, never deleted). It records the event, then retries the
     step. The builder sees the restore in its diff.
   - `allow`: records the fingerprint in `hook_allows` for this task, by the operator, then
     retries the step. This is the operator registering the hook, not the agent.
   - `manual`, `cancel`.

Read-only runs are unchanged. Their checkouts are the base (planner) or a candidate that M4's
agent-config gate already put before the operator (reviewer), or a PR head that M4b's
`stack_config` gate covers. Account-level hook files (`CLAUDE_CONFIG_DIR/settings.json`,
which `setting_sources=["project"]` does not load; `CODEX_HOME/config.toml`) are operator
config. Doctor lists any hooks in them as INFO (§13).

## 11. Data model: migration 9

Additive, on the M3a mechanism. **M4b took 7 (the trusted checklist SHA, final fix C1) and M4S
takes 8, so M4R takes 9 and M5 moves to 10.** The roadmap and the plans README say so. If M4S
lands with a different number, M4R takes the next free one and records it. The rule is
M3a's: never renumber an applied migration.

```sql
CREATE TABLE run_heartbeats (
  run_id TEXT PRIMARY KEY REFERENCES runs(id),
  last_output_at TEXT, last_tool_at TEXT, last_git_change_at TEXT,
  git_fingerprint TEXT, git_probe TEXT,               -- ok|failed|skipped
  open_tools_json TEXT NOT NULL DEFAULT '[]',         -- [{"id","name","opened_at"}]
  recent_tools_json TEXT NOT NULL DEFAULT '[]',       -- [{"tool","summary"}] (redacted, bounded)
  agent_seconds_since_git REAL NOT NULL DEFAULT 0,
  pid INTEGER, cpu_seconds REAL, cpu_changed_at TEXT, probe_error TEXT,
  updated_at TEXT NOT NULL);

CREATE TABLE stalls (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL REFERENCES runs(id),
  task_id TEXT NOT NULL REFERENCES tasks(id),
  workflow_id TEXT REFERENCES workflows(id),
  step_id TEXT REFERENCES workflow_steps(id),
  lineage TEXT NOT NULL, seq INTEGER NOT NULL,
  cause TEXT NOT NULL, underlying TEXT, detail TEXT NOT NULL,
  recommended TEXT NOT NULL, evidence_json TEXT NOT NULL,
  session_id TEXT,                                    -- the stopped session
  outcome TEXT NOT NULL,                              -- restarted|asked|restart_refused
  restart_step_id TEXT, question_id TEXT,
  created_at TEXT NOT NULL);
CREATE UNIQUE INDEX stalls_lineage_seq ON stalls(lineage, seq);
CREATE INDEX stalls_task ON stalls(task_id);

CREATE TABLE run_usage (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL REFERENCES runs(id),
  task_id TEXT NOT NULL REFERENCES tasks(id),
  runtime TEXT NOT NULL, account TEXT,
  segment TEXT NOT NULL, seq INTEGER NOT NULL,
  input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
  cache_read_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL,
  reasoning_tokens INTEGER NOT NULL,
  cost_usd REAL, cost_source TEXT NOT NULL,           -- reported|estimated|none
  raw_json TEXT NOT NULL, recorded_at TEXT NOT NULL);
CREATE UNIQUE INDEX run_usage_seq ON run_usage(run_id, segment, seq);
CREATE INDEX run_usage_task ON run_usage(task_id);

CREATE TABLE task_budgets (
  task_id TEXT PRIMARY KEY REFERENCES tasks(id),
  agent_seconds REAL NOT NULL DEFAULT 0,
  tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0,
  cost_complete INTEGER NOT NULL DEFAULT 1,
  cap_question_id TEXT,
  updated_at TEXT NOT NULL);

CREATE TABLE budget_extensions (
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES tasks(id),
  kind TEXT NOT NULL,                                 -- minutes|tokens|cost_usd
  amount REAL NOT NULL, question_id TEXT,
  by TEXT NOT NULL, created_at TEXT NOT NULL);

CREATE TABLE hook_runs (
  id TEXT PRIMARY KEY,
  task_id TEXT REFERENCES tasks(id), workflow_id TEXT, step_id TEXT, run_id TEXT,
  hook TEXT NOT NULL, phase TEXT NOT NULL,            -- after_create|…|event:<name>
  fatal INTEGER NOT NULL,
  outcome TEXT NOT NULL,                              -- ok|failed|timeout|refused|infra
  exit_code INTEGER, duration_ms INTEGER, output_tail TEXT,
  started_at TEXT NOT NULL, finished_at TEXT);
CREATE INDEX hook_runs_task ON hook_runs(task_id);

CREATE TABLE hook_allows (
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES tasks(id),
  fingerprint TEXT NOT NULL, hooks_json TEXT NOT NULL,
  question_id TEXT, allowed_by TEXT NOT NULL, created_at TEXT NOT NULL);
```

Events, each in the same transaction as its row:
- `run.stalled` (cause, seq, lineage);
- `stall.restarted` (restart step);
- `stall.asked` (question);
- `budget.cap_reached` (kind, used, cap);
- `budget.extended`;
- `hook.ran` (name, phase, outcome, fatal);
- `hook_config.refused`, `hook_config.restored`, `hook_config.allowed`.

There is no event per usage sample. The rows are the record. Nothing is deleted. A superseded
heartbeat is overwritten in place, because it is a snapshot, not history. The history is in
`stalls` and events.

## 12. API and dashboard (R25)

- `RunOut` gains `heartbeat`:
  - `last_output_at`, `last_tool_at`, `last_git_change_at`;
  - `open_tool`: name and minutes;
  - `cpu`: `advancing|flat|unknown`;
  - `stalls`: a count.
- `GET /api/tasks/{id}/health`:
  - `budget`: per kind, used, cap, extended, `cost_complete`;
  - `stalls`: seq, cause, detail, recommended, outcome, times;
  - `hook_runs`: name, phase, fatal, outcome, exit code, the output tail fenced.
- **Dashboard:**
  - a **Health** card on the task page: three bars against the caps, the stall list, the
    hook runs;
  - one heartbeat line on the run page ("last tool 2 min ago · last change 14 min ago ·
    running: Bash 6 min, CPU advancing").
  - Question cards use the shared labels (`stall.*`, `budget.*`, `hook_config.*`).
  - Phone-first, like M4.

## 13. Doctor

| line | ok when | fix |
|---|---|---|
| `heartbeat settings` | thresholds valid; `tool_max_minutes` ≥ the longest validation `timeout_seconds` / 60 | names the setting |
| `process probe` | the probe reads its own process tree's CPU; server: `/proc` is not mounted `hidepid` | "mount /proc without hidepid, or CPU-based hang detection is off (tool_overrun only)" (WARN) |
| `budget caps` | every cap > 0 | WARN per cap that is off |
| `codex cost` | `codex_usd_per_mtok` set, or no Codex account | INFO "Codex cost not counted; task cost marked incomplete" |
| `hooks config` | every workspace hook valid; every event hook command passes §9.5 | names the hook and rule |
| `hook sandbox` | server: `check-worker hook` preflight passes as sbworker | install the updated `check-worker` |
| `config ownership` | server: `switchboard.yaml`, `repos.yaml` not writable by `sbworker`/`sbcodex` | `chown root:switchboard`, `chmod 0640` |
| `account hooks` | INFO: hooks defined in any account's `CODEX_HOME/config.toml` or `CLAUDE_CONFIG_DIR/settings.json` | — |

## 14. Upgrade (server)

0. Back up the database before the restart (SQLite's online backup to
   `switchboard.db.pre-m4r`, as M4S's step 0). An older build refuses a schema-9 database,
   so the rollback needs this copy.
1. Install the updated `check-worker` (root:root 0755) to
   `/usr/local/libexec/switchboard/`. `sudoers` is unchanged, because the hook mode is the
   same wrapper.
2. Upgrade the package. The daemon runs migration 9 at start.
3. Optional: add `heartbeat:`, `budget:` and `hooks:` to `switchboard.yaml`, and `hooks:` to
   repos. The defaults apply without them.
4. `systemctl restart switchboard`, then `switchboard doctor`.
5. Run the live checklist (§16) and record it in the M4R execution record.

Rollback needs the step-0 copy (`pre-m4r`): the old package does not ignore migration 9; it
raises `SchemaTooNew` on a schema-9 database (`test_migration_9.py` pins it), so rolling
back means moving the migrated database aside and restoring the backup (what the new
daemon recorded stays in the moved-aside file). The old `check-worker` refuses the `hook`
mode (exit 64), so with the old wrapper a fatal hook fails visibly.
(Corrected in the M4R final review; the earlier text said the old package ignored migration
9's tables.)

## 15. E2E scenarios (written first)

Conventions are M4's:
- the real `build()` app in `TestClient`, real Core, SQLite, git and the M4 pipeline;
- fakes only at external boundaries:
  - scripted runtimes (`FakeRuntime` gains `open_tool`, `close_tool`, `report_usage`, `die`
    and a pid);
  - the scripted Codex app-server (new verbs: `hang`, `command_started`, `command_done`,
    `token_usage`);
  - a fake process probe (scripted CPU per pid);
  - fake `gh`, a bare GitHub remote, `DirectCheckRunner` for hooks, `FakeApi` for Telegram;
  - an injected clock that a test advances; the tick is called by the test (`World.tick()`),
    never by wall time.

Each scenario writes `tests/e2e/artifacts/m4r_*.e2e.json`, with ids, UUIDs and SHAs aliased
and no times (durations as minutes from the scripted clock). Artifacts are rewritten only
with `SWITCHBOARD_UPDATE_ARTIFACTS=1`.

| # | scenario (`tests/e2e/test_m4r_*.py`) | proves | artifact |
|---|---|---|---|
| 1 | **hang**: a delivery's build run goes silent (no output, no tool) → at 20 min `silent` → stall 1 recorded, run stopped, restart step (purpose `restart`, fresh session, same worktree path) whose prompt holds the approved plan, the diff stat, the 24 KiB-capped diff fenced `diff_untrusted` and the last summary fenced; a first-stall notice (no buttons) → the restart goes silent → stall 2 → exactly **one** workflow question (`manual`/`retry_step`/`cancel`, `labels: stall`), no run question; Continue with a note → restart 2 with the note; stall 3 asks again; Take over → task manual. A correction-cycle variant: the restart prompt still carries the correction packets (F11). | R1, R5-R10, F1, F9, F11, F12 | `m4r_hang` |
| 2 | **long command** (Codex app-server): a `commandExecution` opens and stays quiet 40 min with CPU advancing → no stall; it completes → turn finishes and the step goes on. Then a command with CPU flat for 15 min → `tool_hung`. Then a command with CPU advancing past 90 min → `tool_overrun`. A probe that raises → recorded `probe_error`, no stall, tick goes on. | R2, F2-F4, F21 | `m4r_long_command` |
| 3 | **tool loop and no progress** (Claude fake): the same `Read` 12 times with no change → `tool_loop`; a run that edits only `.switchboard/` for 45 agent-minutes with tools in between → `no_progress`; a run whose 30-minute open tool sits inside that window → not counted (open-tool time excluded). | R1, R4, F5, F6 | `m4r_tool_loop` |
| 4 | **session gone and usage limit**: the fake Claude process dies mid-turn (no result) → `session_gone` after 120 s; an account put in cooldown before the next silent stall → label `usage_limit`, `underlying: silent`, recommended "retry on another account" with the free alias; the restart prefers no account. | R11, F7, F8 | `m4r_session_gone` |
| 5 | **manual run**: a manual task's run goes silent → session cleared, resumed with the manual checkpoint (task prompt + diff + last summary) → silent again → a run `failure` question `retry`/`stop`/`requeue` with the stall body; `retry` → another checkpoint. | §5.4 | `m4r_manual` |
| 6 | **recovery**: stall 1 and its restart, then `World.restart()` (daemon restart) → heartbeat resumes from the snapshot with clocks reset (no stall at boot) → the restart run goes silent → **asks** (lineage count from the DB); a daemon restart while a restart step waits for capacity → it starts once. | R6, R22, F10 | `m4r_recovery` |
| 7 | **usage and caps**: Claude fake ResultMessages with running totals (2 turns, a `ConversationResetMessage`, a total that goes down) and Codex `tokenUsage` → `run_usage` deltas and `task_budgets` totals exact; Codex unpriced → `cost_complete: false`; token cap crossed mid-run → interrupt, stop, cap question (`extend_budget`/`publish_draft`/`manual`/`cancel`, top runs listed) → Extend → `budget_extensions` row and a checkpoint restart; agent-time cap from the clock with time waiting on the plan gate not counted; a review step that would start over the cap → the question instead; a manual run cap → `retry`/`stop`; a second cap while one is open → no second question. | R12-R15, F13-F15 | `m4r_usage_caps` |
| 8 | **hooks**: `after_create` fatal failing → build never starts, `hook_failed` question; `retry_step` after the fix → passes; `before_run` runs before each build run, restarts included (`hook_runs` rows in order); an `after_run` non-fatal failure → recorded, delivery continues; `before_publish` fatal failure → no push (bare remote refs unchanged); an event hook on `stalled` and `delivered` gets the exact JSON payload (no agent text, `agent_title` for a Linear task), its failure is recorded and the delivery is still delivered; a `fatal: true` event hook on `delivered` → config error; validation `required: false` failing → advisory (unchanged). The hook commands run through `DirectCheckRunner` with the build worktree as writable root; the server argv to `check-worker hook` is pinned in `test_deploy.py`. | R16-R19, F16-F18 | `m4r_hooks` |
| 9 | **hook guard**: a build writes `.claude/settings.json` with a `PostToolUse` hook that would `touch pwned` → the next correction cycle's start is refused, `hook_config` question; `restore_hooks` → the file equals base, the step starts, `pwned` never exists; a second world: `allow` → `hook_allows` row, starts (the operator registered it); a new file `.codex/hooks.json` → moved aside, never deleted; `POST` to the repo-add API with `hooks` → 422; the orchestrator's tool list has no config writer. | R16, R20, F19, F20 | `m4r_hook_guard` |
| 10 | **phone** (Playwright, like M4's browser flow): the second-stall question card shows the cause line, the recommended action first and the three labels; the task's Health card shows the bars and the stall list; the cap question's Extend works from the phone viewport. | §6, §12 | `m4r_browser` |

## 16. Live checklist (opt-in `-m live`, recorded in the M4R execution record)

Run with real accounts, on the server and on a macOS laptop, with lowered thresholds where
noted. Real output only.

| # | check | expected |
|---|---|---|
| L1 | A two-turn Claude session, then `/clear`-equivalent reset if reachable: print each `ResultMessage`'s `total_cost_usd`, `usage`, `model_usage` | running totals per connection; `usage` per query; record the exact shape and update §2.1 if it differs |
| L2 | A Codex thread with two turns: the `thread/tokenUsage/updated` params | `tokenUsage.total` and `.last` field names for codex-cli 0.159.3 |
| L3 | A builder runs a 25-minute CPU-bound test (Codex) with default thresholds | no stall; the Health card shows the open tool and "CPU advancing" |
| L4 | A Claude builder runs a 15-minute command in the foreground and in the background | record Claude's Bash timeout behaviour; no stall in either case |
| L5 | A builder runs `git commit` with no `-m` and no editor configured, or `read` | `tool_hung` within `tool_idle_minutes`; the restart works; the notice arrives on Telegram |
| L6 | Server: the process probe as the daemon user reads sbworker's and sbcodex's process trees | CPU numbers advance; `/proc` has no `hidepid` |
| L7 | Claude: a builder edits `.claude/settings.json` hooks mid-session | not loaded mid-session (hook snapshot at start); the next build start is refused by the guard |
| L8 | Codex: does app-server load `.codex/hooks.json` hooks, and re-read them mid-thread? | record; the guard covers start and resume either way |
| L9 | Server: an `after_create` hook through `check-worker hook` | runs as sbworker, worktree writable, `curl` fails (offline) |
| L10 | A token cap set to 50 000 on a small delivery | the cap question arrives on Telegram; Extend continues from the checkpoint |
| L11 | A Slack-style event hook (a script writing its stdin to a file) | payload exactly §9.5; a failing script leaves the delivery green |
| L12 | Doctor on the server and the laptop | every M4R line ok or an accepted WARN |
| L13 | Laptop (M4R final fix S-B): a Claude builder runs `sleep 600 &` and `nohup sleep 600 &` in Bash; then the run is stopped; again with the CLI killed (`kill -9`) mid-turn | before the stop both commands share the CLI's process group (`ps -o pid,pgid,sess`); nothing of either is left after the stop or the kill. A command in a group of its own is recorded as an open item (the group signal does not reach it) |

## 17. Interfaces with M4, M4L, M4b and M4S (fenced edits, `# M4R Task <n>`)

| file | M4R change |
|---|---|
| `core/migrations.py` | version 9 (or the next free number after M4S) |
| `config.py` | `HeartbeatSettings`, `BudgetSettings`, `HooksSettings`, `EventHook`, `WorkspaceHook`, `RepoConfig.hooks` |
| `runtimes/base.py` | `tool_state`, `usage` callbacks; `session_pid`; `UsageSample` |
| `runtimes/fake.py` | `open_tool`, `close_tool`, `report_usage`, `die`, pid |
| `runtimes/claude.py` | tool ids, results, usage segments, reset, rate-limit note, `_session_pid` |
| `runtimes/codex.py` | item open/close, `thread/tokenUsage/updated`, pgid |
| `core/heartbeat.py`, `core/procprobe.py`, `core/usage.py`, `core/stalls.py`, `core/hooks.py`, `core/hook_guard.py` (new) | §3, §7, §5-6, §9, §10 |
| `core/runs.py` | callbacks to the monitor and usage; `stall_stop`; manual checkpoint; `check_stalls` delegates; budget check for manual runs |
| `workflow/records.py` | `restart` in `PURPOSES` |
| `workflow/engine.py` | stall and budget handling for step runs; budget check in `_start_agent_step`; the hook guard and `before_run` before step runs |
| `workflow/agent_steps.py` | purpose `restart` in `launch_for`; `after_create` after the build worktree is created |
| `workflow/prompting.py`, `workflow/prompts/restart-v1.md` (new) | the checkpoint prompt |
| `workflow/checkpoint.py` (new) | diff capture and composition |
| `workflow/publication.py` | `before_publish` before the push |
| `workflow/questions.py` | `BUDGET_ACTIONS`, `HOOK_CONFIG_ACTIONS`; `extend_budget`, `restore_hooks` known to the applier |
| `workflow/validation.py` | the runner's `hook` mode (writable build worktree) |
| `core/worktrees.py` | `before_remove` before `release_worktree` |
| `channels/render.py`, `channels/action_labels.json` | stall, budget and hook question rendering; labels |
| `web/models.py`, `web/api.py`, `web/github_api.py` | `RunOut.heartbeat`; `/api/tasks/{id}/health`; `RepoAdds` refuses `hooks` |
| `web-ui/` | Health card, heartbeat line, labels |
| `doctor.py` | §13 |
| `app.py` | tick wiring (monitor, budget meter, event hook pool) |
| `deploy/check-worker`, `deploy/README.md` | `hook` mode; upgrade notes |

## 18. Risks

| risk | mitigation |
|---|---|
| K1. A false stall restarts good work | Restart keeps the worktree, and the checkpoint carries the diff. Thresholds are settings. The CPU rule protects long commands. Scenario 2 and L3 check it. |
| K2. A missed stall (CPU-burning loop inside one tool) | `tool_overrun` at 90 min, and the agent-time cap. |
| K3. The SDK's private transport attribute moves | `_session_pid` returns `None`, so only `tool_overrun` applies to open tools. A test pins it against the locked SDK version. |
| K4. `/proc` with `hidepid` on the server | Doctor WARN, and the same fallback as K3. |
| K5. Usage semantics differ from §2 | L1 and L2 before relying on caps. The down-going-total rule never subtracts. Caps ask; they never act silently. |
| K6. The cap defaults are wrong for real work | They are guesses (R14). The execution record lists the first deliveries' real usage for tuning. |
| K7. A restart loop through repeated "Continue" | Each Continue is an operator answer. The agent-time and token caps still apply. |
| K8. A hook guard false positive (a formatting-only change to settings.json) | The comparison is over the canonical hook definitions, not the file bytes. `allow` is one tap. |
| K9. `restore_hooks` touches builder work | Only the four hook-bearing files. Others are untouched, and a new file is moved aside, never deleted. |
| K10. The new check-worker mode is root code | A small change to an existing wrapper: one regex, one mode. `test_deploy.py` pins every refusal. Review Focus 3. |
| K11. Event hooks run operator code as the daemon user | Operator-installed, path rules (§9.5), no secret in env or payload. Doctor checks. |

## 19. Divergences from earlier documents (recorded, not silent)

1. **Migration numbers.** The M4S spec and plan (written before M4b's final fix round took 7)
   say M4S takes 7 and M5 8. The roadmap already corrected M4S to 8. M4R takes 9 and M5 now
   takes 10. The M4S execution record will reconcile its own documents.
2. **Follow-up 006 "a heartbeat every N minutes".** M4R evaluates every tick (10 s) and
   probes git every 60 s. N is the set of thresholds (§8).
3. **Follow-up 006 "a $ cap".** Codex reports no cost, so a task's dollar figure is complete
   only with configured Codex prices (R13).
4. **The audit's A-8 "auto-`_resume` once".** M4R starts a fresh session instead (R5), and
   counts restarts per step lineage in a table rather than a `stall_retries` column (R6, R22).
5. **The audit's A-9 "offer `retry_step`/`manual`/`cancel` directly".** Kept, with stall
   labels and the recommended action first (R9).
6. **Follow-up 011 "restart on stall"** maps to M4R. "Fatal vs non-fatal setup hooks" maps
   here too, with workspace hooks that Switchboard did not have before (R16-R18).
7. **The roadmap** said M4R was "not planned yet". It now links this design and the plan.

## 20. Pointers

- **001 work report:** reads `stalls`, `run_usage`, `task_budgets`, `hook_runs` and the
  events above. M4R's Health card and `/health` API are its per-task half.
- **Follow-ups from M4R decisions:**
  - per-repo cap overrides (§7.3);
  - networked setup hooks in the builder's namespace (R18);
  - a Codex price table if the operator wants dollar caps without configuring them (R13);
  - an orchestrator digest of stalls (001).
