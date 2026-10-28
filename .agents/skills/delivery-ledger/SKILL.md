---
name: delivery-ledger
description: Plan, track and report multi-task or multi-milestone software work: weighted progress %, estimate-before-start, actual time from git, done/slow/blocked reports with links, and a project ledger comparing estimates with actuals. Use when planning a milestone, running parallel subagent waves, reporting progress or completion, answering "how much is left / how long", or after an unattended run.
---

# Delivery ledger

A way to plan and report work so the operator always knows:
- what is done
- what it cost
- what is left and how much it weighs
- why anything was slow or blocked

The ledger is kept for the whole project and compares every estimate with the actual, so later estimates get better.

## The three artifacts

1. **The project ledger**: one file per project, for example `docs/<area>/ledger.md`, committed. It holds:
   - progress (weights, done, %)
   - one section per milestone with its estimate, actual, gap and cause
   - rates (minutes per task, wave length, review cost)
   - lessons

   Create it if it doesn't exist, using the template below.
2. **Controller notes**: a scratch log, not committed. Append one line per event:
   - task dispatched or merged (with SHA)
   - ruling made
   - review verdict
   - stall noticed

   Give each event a timestamp. This is the raw material for actuals and the execution record.
3. **Execution record**: one per milestone, committed next to its plan. It says:
   - what was built and its commits
   - deviations from the plan
   - review findings and their fixes
   - final counts
   - open items

## Weights and progress %

- **Weight a milestone by the number of tasks in its plan.** Count headings with `grep -cE '^##+ Task [0-9]+' plan.md`.
- **Check the count against a size judgement.** If the two disagree by more than ~10%, say so and explain why (for example, one task is a whole engine).
- **Unplanned work** (such as cleanup or release) gets a stated guess, marked "(not planned yet)".
- **Progress** = done tasks / total tasks. Show the table (milestone | tasks | done | status) and the total %.
- **Be honest about precision.** It's "≈ 69%", not "68.9%". Say what the % means: tasks done, not effort spent.
- **When the % drops as scope grows, say so.** The total grew; nothing was lost.

## Estimate before starting (never skip this)

Before a milestone's build starts, add its estimate to the ledger with a timestamp:
- tasks
- waves
- wall-clock hours (with and without a stall buffer)
- the weight in the project

Derive it from the ledger's **rates** section, not a gut feeling. With no rates yet, start from these and replace them as data comes in:

| work | rate |
| --- | --- |
| small or medium task | 10–15 min active |
| large task (engine, security-critical path) | 20–25 min active |
| parallel wave (3–6 tasks, subagents) | 25–50 min small, 1–1.75h large |
| final review + fix round per milestone | 1.5–2h (budget it every time; reviews usually find something real) |
| unattended run | add a 20–30% stall buffer |

**Never edit an estimate.** A revised estimate is a new dated line under it. The gap is the data.

## Actuals come from recorded facts

Use git and PR data, never memory or an agent's account of itself.

- **Merge timestamps per wave:**
  ```
  git log --reverse --format='%ci %s' <base>..<branch> | grep Merge
  ```
- **Size:**
  ```
  gh pr view <n> --json commits,changedFiles,additions
  ```
- **Active time:**
  1. Get the commit dates with `gh pr view <n> --json commits -q '.commits[]|.committedDate'`.
  2. Sort them and sum the gaps of 90 minutes or less. A bigger gap starts a new session and counts as idle.
  3. Report three numbers: calendar span, active time, and number of sessions.
- **Stalls:** time agents sat with no progress (usage limit, account switch, hung tool). Take it from the controller notes and count it separately. Stalls are real cost and must not be hidden inside "active".
- **Backfill:** for past milestones without an estimate, fill in the actuals only and mark the row "no estimate recorded".

## Reports

### Progress report (on request, or at each wave boundary)

Lead with the state, then a table. Keep it short:
- **Done:** what merged since the last report, with SHAs or PR links and test counts. Use Core- or CI-measured counts, not agent claims.
- **Running:** each agent and what it's doing.
- **Slow or blocked:** the cause and what unblocks it. If there's nothing, write "nothing".
- **Left:** tasks remaining, the %, and time remaining from the rates.

### Completion report (milestone shipped, or the end of an unattended run)

The operator must be able to read it in under a minute and never have to ask "why?". It contains:
1. **Done:** each PR link, what it delivers in one line, commits, test and E2E counts, review verdicts.
2. **Time:** estimate vs actual, broken down by stretch (spec/plan, each wave, review and fixes, stalls).
3. **Slow:** each stretch that ran over, with its recorded cause.
4. **Blocked or open:** what needs the operator, since when, and the one action that unblocks it.
5. **Decisions made unattended:** each with where it's recorded.
6. **Next:** what starts next and its estimate.

Put bad news in the first lines. "Only M4 shipped overnight; here's why" goes before the details.

## Running parallel waves (subagent-driven)

- **Dependency graph:** build it from the plan. Start a task as soon as its own dependencies have merged; don't wait for the whole previous wave. That saves 30–60 min per wave.
- **Maximum safe parallelism.**
  - Launch every unblocked task at once.
  - Overlap milestones: start the next milestone's early tasks on the current integration branch, and merge the earlier one in as it lands. That saved about 3h on M4b.
  - Don't wait between milestones by default.
- **Light checks per agent, full suite per wave.** Agents run their own tests, the touched suites and E2E. The controller runs the full suite once per wave as the gate. Per-agent full suites on one machine were the biggest slowdown.
- **Briefing:** each agent gets a shared briefing with the rules (tests first, no deletes, fenced shared-file edits, no live quota), the plan section, and the as-built notes of the tasks it depends on.
- **As-built notes:** after each merge, append that task's real interface (names, signatures, fixtures, error classes) to a notes file. Every later agent reads it. Where plan and code differ, the code wins.
- **Overlapping reviews:** run a read-only review of merged tasks while the next wave builds.
- **Watch for stalls.** Don't only wait for completion notices. If an agent has gone quiet for well past its usual wave time, check its branch for commits and nudge or resume it. Record the stall and its cause.
- **Merging:**
  - Run the touched tests after each merge, and the full suite at each wave gate.
  - After merging a fix branch, rerun the tests of tasks merged after that fix branch started, because signatures may have changed.

## When a milestone ships

1. Fill in its actual in the ledger: wall-clock, active time, stalls, per-stretch breakdown.
2. Add the gap and its cause. Update the rates if they moved.
3. Add any new lesson, one line, numbered.
4. Update the progress table.
5. Make sure the execution record links its PRs and final counts.

## Ledger template

```markdown
# <Project> delivery ledger

Rules: estimate before starting; never edit an estimate; actuals from git and PR data; stalls counted.

## Project progress
| milestone | tasks | done | status |
| --- | --- | --- | --- |
| **total** | **N** | **D** | **≈ X%** (date) |

## Milestones
### <milestone>
| | |
| --- | --- |
| **estimate** (date) | tasks, waves, hours (± stall buffer) |
| actual | wall-clock, active, stalls; per-stretch breakdown |
| gap and cause | |

## Rates (update as data comes in)
## Lessons
```
