# 068: Why is it waiting (stuck reason, no idle rounds, one nudge, cost cap)

Date: 2026-11-10. Brief: `docs/superpowers/followups/README.md` §068. Built
without an approval round (operator rule, 2026-11-10).

## Today

- A composed task's card says Working / Needs you / Idle. Nothing says who
  holds a task that sits still (jo-loans, 2026-11-06/07).
- Every wake that is not the operator's message costs the task one turn
  (`compose/caps.py count_turn_tx`), even when a builder's turn ended with
  nothing new and only a reviewer or CI can move the task.
- The heartbeat restarts a run that goes silent with no tool open
  (`silent`, 20 min) and fails it on the second stall, which wakes the
  orchestrator. A builder whose transcript stops growing while a tool stays
  open (a hung test, a watch command) is judged only at `tool_max_minutes`.
- The per-task budget (031 Task 8, F11/F12) raises one `budget.cap`
  question, Extend or Stop, and only notifies: spawns and messages go on.

## The change

### D1. One waiting reason, derived in Core (`compose/why.py`)

`why.classify(core, task_id, now)` reads existing rows only; nothing is
stored. First match wins:

1. **`needs_you` "⚠ Needs your call"**: a question of the task is pending
   (`caps.question_open`: plan, ask, cap, idle, budget, wakes, a CI push
   question) or its workflow is paused. Evidence: what is asked, since when.
2. **working** (no reason, `None`): a build agent is queued, running or
   waiting, or Core's plan graph is running.
3. **`loop` "⚠ Loop"**: `LOOP_TURNS` (3) counted turns since the last
   progress. Progress is a push of the task's branch (`task.branch_pushed`),
   a new agent, an answered question or the task's opening. Evidence: the
   turn count and the last progress.
4. **`waits` "⏳ Waits: …"**, only others can move it:
   - `reviewer`: a review agent is queued, running or waiting;
   - `CI`: a timer wait is armed (`wait_for(timeout)`, 057's wait for a CI
     run or a reset);
   - `a person`: the task has a PR and nothing of Switchboard's is at work
     (a human reviews or merges on GitHub).
5. Otherwise `None` (an idle task already gets the end-of-turn idle question).

Closed and finished tasks have no reason. Evidence lines are Core's words
(ids, kinds, times, counts), never agent text.

### D2. No idle rounds (`caps.count_turn_tx`)

A wake whose reason is `compose.wait_met` (an agent ended its turn) costs no
turn when no `task.branch_pushed` happened since the task's last counted
turn and `why.classify` says `waits`. Core records `compose.turn_free`
(`wake_id`, `who`) instead of `compose.turn`. If the orchestrator then acts on
the task in that wake (a tool's first touch, `_touched`), the turn is counted
as before: acting is a round.

### D3. One nudge, then escalation (`ComposeWaker.tick`)

A composed build agent whose run is `running`, not waiting for a limit
reset, and whose own transcript (`run_transcript` rows of kind `assistant`,
`tool_use` or `tool_result`) has no row newer than `QUIET_MINUTES` (45). Its
run's start counts when it has none. `runs.last_activity_at` is not read:
the runtimes touch it on every streamed chunk, so a watch command that prints
would never look quiet. `user` and `system` rows are what the agent is told
(Core's nudge among them), not its growth.

- no nudge since its newest own row: Core queues one message to the agent
  (`NUDGE_TEXT`, through `compose.agents.message`), a notebook line and
  `compose.agent_nudged` (`agent_id`, `run_id`, `quiet_since`,
  `transcript_seq`: that newest row's seq);
- nudged, and still no growth `QUIET_MINUTES` after the nudge: Core wakes
  the orchestrator once (`compose.agent_quiet`, a notebook line) and records
  `compose.agent_escalated`. Nothing more until the transcript grows again.

The heartbeat is unchanged; this adds a step for the case it leaves open.

### D4. The per-task cost cap stops new work

Once the task's budget is reached (`usage.cap_reached`, any of its three
caps; the composed agents' spend included), a non-operator wake's
`spawn_agent` and `message_agent` on the task are refused with
`BUDGET_REACHED` ("… budget reached: the operator raises the cap or drops
the task"), and Core's own continue (057 D2) wakes the orchestrator instead
of sending. Runs in flight are not stopped. The operator's own message is
never refused. The question's buttons read **"Raise cap +50%"** (the
`extend_percent` in force) and **"Drop"**. Their actions stay `extend` and
`stop`, so stored answers and the engine are unchanged. This replaces the
031 Task 8 "notify only" rule for new work (HOW-IT-WORKS §3b is updated).

### D5. "Why stuck" on the task card

`TaskCardOut.why` (`kind`, `who`, `label`, `evidence`) for a composed task
with a reason; `None` otherwise. The card shows the label and a **Why stuck**
disclosure with the evidence as text nodes.

## Decisions outside the brief

- "A round" is the orchestrator turn of 031 Task 8. 055's GitHub review
  rounds already need a moved head before a recheck, so they spend nothing
  on a builder's answer without a push.
- `LOOP_TURNS = 3` and `QUIET_MINUTES = 45` are constants, not settings or
  crew knobs, like `TURN_RENEW`.
- "A person" covers a PR that waits on GitHub. An agent waiting for an
  account reset is still `working`, as the heartbeat and limit waits own it.
- All three budget caps (minutes, tokens, cost) stop new work, because the
  budget is one question with one cap at a time.

## Not in this item (follow-ups)

- Plan-graph builders (013) are Core's, so D4 does not hold their next
  start. Follow-up: gate `plan_run`'s start on the budget too.
- The reason on Telegram and Home's lists (only the card shows it).
