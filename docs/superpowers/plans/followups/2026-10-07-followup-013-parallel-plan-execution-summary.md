<!-- Draft written by a Switchboard platform run on 2026-10-07 (planner t_35c8c020e32e, summary only: its full plan file was lost) and recovered from its workspace or run log. Not reviewed: check it against main before building. -->

# Brainstorm + plan followup 013: parallel plan execution

t_35c8c020e32e · done · plan

## Longest run message

I wrote the design and a 16-task implementation plan for follow-up 013 (parallel plan execution), using the brainstorming and writing-plans skills. No product source was touched, and nothing was run or tested; this is planning only. The milestone name **M6P** is a placeholder.

**Files**
- `.switchboard/013-parallel-plan-execution-design.md`: the design
- `.switchboard/013-parallel-plan-execution-plan.md`: the implementation plan

Both are under `.switchboard/`, which git doesn't show as changed (it looks ignored), so they're on disk but untracked. Task 1 of the plan copies the design into `docs/superpowers/specs/`.

**Recommended approach**
- **Parent and child deliveries.** A plan's `plan.json` gets a new version, `switchboard.plan/2`, with an optional `tasks` list (dependencies, owned files, shared "touched" files). When the operator approves a plan with two or more tasks, the parent delivery enters a new long-running Core step, `execute`, which does the scheduling.
- **Each task is a child delivery** on its own worktree, using the existing `tasks.parent_id`. It is branched from the integration head once its own dependencies have merged, and runs M4's build → freeze → validate → review. It ends in a new Core step, `integrate`, instead of `publish`.
- **This keeps M4's rules intact:** one workflow, one open step and one reservation per task. Capacity, stall recovery and the M4S isolation apply to each child unchanged.
- **Core merges without a checkout**, using git's `merge-tree` and `commit-tree`. The database holds the integration head, never a git ref, because workers can move refs.
- **Conflicts:** a conflict where both sides only added text at the same place keeps both blocks. Any other conflict sends the child back to a builder fix-up, which is checked and reviewed again. A model never resolves a conflict silently.
- **Light checks per task, full checks per wave.** Each validation command gets a `scope` (`task`, `gate` or `both`). The wave gate reuses M4's validation runner and the root check-worker without changes. A failed gate pauses new starts and merges, and asks `fix` / `retry_gate` / `cancel`.
- **Rest of the design:**
  - As-built notes from merged tasks go, fenced, into every later task's prompt.
  - A read-only review of each merged wave runs while the next wave builds.
  - After the last merge, M4's own freeze → validate → review → publish produces exactly one PR.
  - The dependency graph appears on the Telegram plan gate and the dashboard.

**Security issue found in the existing code:** a task can commit a `.gitattributes` file with `merge=union`, and git will then quietly "merge" its conflicts. M4's existing freeze conflict check is open to the same thing. The plan runs every merge with the repository's attributes switched off (this needs git 2.42 or newer, up from 2.38). It also refuses to merge while `.git/info/attributes` has content, since workers can write that file.

**Assumptions I made (the design lists all 14):**
- The feature ships behind `plans.enabled`, off by default until a live check passes.
- At most 3 tasks run at once, capped by `max_concurrent_runs`, which defaults to 2. So you'd need to raise that setting to see 3 in parallel.
- When two independent tasks own the same file, Switchboard makes one wait for the other instead of refusing the plan.
- A wave means a dependency level. Task starts never wait for a level; only the gates do.
- Plans run on the Python executor; approving one on a LangGraph workflow switches it to Python.
- Each plan starts from the default branch; plans don't overlap each other in v1.

**Open questions:**
1. Should the feature be on from day one for this repo, or off until the live checklist passes?
2. Do you want a "run as one build" button on the plan gate?
3. Is a default of 3 parallel tasks right, given the laptop allows 2 runs at once?
4. When a gate fails, should merges pause too, or only new starts (as 013 literally says)?
5. Keep the automatic "keep both blocks" rule for append-only conflicts, or always hand conflicts to a builder?
6. Keep wave reviews in v1 (they use reviewer capacity during the build), or ship them off?
7. Is "M6P" the right milestone name?

**Plan shape:** 16 tasks in 7 waves, estimated at 6.5–8 hours. The E2E scenario files are written first as expected failures and turned on task by task. One scenario checks that a plan without tasks still behaves exactly like M4. I recommend running it subagent-driven, because the merge path and the engine changes are where a mistake would cost the most.