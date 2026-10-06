# 006 — Stall recovery (M4R)

**Status:** shipped (M4R, PR pending): [design](../specs/2026-10-05-switchboard-m4r-stall-recovery-design.md), [plan](../plans/2026-10-05-switchboard-m4r-stall-recovery.md), [execution record](../plans/2026-10-05-switchboard-m4r-stall-recovery-execution.md). It followed M4S and comes before M5. It took over the stall half of 001. The live checklist (L1-L12) is pending the operator; the open items are in the execution record.
**Added:** 2026-10-05, by the operator.

## Asked for

- A heartbeat every N minutes. A run with no tool call and no git change is marked stalled.
- On the first stall, restart once in the same worktree from the last checkpoint (plan plus diff).
- On a second stall, Telegram asks: continue / scrap / hand to you.
- A wall-time cap and a $ cap per task, so a loop can't burn quota.

## Today

- **Retry and recovery:** retry-step and restart recovery exist (M4), but nothing detects a stall.
- **Failure questions:** these exist, but there is no "stalled" question.
- **Caps:** correction cycles, fix-ups and output retries are capped. Time and spend are not.

## Done looks like

- **Heartbeat.** A Core-measured heartbeat per run: last tool call, last git change in the worktree, last output. The thresholds are settings.
- **First stall.** It is recorded as an event. The run is stopped and restarted once with the approved plan plus the current diff as the checkpoint prompt.
- **Second stall.** A Telegram question (continue / scrap / take over) with the recorded cause.
- **Caps.** Per-task wall time and token or $ caps are recorded from runtime usage. Reaching one asks the operator; it never silently stops.
- **Fatal vs non-fatal hooks.** Repo setup and teardown hooks are marked fatal (they stop the run) or non-fatal (they warn), as in Symphony's lifecycle (see 011).

## Hook policy (outside reviewer's answer, 2026-10-05; binding for M4R)

- **Configured per hook.** Each hook says whether it is fatal or non-fatal.
- **Fatal by default:** anything lifecycle-critical, or that mutates git or gates a merge. That covers workspace setup, checkout, required tests and the push/PR step. If a fatal hook fails, the run fails.
- **Non-fatal by default:** side effects that can fail without killing the task, such as Telegram or Slack notifications, metrics, and optional lint. A failure is recorded and the run continues.
- **No agent-registered hooks.** Agents can never register or change hooks. Hooks live in operator config, behind the agent-config gate.
