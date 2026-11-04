# 057 Orchestrator wake cost

**Date:** 2026-11-04. **Roadmap:** 057. **Operator:** urgent, direction approved, "build now". **Base:** `main` at 70925acd (056). **Migration:** 40.

## Problem (measured on the live database, 2026-11-04)

The orchestrator spent **$235.65 of the day's $307.71**. 107 `Orchestrator wake: task_event` sessions cost $202 (about **$1.89 each**), every one a fresh session. Each wake averaged **218k cache-write tokens, 515k cache-read tokens and 1.8k output tokens** over about 5 model calls: the context of every call was about 130k tokens, re-written into the cache on every wake.

Where the 130k came from: our own task-wake system prompt is 5.4k characters and its 20 tools 11.5k characters (about 4k tokens together). The rest is the **seven claude.ai connectors** (Linear, Notion, Claude Docs, Slack, Google Drive, Gmail, Google Calendar) and the `@orchestrator` MCP installs that 031 Task 4 loads into every task wake, plus the whole-board `status` result (8 KB, called in 39 of 107 wakes).

Why there were 107 wakes:

| Wake kind | Count | What happened |
|---|---|---|
| `compose.wait_met` | 66 | 37 of them for one task (t_db4bad6d4f62, $73): it armed `wait_for(all_idle)` while every agent was already idle, so the wait was met at once, woke it, and it armed the same wait again (6 wakes between 11:23 and 11:28 UTC). Most others only re-armed a wait or told an agent to carry on. |
| `compose.agent_waiting`, `compose.agent_failed` | 10 + 10 | A usage limit: `run_recovery` closed the session to wait for the reset; closing it raised `ClosedResourceError`, reported as a **crash**; the crash retry resumed on the limited account, hit the limit again, and the second "crash" ended the agent. Three wakes within 3 s (01:54:21–24), and 11 "crash" failures today that were limits. |
| `compose.answered`, `compose.resume`, `compose.wait_timeout`, `compose.push_denied` | 10 + 4 + 4 + 2 | real decisions |

## Decisions

Every change has a switch that defaults to the new behaviour (`compose.*` in `switchboard.yaml`, plus `orchestrator_wake_model`); setting it back restores the old path exactly.

**D1. Coalesce** (`compose.wake_coalesce_s`, default 90; 0 = off). A task gets at most one wake per window. A routine event is held in the waker's buffer and delivered when the window since the task's last wake has passed (and at least `SETTLE_S` = 5 s after the first held event, so a burst lands together); the tick (10 s) flushes. Every held event of the task goes into that one wake: its line is one line per event, its `reason` is the most decisive kind (failure > push denied > timeout > waiting > met). **Urgent** events, an operator answer (`compose.answered`, which includes plan approval) and an operator resume (`compose.resume`), are delivered at once and carry any held events of the task with them (never delayed more than 5 s; in practice 0). `compose.wake` records `merged` (how many events it carries); each event folded into another wake records `compose.wake_coalesced`.

**D2. Skip routine `wait_met`** (`compose.wake_skip_routine`, default on). `wait_for` gains `wake` (bool, default false) and `continue` (bool, default false). When a wait's condition holds, Core decides:

1. the wait was armed with `wake: true` → wake;
2. a decision is needed → wake: no agent of the task is busy any more (queued, running or waiting) — every live agent is idle or none is left, so nothing moves unless the orchestrator acts (this covers "finish" and "review the result"); or the agent that went idle ended its turn with **no summary** (an interrupted or empty turn, not healthy); or an agent of the task ended (stopped/done) since the wait was armed;
3. otherwise the event is only "agent X ended a healthy turn" while other agents are still at work:
   - with `continue: true`, Core sends that agent `CONTINUE_TEXT` ("Continue with the brief…") and re-arms the same wait (same deadline): **Core resumes it, no model call**;
   - without it, Core re-arms the wait as `all_idle` with the same deadline: the orchestrator is woken when the work round is over, or at the timeout.
   Each skip writes a Core line in the notebook (the next real wake reads it) and records `compose.wake_skipped` (`why: routine`). At most `CONTINUE_MAX` = 20 automatic continues per wait; past that the wait wakes.

Failures (`agent_failed`), questions (`answered`), plan approval, timeouts (`wait_timeout`) and pushes denied always wake, as before. The task prompt's rules say so (`wait_for` text and COMPOSE_RULES).

