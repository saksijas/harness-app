<!-- Draft written by a Switchboard platform run on 2026-10-07 (planner t_5dd8ba2b69e3, summary only: its full plan file was lost) and recovered from its workspace or run log. Not reviewed: check it against main before building. -->

# Brainstorm + plan followup 004: self-maintenance

t_5dd8ba2b69e3 · done · plan

## Longest run message

I've written the design and the implementation plan for follow-up 004 under `.switchboard/`. No product source was changed. You were on your phone, so I didn't stop at the approval steps: every decision you haven't made is written down as an assumption, and the open questions are below.

**Design** (`.switchboard/004-self-maintenance-design.md`)
- **Approach:** each maintenance job becomes a new workflow type, `maintain`, on the existing workflow engine. Stack review was added the same way. Jobs get stall detection, budget caps, crash recovery, read-only checkouts and Telegram cards for free. I rejected a cron-style job runner (agents would lose stall detection and caps) and letting the orchestrator decide when to run jobs (unpredictable).
- **Scheduling:** a small schedule table checked by the daemon's existing tick, using the rules from the old Harness job-table notes (016). A restart never re-runs a slot, and downtime causes at most one catch-up run. "After each merged milestone" is detected as "the default branch moved", with a minimum gap between runs.
- **Each run** works in three steps:
  - Switchboard runs the job's commands itself, in the existing validation sandbox, against a fixed commit.
  - A read-only reviewer agent analyses the results. By default this is the Reviewer persona (Codex), like delivery reviews.
  - If the agent proposes a change, you get a Deliver/Dismiss card.
- **What reaches you:**
  - Switchboard, not the agent, decides whether the result is clean, findings, or a proposal.
  - It checks every file and line the agent cites against that commit.
  - A clean run is one line on the dashboard and sends no Telegram message.
  - A job that only looks at new code skips the agent entirely when there are no new commits.
- **Proposals:** Deliver starts an ordinary delivery, so the plan step, tests, review and one-PR rule all still apply. Maintenance runs never write to git or GitHub, and deletions only happen inside a delivery you approved.
- **Low priority:** deliveries always go first in the queue and one run slot is always kept free for them. Maintenance also has its own smaller budget caps, and doesn't start on an account that is more than 70% through its usage window.
- **Jobs covered:** security self-review, dead code, docs drift, dependencies, flaky tests and the ledger.
- **Deferred:**
  - **Live checklist:** its tests need real account credentials, which the sandbox exists to block.
  - **Small, separate follow-ups:** a "daemon is down" alert and per-kind Telegram rate limits.
  - **Later jobs:** worktree cleanup and a database integrity check.

**Plan** (`.switchboard/004-self-maintenance-plan.md`)
- 24 tasks (T0–T23) in 8 parallel waves, under the working name "M6"; the estimate is about 14 hours.
- Order:
  - harness and ledger estimate;
  - migration 11, config, output schema and schedule;
  - workflow type and low-priority queueing;
  - the check-running, analysis and report steps;
  - proposal-to-delivery and the scheduler;
  - CLI, API and dashboard, orchestrator tools and doctor;
  - the six jobs;
  - docs, then a final security review and full test run.
- End-to-end scenarios are written before the code, with deterministic artifacts, as AGENTS.md requires. Components tested on their own start with a list of the ways they could fail.

**Assumptions to confirm:**
- Jobs are configured per repo and are off until you enable them.
- Deliver starts a delivery, but the plan approval stays, so it's two taps.
- The dependency job only proposes and never opens PRs by itself.
- The first security run covers the last 7 days of commits, not the whole codebase.

**Open questions:**
1. Should clean runs stay silent on Telegram, or send one weekly "all clean" line?
2. For the security review, should only Critical findings alert you immediately, or every finding?
3. Should Deliver on a proposal also approve the plan, making it one tap instead of two?
4. While a proposal is waiting for your answer, should new runs of that job be skipped (what I assumed), or replace the pending card?
5. Are the default schedule times right?
6. Should the dependency job ever open PRs on its own, for example for patch-level updates only?
7. Should the live checklist run outside the sandbox as an explicit opt-in, or stay manual?

Files are in `.switchboard/`:
- 004-self-maintenance-design.md
- 004-self-maintenance-plan.md