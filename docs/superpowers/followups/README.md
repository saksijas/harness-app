# Switchboard follow-ups

Feature ideas and upgrades for after the first release (M4 → M4L → M4b → M5). The operator
drops ideas here, and each one waits until it is picked into a milestone.

## How to use this directory

- **One idea, one file:** `NNN-short-name.md`, numbered in the order it was added.
- **Status line** at the top of each file. It is one of:
  - `idea`: written down only
  - `ready`: the problem and acceptance criteria are clear enough to plan
  - `planned (Mx)`: in a milestone's spec and plan
  - `shipped (Mx, PR #n)`
- **Format:** keep each file short. State the problem in the operator's words, what "done" looks like, and any open questions. Specs and plans still live in `../specs/` and `../plans/` once an idea is picked up.
- **History:** never delete a file. Mark it `dropped` with the reason instead.

## Index

| # | title | status | source |
| --- | --- | --- | --- |
| [001](001-work-report.md) | Work report: completion breakdown with links, and why anything was slow or blocked | ready | operator, 2026-10-05, after the overnight M4 run |
| [002](002-deferred-from-m4.md) | Items deferred from M4 (PR reviewer bot, reviewer-fix, auto-merge, per-account OS users, agent-config `@path` imports) | idea | M4 execution record |
| [003](003-self-improvement.md) | Self-improvement: Switchboard proposes and delivers its own improvements from run evidence, operator friction and the research radar | idea | operator, 2026-10-05 |
| [004](004-self-maintenance.md) | Self-review, cleanup and maintenance: scheduled security self-review, dependency, flaky-test, dead-code and docs-drift jobs | idea | operator, 2026-10-05 |

Outside signals for these live in [../research/](../research/README.md) (the research radar).
