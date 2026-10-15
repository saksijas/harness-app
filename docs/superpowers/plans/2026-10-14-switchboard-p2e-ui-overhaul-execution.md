# Switchboard Phase 2e (UI overhaul): execution record

This record goes with the [Phase 2e plan](2026-10-14-switchboard-p2e-ui-overhaul.md), the [UI review](../research/reports/2026-10-14-ui-review.md) it answers, and the [roadmap](../followups/README.md).

- The plan says what was meant to be built.
- This record says what was actually built, how the build ran, what the reviews and gates found, and what is still open.
- Where the plan and the code differ, this record describes the code.

Phase 2e rebuilds the dashboard:

- **Pages:** Home · Tasks · Chat · Settings.
- **Tasks:** every task shows its pipeline and one next action.
- **Look:** light and dark.
- **Baseline:** one feedback and component baseline across the dashboard.

There is no migration. This PR lands on main **first**: the 2b, 2c and 5a branches already merged this branch for its components (ruling X5).

## What was built

| Task | What | Size | Notes |
| --- | --- | --- | --- |
| 1 | Tokens, light mode, the CSS baseline | M | Four light values were darkened to reach AA contrast. The pre-existing `e2e:rp` failure was fixed here (R3) |
| 2 | Notice, EmptyState, Skeleton, ConfirmDialog, `withUndo`, `plainError`, and a sweep removing raw error text and `window.confirm` | L | Done waits out a 5 s Undo, then flushes with keepalive. A guard test stops raw `.message` and `confirm(` coming back |
| 3 | One status resolver: `TaskOut.stage`, `next_action`, StatusPill, StageStepper | L | When checks fail with rounds left, the task reads as Working (R4) |
| 4 | The task page: header, stage cards, Details panel, PR row | L | PR links are https only, and the brief is plain text |
| 5 | Home, the Tasks list, navigation and redirects; Deliver-first New task; `GET /api/home` | L | Query-flat reads (one query per table), and the handlers stay on the event loop (R8) |
| 6 | DecisionCard and the decision dock | M | Hotkeys act on the decision shown in the dock. Focus moves only after an answer made in the dock, and only to the dock region (R7) |
| 7 | Capacity bars, with pace and a stale state | S | Pace = used% minus window elapsed%, with ±5 points counting as on pace (R5) |
| 8 | Activity groups; a command palette that finds work; a failed-tool producer | M | `run.runtime.tool_result {tool_id, is_error}` comes from both runtimes (R9). Approving a plan from the palette takes a confirm (R10) |
| 9 | Settings regrouped into six groups, plus an Appearance choice | S | The saved theme is applied before the first paint |
| 10 | A sweep of every route, an accessibility pass, alias tokens removed, docs | M | Every route and task state, in both themes at both sizes. Stop watching waits out its Undo window (R11) |

## Method

- **Subagents.** Implementers ran on Sonnet, with Opus for Tasks 3, 4 and 5. Every task had its own review: Opus for Tasks 4 and 5, Sonnet for the rest, and Haiku or Sonnet for scoped re-reviews. One final whole-branch review ran on Opus.
- **Parallel work.**
  - Phase 2e ran at the same time as 2b, 2c, 3 and 5a.
  - Tasks 4, 5 and 6 ran in parallel, and so did 7 and 9.
  - Committed screenshots were restored after every run of `e2e:*`, so only the screenshots a task meant to change were committed.
- **Gate.** The controller ran the full test suite, every `e2e:*` suite and m2b, vitest and tsc. The web UI has no lint script; the token lint is a vitest test.

## Gates

| Gate | Result |
| --- | --- |
| After Task 5 merged | All 10 e2e suites passed: p2e 40, m4, m4l, m4b, m4r, m5, rp, p1, p2, m2b |
| All code (Tasks 1–10) | See the PR description: the full suite, every `e2e:*`, vitest and tsc |

## What the reviews found

The task reviews caught a real bug in every task. Among them:

- **Task 2:** a Done waiting out its Undo window was lost on page close and could be sent twice.
- **Task 5:**
  - Home left out tasks whose PR checks were failing.
  - The board ran N+1 queries.
  - The handlers moved to threads on the shared SQLite connection. A reproduction showed `IndexError` and reads of uncommitted data (**Critical**); R8 fixed it.
- **Task 6:**
  - The hotkeys answered the wrong decision.
  - The next card's buttons did nothing.
  - Focus could land on Deny or Allow-all after an answer made somewhere else.
- **Task 8:**
  - Failed tools read as successes.
  - Enter twice in the palette approved a plan.
- **Task 10:**
  - The sweep skipped four routes.
  - The README described the old UI.
  - Stop watching's Undo could never work (R11).

**The final review** found no Critical issues and seven Important ones, all fixed in one round:

- an unmount flushed every pending Undo in the app;
- pages threw away their data when a refetch failed;
- Home ignored PR-watch live events;
- the quota strip hid the account state;
- Enter started a delivery;
- Home's counts didn't match what it listed;
- the docs were stale.

## Rulings

The PR description lists every ruling with what it costs if wrong. These are the ones that change behaviour:

- **R4:** a delivery whose checks fail with rounds left reads as Working.
- **R5:** the pace rule for capacity bars.
- **R6:** a task blocked on capacity offers "See accounts".
- **R7:** where focus goes after a decision.
- **R8:** SQLite never leaves the event loop.
- **R9:** the failed-tool events.
- **R10:** approving a plan from the palette takes a confirm.
- **R11:** Stop watching waits out its Undo window.
- **R12:** a known gap ships: a workflow task can be listed twice on Home.

## Still open

- **Live check (Phase 0, L-P2e):** open the dashboard on a phone in daylight, and carry one delivery from start to finish from Home.
- **Deferred minors:** collected as roadmap item 025.
- **After this lands:** merge main into the 2b, 2c and 5a branches before their PRs open.
