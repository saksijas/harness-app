# 001 — Work report: what got done, with links, and why anything was slow or blocked

**Status:** ready (its stall half shipped in M4R, see 006)
**Added:** 2026-10-05, by the operator, after the overnight M4 run

## The problem (operator's words, condensed)

The operator left an unattended overnight run. It did its tasks, but slowly. In the
morning they couldn't tell *why* it was slow until they asked. They want:

- a breakdown with links and data when work completes
- if something was blocked or went wrong, an explanation of it, shown up front

## What happened that night (the motivating case)

The plan was M4, then M4L, M4b and M5 as stacked PRs. By morning only M4 had shipped
(PR #9), and nothing up front said why:

- The final security review found a Critical issue (a macOS sandbox escape). That cost
  two fix rounds and a full re-verification.
- Agents stalled at a usage limit and an account switch. The controller waited for their
  completion notices instead of noticing the stall, and hours went by.
- None of this was visible without asking.

## What done looks like

Switchboard produces a **work report**: one per delivery and one digest per period (for
example "since you were last active", or a morning digest). The operator can read it on
the phone in under a minute.

1. **Completed.** For each delivery or milestone:
   - PR link and state
   - commits (count and range, linked)
   - test and verification counts (Core-measured receipts, not agent claims)
   - review verdicts with their findings counts
   - artifacts
   - wall time, split by step (plan, build, validate, review, corrections, publish)
2. **Slow.** Steps that took much longer than their usual time, with the recorded cause.
   Causes come from what Core recorded, never from an agent's own story:
   - waiting for capacity (which account, until when)
   - usage limit
   - account switch
   - retries
   - correction cycles (count, and what the review asked for)
   - a validation infrastructure error
   - an agent idle with no output
3. **Blocked.** Anything waiting on the operator or stuck:
   - the question
   - since when
   - what it blocks
   - the one action that unblocks it (a link to the question card)
4. **Issues and feedback.**
   - Failures and invariant breaks, and their outcome.
   - Stalls Switchboard detected: an agent or run with no progress for N minutes is flagged *while it happens*, not discovered in the morning.
   - Anything that should be a bug report or process change, pre-filled.
5. **Delivery.**
   - **Telegram:** a short summary with links.
   - **Dashboard:** the full report page.
   - **Process:** the same data in the execution record when a milestone ends.

## Notes

- Most of the data already exists in M4 as recorded rows: steps, runs, events, receipts,
  verdicts, publication ops and questions. This is mainly a read model plus rendering,
  plus a **stall detector**, which is the one new behaviour.
- The stall detector should fire a Telegram notice when a run makes no progress for a
  configurable time. That covers usage limits, a dead account or a hung tool. Each
  notice gives the likely cause and the fix.
- **The stall half shipped in M4R** ([006](006-stall-recovery-m4r.md)): Core measures a
  heartbeat per run, records each stall with its cause (`stalls`), sends the first-stall
  notice and asks on the second, and keeps per-task usage (`run_usage`, `task_budgets`) and
  hook runs (`hook_runs`). The report reads those tables and the `run.stalled`,
  `stall.*`, `budget.*` and `hook.ran` events; the task page's Health card and
  `GET /api/tasks/<id>/health` are its per-task half. What is left of 001 is the read model
  and the digest.
- Operator-facing text must use Switchboard's own titles for untrusted sources (M4L
  ruling D2).

## Open questions

- Digest timing: on demand, at a fixed hour, or "when I come back" (first message after
  N hours of silence)?
- Should the digest also cover the controller's own build process (subagent waves), or
  only Switchboard deliveries?

**Draft plans (agent-written, not reviewed):** [plans/followups/README.md](../plans/followups/README.md)
