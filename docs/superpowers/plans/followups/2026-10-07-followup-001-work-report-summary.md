<!-- Draft written by a Switchboard platform run on 2026-10-07 (planner t_b134c5be09fd, summary only: its full plan file was lost) and recovered from its workspace or run log. Not reviewed: check it against main before building. -->

# Brainstorm + plan followup 001: work report

t_b134c5be09fd · done · plan

## Longest run message

I wrote a design and a 12-task implementation plan for what's left of follow-up 001: the per-delivery work report and the digest. The stall detector that shipped in M4R is left as is; the report only reads what it records. No product source changed, and I didn't ask you anything mid-way; every choice I made for you is listed below.

**Design (`.switchboard/001-work-report-design.md`)**
- **How it works:** a new read-only package, `sb/report/`, builds each report on demand from rows Switchboard already records. Nothing is stored separately and there is no backfill, so it also works for deliveries from before the upgrade. The only schema change is one new database index (migration 11) to keep digest queries fast.
- **Per delivery:**
  - PR link and state, commit count and compare link.
  - Test counts from the validation receipts, review verdicts with packet counts, and artifact links.
  - Wall time split into plan, build, validate, review, corrections, publish, "waiting on you" and other. The plan includes a test that these always add up to the total.
- **Slow:** a step is called slower than usual only when it ran more than twice its median over your last 20 deliveries, and only once there are at least 5 of them. Otherwise it's listed as "delayed", and only when Switchboard recorded a cause: capacity wait, usage limit, stall, validation infrastructure error, cap reached or account switch. If nothing was recorded, it says "no recorded cause".
- **Digest:** four sections in this order: Blocked (each with a link to its question), Completed, Slow, then Issues (each with a copyable bug-report draft).
- **Where you see it:**
  - **"PR opened" message:** gains one summary line and a report link. If the report fails for any reason, the old message goes out unchanged.
  - **Telegram:** `/report`, plus a "welcome back" digest when you message after 6+ hours away.
  - **Dashboard:** a `/report` page and a Report card on each task.
  - **CLI:** `switchboard report` prints Markdown you can paste into an execution record.
- **What stays off Telegram:** Linear titles, review packet text, tool summaries and agent messages. The plan adds canary tests for this.

**Plan (`.switchboard/001-work-report-plan.md`)**
- The end-to-end scenarios are written first, as AGENTS.md asks. One replays your overnight run: two correction rounds, a usage-limit stall, a delivery stuck at the plan gate, then you come back after 9 hours.
- 12 tasks in 6 waves, roughly 6–8 hours. I recommend subagent-driven execution, because each task hands typed objects to the next.
- Some steps say "verify with grep" because I only partly read the files involved; each one names the exact command to run.
- Adding the summary line to "PR opened" changes the saved test artifacts of every existing scenario that sends that message. Task 7 rewrites them on purpose, and the only change allowed in that diff is the notice text.

**Something to check now:** today's "PR opened" message is built from the task's own title (`publication.py:696`). For a Linear delivery that title may be the issue's title, which the Linear ruling keeps out of operator messages. The plan switches it to Switchboard's own title, but it may deserve a separate small fix sooner.

**Decided for you (defaults in brackets):**
1. Is "welcome back" after 6 hours right, and should it stay silent when nothing happened? [6 h, silent]
2. Do you want a morning digest by default, and at what time and time zone? [off; it's a setting]
3. Should the report show whether a PR is merged or closed now? That needs a GitHub read. [shows the state recorded when the PR was opened]
4. Should the orchestrator get a read-only report tool, so "why was it slow?" in chat answers from recorded facts? [no]
5. Should the digest also cover the controller's own build waves? [no; they'll appear once follow-up 013 runs them inside Switchboard]
6. Do you want the summary line on "PR opened", or only the link? [the line]
7. Should bug reports stay copy-only, or open a GitHub issue once follow-up 010 lands? [copy-only]

Files are in `.switchboard/`:
- 001-work-report-design.md
- 001-work-report-plan.md