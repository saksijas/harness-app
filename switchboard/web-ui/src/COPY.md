# Switchboard copy guide

<!-- 083 T2 -->Visual and component rules are in [`../DESIGN.md`](../DESIGN.md); this file is wording only.<!-- end 083 T2 -->

Every visible string follows these rules. Statuses come from one vocabulary
(`lib/status.ts` and `sb/status.py`), identical on every surface.

## Rules

1. Lead with what's happening and what (if anything) you need to do. Polaris: explain what's wrong and what to do.
2. Sentence case, contractions, active voice (Mailchimp).
3. Agents are named by role/persona ("Builder"), and accounts and model IDs are subtext.
4. Relative time ("4 min ago"); absolute on hover/long-press.
5. No internal identifiers in primary text (run ids, event names, absolute paths). Put them in "Details."
6. Never blame the user, and no exclamation marks in errors. Personality is fine in empty states, never in errors (Polaris: errors "are not the place for hyperbole").
7. Status labels come from one fixed vocabulary (below), identical on every surface.

## Status vocabulary

| Status | Comes from | Label | Ring (tone + icon) |
|---|---|---|---|
| `up_next` | task `queued` | Up next | neutral outline, clock |
| `starting` | run `starting` | Starting… | working, pulsing, dots |
| `working` | run `running`, heartbeat current | Working | working, spinning, spinner |
| `waiting` | run `idle` (its turn is over, waiting on the orchestrator) | Waiting | neutral, pause |
| `needs_you` | run `waiting`, or an open question or approval on the run | Needs you | attention, hand |
| `stuck` | run `failed`, or task start failed | Stuck | danger, alert |
| `ready` | task delivered, PR open | Ready to review | success, eye |
| `done` | run `done`/`stopped` with nothing to review, or PR merged/closed | Done | success, check |
| `quiet` | run `running`, heartbeat `stale` | Quiet for {n} min | attention, dim, moon |
| `failed` | a task whose step failed (`stage.reason` `error`), or its PR's checks fail (P2e Task 3) | Failed | danger, x |
| `draft` | a task not started (P2e Task 3) | Draft | neutral, edit |
| `cancelled` | a cancelled task, or a PR closed without merging (P2e Task 3) | Cancelled | neutral, x |

**Tasks (P2e Task 3).** `statusOfTask(task)` reads `TaskOut.stage.reason` (sb/web/task_stage.py) and gives one pill in strict priority: needs you > stuck > failed > working > waiting (capacity, then Up next) > draft > ready > done > cancelled. `rollUp(pills)` picks the worst. `sentenceOfTask(task)` is the one status sentence ("Waiting for you to approve the plan.", "Builder is fixing review notes (round 2 of 3)."). `<StatusPill>` shows any of them; `<StageStepper>` shows the pipeline.

A colour never carries a status alone: every ring has an icon, and the label is always text or `aria-label`.

## Helpers

- `roleName(role)` (`lib/status.ts`): "Builder", "Planner", ... for a run's role.
- `statusLabel(status, minutes)` (`lib/status.ts`): the table above.
- `relativeTime(iso, now)` (`lib/chatTime.ts`): "just now", "4 min ago", "2 h ago", "Mon", "28 Sep". Put `fullStamp(iso)` in the `title`.
- `<SnapshotStatus>` (`components/SnapshotStatus.tsx`, 083 S2): a page read from a server snapshot says "As of 3 min ago · Refresh" (the age from `relativeTime`, `fullStamp` in the `title`), and "Refreshing…" while a refresh runs. A failed refresh says "Couldn't refresh: <reason>. Retry" (after the age when there is one), also when the snapshot was never filled.
- `short_title` (`sb/core/models.py`, `TaskOut.short_title`): the card title; the detail page keeps the full text.

## The PR row (P2e Task 4)

`components/PrRow.tsx` says a pull request's state in one word with a glyph: "Open", "Draft", "Merged", "Closed", "Watching paused". Its checks are counts: "3 of 3 passed", "1 failing", "1 of 3 passed, the rest running"; with nothing counted, "Checks passed", "Checks failing", "Checks running", "No checks", "Checks not read yet". Comments read "2 open comments". The actions are "Re-watch", "Stop" (with Undo) and "Open on GitHub".

The task page's stage cards say where a stage is in a few words: "not started", "approved v2", "v2 waiting for you", "fixing review notes", "2 of 2 passed", "changes requested (1)", "not opened yet". The header's sentence comes from `sentenceOfTask` and its one button from `next_action`.

## Applied in Phase 0

| Before | After | Where | State |
|---|---|---|---|
| `{role} · {account} · {time}` run meta lines | `{roleName(role)} · {relative time}`; account under Details | `pages/Agents.tsx`, `components/Crew.tsx`, `pages/RunDetail.tsx`, `pages/TaskDetail.tsx` (run rows: role as link text, run id/runtime/account/branch under Details) | already applied (Tasks 5, 11, 16, 17); TaskDetail applied here. The old `components/Inbox.tsx` groups were replaced by Task 15's `pages/Inbox.tsx` |
| "Delivered PRs" | "Ready to review" | `pages/Inbox.tsx` section label | already applied (Task 15); the status label (Task 2) |
| "Failures" | "Stuck" | the unified Inbox has no Failures group; stuck items show the "Stuck" status | not applicable (Task 15 removed the group; status label already applied, Task 2) |
| "egress" | "Internet access" | `components/EffectiveSetup.tsx` (inside the run's Details) | applied here |
| "usage weekly {n}%" | "{n}% of weekly limit used · resets {weekday}" | `components/CapacityBar.tsx` (Settings account cards, Home strip) | already applied (Task 22) |
| "health: ok" | "Healthy" / "Can't reach account — Check now" | `components/HealthDot.tsx` | already applied (Task 22) |
| New task mode help | build: "Makes the change in its own copy of the repo and commits it"; plan: "Investigates and proposes, changes nothing"; review: "Reads a PR and comments" | `lib/modes.ts` (modes `code`, `plan`, `review`; `review_stack` and `deliver` keep their longer help) | applied here |
| "What should the agent do?" | "Describe what you want done — the more context, the better" | `pages/NewTask.tsx` textarea placeholder | applied here as the placeholder; the label stays because unit tests and Playwright flows find the field by it |
| "Interrupt and send" | "Send now (interrupts current step)" | `pages/RunDetail.tsx` | already applied (Task 11) |
| UTC or absolute times in list rows | relative, absolute in `title` | `relativeTime` in `lib/chatTime.ts`; `pages/Agents.tsx`, `pages/Inbox.tsx`, `components/LinearCard.tsx`, `components/NoticePill.tsx` | applied here (helper new). RunDetail already uses "just now" / "N min ago" (Task 11) |
| Telegram one-line heads use `short_title` | not applicable | `sb/channels/render.py` heads | not applicable: no head repeats the full title in its body (the body is the plan, question or failure text and ends in a Details link), so each head keeps `agent_title(task)` |
| Raw ids in primary text (rule 5) | role names and "Open run" / "Open task"; ids, phase, branch, event kinds under Details | `components/QuestionCard.tsx` links, `pages/TaskDetail.tsx` (header, run rows, event log, activity headings), `components/WorkflowTimeline.tsx` (branch, finding id, publication step words) | applied here (C29) |
