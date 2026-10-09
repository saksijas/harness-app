# Switchboard copy guide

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

A colour never carries a status alone: every ring has an icon, and the label is always text or `aria-label`.

## Helpers

- `roleName(role)` (`lib/status.ts`): "Builder", "Planner", ... for a run's role.
- `statusLabel(status, minutes)` (`lib/status.ts`): the table above.
- `relativeTime(iso, now)` (`lib/chatTime.ts`): "just now", "4 min ago", "2 h ago", "Mon", "28 Sep". Put `fullStamp(iso)` in the `title`.
- `short_title` (`sb/core/models.py`, `TaskOut.short_title`): the card title; the detail page keeps the full text.

## Applied in Phase 0

| Before | After | Where | State |
|---|---|---|---|
| `{role} · {account} · {time}` run meta lines | `{roleName(role)} · {relative time}`; account under Details | `pages/Agents.tsx`, `components/CrewRow.tsx` (old `ChatAgents` panel removed in Task 17), `pages/RunDetail.tsx` header (status sentence; worker line is inside Details), `components/Inbox.tsx` run rows | Agents, CrewRow, RunDetail: already applied (Tasks 5, 11, 16, 17). Inbox run rows: applied here |
| "Delivered PRs" | "Ready to review" | `components/Inbox.tsx` group heading (the group was titled "Delivered", not "Delivered PRs") | applied here; the status label itself already applied (Task 2) |
| "Failures" | "Stuck" | `components/Inbox.tsx` group heading (empty text "Nothing is stuck.") | applied here; the status label already applied (Task 2) |
| "egress" | "Internet access" | `components/EffectiveSetup.tsx` (inside the run's Details) | applied here |
| "usage weekly {n}%" | "{n}% of weekly limit used · resets {weekday}" | `components/UsageMeter.tsx`, Settings account cards | already applied (Task 22) |
| "health: ok" | "Healthy" / "Can't reach account — Check now" | `components/HealthDot.tsx` | already applied (Task 22) |
| New task mode help | build: "Makes the change in its own copy of the repo and commits it"; plan: "Investigates and proposes, changes nothing"; review: "Reads a PR and comments" | `lib/modes.ts` (modes `code`, `plan`, `review`; `review_stack` and `deliver` keep their longer help) | applied here |
| "What should the agent do?" | "Describe what you want done — the more context, the better" | `pages/NewTask.tsx` textarea placeholder | applied here as the placeholder; the label stays because unit tests and Playwright flows find the field by it |
| "Interrupt and send" | "Send now (interrupts current step)" | `pages/RunDetail.tsx` | already applied (Task 11) |
| UTC or absolute times in list rows | relative, absolute in `title` | `relativeTime` in `lib/chatTime.ts`; `pages/Agents.tsx`, `components/Inbox.tsx` | applied here (helper new). RunDetail already uses "just now" / "N min ago" (Task 11). `ago()` in `lib/format.ts` ("3m ago") remains for `LinearCard` and `NoticePill`: not list rows |
| Telegram one-line heads use `short_title` | not applicable | `sb/channels/render.py` heads | not applicable: no head repeats the full title in its body (the body is the plan, question or failure text and ends in a Details link), so each head keeps `agent_title(task)` |
