# 056 Token spend: who burns what, with caps and a budget mode

**Date:** 2026-11-03. **Roadmap:** 056 (folds in 037, 045's per-job part, 043). **Operator:** *"i wanna keep track of token consumption. crew members consume a lot"*, and "don't wait on me". **Base:** `main` after #169 and #170. **Migration:** 38.

## Problem

Capacity shows each account's windows, a task report shows one task's cost, and 054's scorecard shows tokens per merged PR. Nothing shows **who** burns tokens (agent, role, task, account, day), nothing warns when one task gets unusually expensive, and nothing slows the fleet when spend runs high.

## What is recorded today, and what was missing

| Source | Where | Tokens | Dollars | Before 056 |
|---|---|---|---|---|
| Every run (builders, planners, reviewers, helpers, jams, stack reviews, Scout) | `run_usage`, one row per runtime usage sample (M4R Task 4) | input, output, cache read, cache write | `cost_source` `reported` (Claude), `estimated` (Codex at `budget.codex_usd_per_mtok`), `none` | complete |
| Orchestrator chat and wakes | `agent_sessions.cost_usd` (048) | **missing** | the chat row **added the SDK's running total each turn** (`total_cost_usd` is a running total across a connection's turns, `runtimes/claude_signals.py`), so a long chat was counted many times over | fixed |
| PR-watch judge | `agent_sessions` short row | **missing** | **missing** (`ClaudeSdkJudge.judge` returned text only) | fixed |
| Labeller, Ask, Explain | `agent_sessions.cost_usd` | **missing** | reported | fixed |

**D1. New recording, one place.** Migration 38 adds `agent_usage`: one row per model call or turn of an agent session (`agent_id, kind, label, task_id, repo, account, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd, source, at`). The session's descriptive columns are copied in, so spend history outlives `agent_sessions.prune`. `agent_sessions.cost_usd` stays the session's total for the Agents list. The numbers come only from the SDK's `ResultMessage` (`model_usage` summed over models, else the per-turn `usage`; `total_cost_usd`), the same parse as runs (`claude_signals.usage_sample`). **Never estimated:** a call that reports no usage writes no row.

**D2. The orchestrator chat counts deltas.** One kv row (`agent.chat.usage`) keeps the last running totals per runtime session id; each turn records the difference (a total that went down is a reset: counted in full, as `usage.record` does). A wake is one fresh connection: its last result is its total.

**D3. `ModelResult` carries the call's tokens** (`usage`, the four counters), so the judge, labeller, Ask and Explain record them; the judge's client returns a `ModelResult` and the judge takes its text.

## Spend data (`core/spend.py`)

**D4. One read layer** over `run_usage` and `agent_usage`; nothing else is read for numbers. Each row is one agent: a run (`r_…`, its task's title, role from 048's `run_role`) or an agent session (`ag_…`, role = its kind: orchestrator, judge, labeller, ask, explain). Each figure carries its **source**: `reported`, `estimated` (Codex, priced from config), or `none` (no price). Dollars with source `none` count as unknown, never 0, and the totals say how many rows had no price.

**D5. Windows are UTC**: a day is 00:00–24:00 UTC, a week starts Monday 00:00 UTC (054's scorecard days are UTC too). A run's usage falls in the day each sample was recorded, so a run that spans midnight is split correctly.

**D6. Tokens:** the four counters are shown apart. The single "tokens" figure is input + output + cache write, the tokens the task caps count (M4R R13); cache reads are shown but not counted, as everywhere else.

**D7. Views:** `summary(period)` gives totals, the top 10 spenders (by dollars, then tokens), by role, by account, by task (task and its children), and a 7-day trend (dollars and tokens per day). `task_cost(task_id)` covers the task and its children (054's `_tokens` rule).

## Spend view

**D8.** Agents → **Spend** (`/agents/spend`, a tab in the Agents layout after All agents) and `switchboard spend [--day|--week] [--json]` (day is the default). Totals first, then the top spenders with links to their agent (`/agents/<id>`) and task (`/tasks/<id>`), then by role and by account, then the 7-day trend as a bar row. `GET /api/spend?period=day|week`.

## Notes and caps

**D9. Unusually expensive.** A top-level task whose cost passes **3× the median cost of its kind** gets one quiet Unread note (`spend.expensive`, key `spend_expensive:<task_id>`, once per task, never an interrupt). A task's **kind** is its workflow and mode (`compose/code`, `manual/plan`, …). The median is over the other tasks of that kind created in the last 30 days that have a known cost; with fewer than **5** of them there is no note (too few to call anything unusual). Checked by the `spend_watch` job every minute.

**D10. Caps.** `budget.daily_usd` and `budget.weekly_usd`, both **0 = off** (the default). Spend counted is all known dollars of the UTC day or week (runs and agent sessions). When one is crossed:
- with crew on, Core **drains crew** (`crew drain --reason "Daily spend cap $X reached"`), so crew's gate holds every start, helper and spawn as for any drain;
- with crew off, or when crew refuses the drain, Core holds new starts itself the same way a drain does: the queue is held, a start raises the hold-all refusal, a helper request is refused;
- the operator is told **once** per crossing (an Unread note `spend.cap`, and the Home Spend card shows the hold); work in flight is never stopped;
- the operator lifts it from Home (**Lift**): the hold clears, crew is undrained if Core drained it, and that cap does not trip again in the same day or week.
The hold does not end by itself at midnight (the operator lifts it). When both caps are crossed the weekly one is named.

**D11. The note is Unread, not an interrupt:** 034 counts interrupts per day and the operator wants few; the Home card shows the hold all the time it is on.

## Budget mode (043)

**D12.** `budget_mode: frugal | normal | wild` in `switchboard.yaml` (top level, default `normal`), and a switch on Home. The Home switch stores an override (kv `spend.budget_mode`); **Use config** clears it. `budget_mode` is SENSITIVE in `change_config` (as `budget` already is).
- **frugal:** helpers (Claude helper runs), the PR judge, the labeller and Ask/Explain use `budget.frugal_model` (default `claude-haiku-5-5`); no spare-quota job starts (the backlog job, Scout, labelling and UX judging all see a closed window).
- **normal:** as today.
- **wild:** spare-quota jobs may use the whole weekly window: the window opens any time before the reset (not only in the last 24 h) and up to 100 % used (not 85 %). The other spare-quota rules stay (no delivery waiting, a free slot, `improve.max_usd_per_week`).
- It never touches a task's own caps, the daily or weekly cap, or any security setting.

## Learner feed

**D13.** 054's nightly `crew metric put --batch` also sends, for the day: `switchboard.spend_usd` (total known dollars), `switchboard.spend_usd.<role>` per role, and `switchboard.tokens_per_merged_pr.<role>` (counted tokens of the merged PRs' tasks and children by role, divided by the merged count; left out on a day with no merge). Role names go through 054's `metric_name` (`agent · build` → `agent_build`).

## Tests

Each task's own tests, then one E2E world (`tests/e2e/test_spend_world.py`): seeded usage gives the right top spenders; a 4× task gets one note (and not a second); crossing a daily cap drains the fake crew once; frugal changes the judge and helper model. A Look spec for the Spend tab and the Home controls at phone and desktop width, light and dark.

## Not here

Re-pricing old runs (045's `usage reprice`), subagent-transcript pricing and the 5-minute/1-hour cache-write split (045): today's records do not keep the split. The Miner's wasted-token attribution (044).
