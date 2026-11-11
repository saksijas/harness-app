# Review lessons: aiming at one shot, one review

Every reviewed task leaves a record here. The goal is that over time a task
passes its first review (one shot) and needs only that one review.

## How it works

1. A task's PR gets Switchboard's own reviewer (`switchboard pr-review run`).
2. Each Critical or Important finding is classified:
   - **gap**: the brief or plan lacked what the implementer needed. The lesson goes to plan writing.
   - **slip**: the brief had it and the implementer missed it. The lesson goes to implementers.
   - **integration**: it only shows across tasks. The lesson goes to the plan's wave and interface design.
3. One line per lesson, worded as a rule. If a lesson repeats, its count goes up instead of adding a line.
4. Every implementer brief ends with the **Implementer lessons** below. Every plan is checked against the **Plan lessons** before it starts.
5. `scores.md` keeps one row per task. Watch the first-pass rate and reviews per task fall over time.

## Implementer lessons (appended to every brief)

| # | Rule | Seen | From |
|---|---|---|---|
| I1 | Write one test for every case the brief names explicitly, before anything else. | 1 | 083 S1 |
| I2 | A gate or check fails closed: errors, no data and a dead service are failures, never a pass. | 1 | 083 S3 |
| I3 | Every branch of a script or hook (each file type, each exit path) gets one test. | 1 | 083 E1 |
| I4 | Anything that retries or polls has a failure path: a dependency that keeps failing must back off and say why, never loop or show "loading" forever. | 1 | 083 S2 |
| I5 | A claim in the report ("offline still works", "no pixel change") needs a check or test that proves it. A passing build is not that proof. | 1 | 083 F1 |
| I6 | Code that measures layout (scroll offsets, sizes) gets one real-browser test; jsdom can't catch it. | 1 | 083 F1 |

## Plan lessons (checked before a plan runs)

| # | Rule | Seen | From |
|---|---|---|---|
| P1 | Check every file path the plan names. A path that doesn't exist yet is written "Create:"; otherwise use the real path. | 1 | 083 S3 (switchboard/AGENTS.md did not exist) |
| P3 | A one-time proof (a frozen snapshot, a before/after diff) stays in the commit that made it. It must not become a permanent test that every later task has to edit. | 1 | 083 C1 |
| P4 | Before a parallel wave, the plan names which task owns each shared file. | 1 | 083 C1 |
| P2 | A plan that profiles must name what happens to the finding (fix here, new task or follow-up), so it isn't lost in a report. | 1 | 083 S1 (the scorecard N+1 became S4) |