**D3. Limit is not crash** (`compose.limit_quiet`, default on).
- **Bug fix, not switchable:** a failure reported while the run waits for a limit's reset (`run_recovery.waiting`), or while `run_recovery._wait` is closing its session, is that close, never a new failure: it is logged and ignored. This removes the false `crash.first`, the crash retry on the limited account and the second "crash" that ended the agent.
- The situation card (050's stop record) classifies a run waiting for a reset as **`limit`**: `why_stopped.kind = "limit"`, "Waiting for the usage limit of <account> to reset at HH:MM UTC", and `doing_now` says the agent waits for the reset. A run that failed `rate_limit` is `limit` too, never "failed".
- With `limit_quiet` the capacity wait is **no wake**: the agent's state is `waiting`, a Core line goes in the notebook and the waker keeps one quiet line for the task; the orchestrator reads it in the next real wake's prompt ("Since your last wake: …"). Core already resumes the run at the reset (`run_recovery.tick`) or moves it when another account frees.

**D4. Loop guard.**
- `wait_for(until: timeout)` waits for time alone (a CI run, a reset): the live loop was the orchestrator arming `all_idle` over idle agents to poll CI.
- `compose.wake_rewake_s` (default 60; 0 = off): the same wait condition (`until`) on the same task cannot wake again within 60 s of its last wake. The wait stays armed; the tick re-checks it when the 60 s are over. This alone ends the `all_idle` flap.
- `compose.max_wakes_per_hour` (default 6; 0 = off): a task's routine wakes in the last hour are counted from `compose.wake` events (they survive a restart). At the cap, the next routine wake is held and Core asks the operator once: **"<task> keeps waking the orchestrator (N wakes in the last hour): pause it, or let it continue?"** (a compose question, kind `wakes`, actions `continue` / `pause`, interrupt `compose.wakes`). No routine wake is delivered until it is answered. **Continue** starts a fresh hour (`compose.wake_cap_cleared`) and delivers the held events as one wake; **Pause** pauses the task (its held wakes then wait for Resume, B-R29). Urgent wakes are never capped.

**D5. A smaller prompt for routine task wakes** (`compose.wake_slim`, default on).
- The `status` tool on a slim task wake returns only the woken task(s) (title, status, agents with state, run status, account and limit wait, the armed wait, the open question, pause, PRs) and the counts it needs (`runs_open_total`, `queue_total`, `questions_pending_total`), not the board.
- The session loads **no connectors and no `@orchestrator` installs** and uses the read-only egress; its tool list is the composed-task subset (unchanged, 20 tools). The system prompt for a task wake is constant for a config (repos only), so the cacheable prefix (system prompt + tools) is identical across wakes and the cache is read, not rewritten.
- This holds for **every** task wake, urgent ones too (an urgent wake on Opus with connectors would still cost about $1.89; the roadmap asks for the composed-task tool subset). Urgent wakes keep the model (D6), not the connectors.
- Measured: `compose.wakes.prefix_tokens` + `tokens(prompt)` (characters / 4 of system prompt, tool schemas and prompt) is recorded on every wake event (`compose.wake.prompt_tokens`); the target is under **60k**; the replay world measures about 5.4k (prefix 4.4k).
- Trade-off, recorded: a task wake cannot post to Slack or update Linear through a connector any more (2 wakes did on 2026-11-04, at `finish`). Its own `linear_read`/`github_read` stay. Setting `wake_slim: false` restores it.

**D6. A cheaper model for routine wakes** (`orchestrator_wake_model`, default `claude-sonnet-5-5`; empty = `orchestrator_model`). The roadmap called it `orchestrator.wake_model`; the orchestrator's settings are flat (`orchestrator_model`, `orchestrator_account`), so it sits beside them. Routine task wakes use it; the operator's chat, a named fresh user session, routine questions, operator answers, plan approval and resume keep `orchestrator_model`. In budget mode `frugal`, routine wakes use `budget.frugal_model` (Haiku).

**D7. Measure it.** Home's Spend card shows today's **orchestrator wakes**, the **average $ per wake** and how many events were **coalesced** or **skipped** (`GET /api/spend/controls` → `wakes {count, avg_usd, coalesced, skipped}`; `core/spend.wake_stats`).

## Expected effect on today's events

Replaying the day's 106 `compose.wake` events through D1, D3 and D4 gives **51 wakes** (D2 removes more of the 31 routine `wait_met` left, but needs agent states the events do not hold). At about **5.4k tokens of context per call instead of 130k**: about $0.08 a routine wake on Sonnet and $0.13 an urgent one on Opus, instead of $1.89: roughly **$5 a day instead of $202**. The execution record has the numbers and assumptions.

## Not changed

The chat session, named user wakes and routine questions; who may call which tool (031's classes); turn caps, the idle question and budgets; the notebook.
