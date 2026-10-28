# Meeting to plan

How to get from a meeting to a spec, a plan and an ETA, quickly and in a form anyone can
check. The skill is [`meeting-to-plan`](meeting-to-plan/skill/SKILL.md), with one template per
artifact in [`meeting-to-plan/skill/templates/`](meeting-to-plan/skill/templates/). Its spec is
[2026-10-28-meeting-to-plan-process.md](../specs/2026-10-28-meeting-to-plan-process.md).

The skill belongs in `.claude/skills/meeting-to-plan/`, next to `delivery-ledger`. The agent
that built it could not write there, so it lives here until the operator moves it:
`git mv docs/superpowers/process/meeting-to-plan/skill .claude/skills/meeting-to-plan`.
It is for the operator's own Claude Code sessions. Switchboard agents do not load repo skills
(`runtimes/claude.py`, M4S Task 19).

## Why

The first run (the "Oleg transcript") took about 4 hours, from 09:22 to 13:12, and most of it
went into steps 2–7. The skill gives each step an output, a "done when" check and a time box,
so the next run can be timed against this baseline.

## Steps

| # | step | output | time box |
| --- | --- | --- | --- |
| 1 | **Intake**: read the transcript and screenshots, and pull out every ruling with its timestamp | `rulings.md` | 20–30 min |
| 2 | **Look around before asking**: the canonical ticket, its dependencies, open/stale PRs, precedent; record where the ticket and the call disagree | `look-around.md` | 30–45 min |
| 3 | **Reconcile and ask**: resolve the conflicts from evidence, and ask the rest in one message | `questions.md` | 15 min |
| 4 | **Spec**: what will be true, each item traced to a ruling | `spec.md` | 30–45 min |
| 5 | **Plan**: tasks, files, waves, validation | `plan.md` | 30–45 min |
| 6 | **ETA**: from the `delivery-ledger` rates, dated, never edited | `eta.md` | 15 min |
| 7 | **Hand off**: one message with links, bad news first | message | 10 min |

Steps 1 and 2 are the operator's own. Steps 3–7 are inferred from the first run's outputs
and will be updated once the operator's full step table is written down.

The time boxes add up to about 2.5–3.5 hours of active work for an hour-long call, plus the
operator's answer time.

## Two rules

1. **The call is the source of truth for intent.** Every ruling keeps its timestamp, so a
   quote can be checked later.
2. **Look before you ask.** The useful findings are where the ticket and the call disagree.

## Where the artifacts go

Into the target project's repository, one folder per meeting (`docs/meetings/YYYY-MM-DD-<slug>/`
unless that repo has its own convention). harness-app holds only the process.
