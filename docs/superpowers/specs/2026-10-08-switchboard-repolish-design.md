# Switchboard repolish: phone-first, chat-first dashboard (design)

Status: design (2026-10-08) on branch `switchboard-repolish-spec` off `main` (`309364c`).
Docs only: this spec changes no product code.

Inputs:
- the operator's research and redesign plan, kept unedited in
  [`research/reports/2026-10-08-switchboard-repolish.md`](../research/reports/2026-10-08-switchboard-repolish.md)
  ("the research" below; section names refer to it);
- the code on `main` at `309364c`;
- the operator's decisions R1–R4 below (brainstorming session, 2026-10-08), and the rulings R5–R17
  made while designing Phases 2–5 (same table).

Paths: `web/` = `switchboard/web-ui/src/`, `sb/` = `switchboard/src/switchboard/`. If a later merge
moves a name, the code wins and the plan keeps the intent.

This is the one design for the whole repolish, Phases 0–5. It is organised in three parts:

- **Part I, Foundations (all phases):** information architecture, the status vocabulary, tokens,
  copy rules, libraries and the phase order.
- **Part II, Phases 0–1:** the shell, tokens and copy; the activity translator and the run page.
- **Part III, Phases 2–5:** one Inbox; the crew row and action cards in the chat; the Settings
  split; the command palette, task cards from the chat, templates and the keyboard map.

## Operator decisions (binding)

| # | decision |
|---|---|
| R1 | **All phases 0–5 are designed in this spec and ship in PR #49 (operator, 2026-10-08).** |
| R2 | **Dark only, near-black.** The research's token block replaces the warm light theme and the deep-space dark palette (PR #46/#47). No light mode, no `prefers-color-scheme` branch. |
| R3 | **The event→step translation lives on the backend; the browser only groups and renders.** One source of truth for every surface (dashboard, Telegram, crew notes). |
| R4 | **Old routes redirect, never 404.** Telegram links and bookmarks keep working. |
| R5 | **No Web Push** (earlier operator decision). The research's "push notifications" become the Inbox tab badge and the browser tab title count; Telegram keeps its own notifications. |
| R6 | **Snooze and done are events, not a table.** `inbox.snoozed` (`until`), `inbox.cleared` and `inbox.restored` on subject type `inbox`, subject id = the item key. No migration: the `events` table fits. A snooze ends at `until` or at the item's next activity, whichever comes first. |
| R7 | **Inbox items are computed on the server** by a pure `sb/inbox.py` and served at a new `GET /api/inbox/items`. `GET /api/inbox` stays as it is (the chat's cards read it). |
| R8 | **No bulk Pause all / Resume all.** There is no API for it, and pausing means interrupting live runs; per-row actions only. |
| R9 | **Crew notes are steps.** A crew avatar's note is its run's latest non-hidden step text cut to 60 characters; the avatar is the role initial on a role tint. No emoji, no LLM summary. |
| R10 | **Only notices get a message kind.** Migration (the next free number; 12 at `309364c`) adds `messages.kind TEXT` (null = chat). Account-health and orchestrator warnings write `notice`. Prompt rows (§9a of the chat UI spec) are not moved into the conversation API: question, approval, delivery and task-draft cards stay derived in the browser from `/api/inbox`, `/api/approvals` and `/api/overview`, the same data the Inbox shows. |
| R11 | **Task origin is recorded.** `task.created` events gain `origin` (`"orchestrator"`, `"dashboard"`, `"linear"`, `"telegram"`, `"workflow"`; older events: none) and `TaskOut.origin: str | None` serves it. A task-draft card shows for drafts whose origin is `orchestrator`. |
| R12 | **TL;DR first is a prompt rule.** The orchestrator's system prompt (`sb/orchestrator/prompt.py`) gains the rule; no post-processing of replies. Long replies fold by the chat's existing fold rule. |
| R13 | **Permission presets are grant shortcuts.** Three presets per repo over the existing grants API: "Ask me first" (revoke this repo's stored grants), "Edit freely in their own copy" (grant `read`, `bash_read`, `edit_in_worktree` to every role), "Edit and run commands" (adds `bash`). Each takes a duration (1 hour, today, until revoked). Read-only investigation is the Plan task mode, not a permission, and the copy says so. `yolo: true` stays a repos.yaml setting. |
| R14 | **The palette never acts destructively.** ⌘K commands navigate, open the New task sheet, open a run, task or question by short title, open a Settings tab and show the keyboard map. Stop, pause and grant stay on their pages. |
| R15 | **Templates are static.** Three chips in the New task sheet's empty state (Bug fix, Docs sync, Dependency bump) prefill the title prefix and a body skeleton. No server storage. |
| R16 | **Settings routes.** `/settings/general`, `/settings/connections`, `/settings/repositories`, `/settings/agents`, `/settings/permissions`, `/settings/advanced`. On phones `/settings` is a grouped list; on desktop it shows General with a sub-nav. |
| R17 | **Swipe has buttons.** Every swipe action (Inbox rows) also exists as a visible button in the row's ⋯ menu and as a key on desktop. |

## What exists today (main @ `309364c`)

- Six top-level links in `web/App.tsx` `Nav`: Inbox (`/`, `Overview`), Questions, Chat, New task,
  Personas, Settings, and a "live" text indicator.
- `web/pages/ChatPage.tsx`: the chat with an agents panel on the left (a drawer under 1100px).
  Approval, question, grant and "PR opened" cards already render in the chat (D2 of the chat UI spec).
- `web/lib/plainActivity.ts`: a frontend translator, one fixed sentence per tool and per run status,
  with no grouping and nothing hidden. `sb/activity.py` writes the secret-free one-line `summary`
  stored on `run.tool` events.
- `web/pages/RunDetail.tsx`: header, Activity log (raw events), Steer box, Files changed list.
- `web/styles.css` (2,307 lines) holds the warm/deep-space tokens. `web/themeContrast.test.ts`
  checks every text pair for WCAG AA in light and dark.
- Run statuses: `starting`, `running`, `waiting`, `idle`, `failed`, `done`, `stopped`
  (`ACTIVE_RUN_STATUSES` in `sb/core/models.py`). The heartbeat (`sb/core/heartbeat.py`) marks a run
  `stale` when it goes quiet.
- `TodoWrite` input is **not** recorded anywhere (`sb/activity.py` `_FIELD` has no entry for it), so
  there is no plan data to show yet.

---

# Part I — Foundations (all phases)

## 1. Information architecture

| Today | New home | Route |
|---|---|---|
| Chat (`/chat`) | **Chat**, the landing page | `/` |
| Questions (`/questions`) | **Inbox** (Phase 2 merges approvals, stuck runs, deliveries in) | `/inbox` |
| Inbox (`/`, `Overview`) | **Agents**: Needs you · Working · Up next · Drafts | `/agents` |
| New task (`/tasks/new`) | "+" action → bottom sheet over the current page | `/tasks/new` opens the sheet over Chat |
| Personas (`/personas`) | Settings › Agents & personas | `/settings/agents` |
| Settings | Settings (tab split in Phase 4) | `/settings` |
| "live" text | connection dot in the header; a banner only when offline or reconnecting | — |

Redirects (R4): `/chat` → `/`, `/questions` → `/inbox`, `/personas` → `/settings/agents`.
`/questions/:questionId`, `/runs/:runId`, `/tasks/:taskId`, `/tasks/:taskId/plan` and
`/stack-reviews/:reviewId` keep their paths.

**Phones (< 1024px):** a bottom tab bar with four items, icon plus label: Chat · Inbox (badge: count
of items that need you) · Agents (a pulsing dot while anything is working) · Settings. Height 56px
plus `env(safe-area-inset-bottom)`. Detail pages (run, task, question) push full-screen with a back
chevron; the tab bar stays.

**Desktop (≥ 1024px):** a left rail with the same four items; the content column; on Chat, the
agents panel on the right (it becomes the crew panel in Phase 3).

## 2. One status vocabulary

One function per side, and every surface takes its words from it:

- `web/lib/status.ts`: `statusOf(run | task) → Status`, `statusLabel(Status, opts) → string`,
  `ringFor(Status) → {tone, icon}`.
- `sb/status.py`: `status_label()` with the same table, used by Telegram texts and server-written
  sentences.

| Status | Comes from | Label | Ring (tone + icon) |
|---|---|---|---|
| `up_next` | task `queued` | Up next | neutral outline · clock |
| `starting` | run `starting` | Starting… | working, pulsing · dots |
| `working` | run `running`, heartbeat current | Working | working, spinning · spinner |
| `waiting` | run `idle` (its turn is over, waiting on the orchestrator) | Waiting | neutral · pause |
| `needs_you` | run `waiting`, or an open question or approval on the run | Needs you | attention · hand |
| `stuck` | run `failed`, or task start failed | Stuck | danger · alert |
| `ready` | task delivered, PR open | Ready to review | success · eye |
| `done` | run `done`/`stopped` with nothing to review, or PR merged/closed | Done | success · check |
| `quiet` | run `running`, heartbeat `stale` | Quiet for {n} min | attention, dim · moon |

A colour never carries a status alone: every ring has an icon and the label is always present as
text or `aria-label`. The Python and TypeScript tables are checked against each other by an E2E
artifact (§10).

## 3. Tokens (dark only, R2)

`web/styles.css` gets the research's `:root` block verbatim (surfaces `--bg`…`--surface-3`,
`--border`, `--text`…`--text-3`, `--accent`, `--accent-bubble`, `--working`, `--attention`,
`--success`, `--danger`, type scale, 4px spacing grid, radii, motion, `--tap: 44px`, `--safe-b`,
`--safe-t`), plus:

- `--on-accent`, `--on-danger`: text on filled buttons, picked to pass 4.5:1 (the research leaves
  them out; white on `#7c8cff` is 2.98:1, so `--on-accent` is near-black `#0b0b0d`).
- `--text-3` is used only for non-text decoration or large text unless it passes 4.5:1 on its surface.
- `prefers-reduced-motion` zeroes `--dur-fast` and `--dur`.

The warm light palette, the deep-space dark palette and every `prefers-color-scheme` branch are
deleted. Every colour literal outside the token fence is replaced by a token.
`themeContrast.test.ts` is rewritten for one mode: every text/surface pair and every
`--on-*`/fill pair at AA.

Page-level: `viewport-fit=cover` in the viewport meta, the app shell sized with `100dvh`, inputs
and textareas at 16px (no iOS zoom on focus), every interactive element at least `--tap` in both
dimensions (hit area, not necessarily visual size), `color-scheme: dark` on `:root`.

## 4. Copy rules

The research's seven rules and its before→after table are the copy guide, checked in as
`web/COPY.md` (a short file: the rules, the status table from §2, and the rows each phase has
applied). Primary text never shows run ids, event kinds, account ids or absolute paths; those live
in a "Details" disclosure.

## 5. Libraries

Added only when a phase needs them, pinned to exact versions like every other dependency:

| Library | Arrives in | For |
|---|---|---|
| `vaul` (+ the `@radix-ui/react-dialog` it is built on) | Phase 0 | New task sheet |
| `@radix-ui/react-dropdown-menu`, `react-tooltip` | when a phase first needs a menu or tooltip | overflow menus |
| `sonner` | Phase 2 | confirmation and undo toasts only, never errors that need action |
| `cmdk` | Phase 5 | ⌘K palette |

No component kit, no Tailwind. The sonner-inside-sheet click issue (research, "Libraries") is
handled when sonner arrives.

## 6. Phase order

0 shell, tokens, copy → 1 activity translator and run detail → 2 one Inbox → 3 crew row and inline
action cards → 4 Settings split → 5 power polish (cmdk, NL task cards, templates, keyboard map).
Two implementation plans build it, both in this PR:
[`plans/2026-10-08-switchboard-repolish-p01.md`](../plans/2026-10-08-switchboard-repolish-p01.md)
(Phases 0–1, Tasks 1–13) and
[`plans/2026-10-08-switchboard-repolish-p25.md`](../plans/2026-10-08-switchboard-repolish-p25.md)
(Phases 2–5, Tasks 14–27).

---

# Part II — Phases 0–1

## 7. Phase 0: shell, tokens, copy

No new behaviour: the same pages and APIs, moved and restyled.

### 7.1 AppShell

`web/components/AppShell.tsx` replaces `Nav` in `web/App.tsx`:

- `<TabBar>` under 1024px, `<Rail>` at 1024px and up (one `matchMedia` hook, like `useWide`).
- Header: page title, the connection dot (`useLiveStatus`: green live, amber connecting, red
  offline; `aria-label` "Live updates: …"). A `role="status"` banner appears under the header only
  when the status is not `live` ("Reconnecting…" / "You're offline. Changes will show when the
  connection is back.").
- Inbox badge: `overview.pending_questions` (Phase 2 widens it to every needs-you item).
- Agents dot: shown while any run's status is `starting` or `running`.
- The bar and the chat composer are padded with `--safe-b`; the content scrolls inside the shell, not
  the body, so the bar never moves with the keyboard.

### 7.2 Pages move

- **Chat** (`/`): `ChatPage` unchanged except tokens and copy. The "+" button in the composer opens
  the New task sheet.
- **Agents** (`/agents`): today's `Overview`, renamed. Its runs list splits by status into
  **Needs you** (`needs_you`, `stuck`), **Working** (`starting`, `working`, `quiet`, `waiting`),
  **Up next** (the queue, with today's reorder controls), **Drafts**. Empty sections are hidden;
  if all are empty: "Nothing running. Start a task with +." A "+" in the page header opens the sheet.
- **Inbox** (`/inbox`): today's `Questions` page, retitled "Inbox", zero state "You're all caught up."
- **Settings › Agents & personas** (`/settings/agents`): today's `Personas` page inside the Settings
  layout, with a link to it from the Settings page.
- **New task sheet**: `web/components/NewTaskSheet.tsx` wraps today's `NewTask` form in a vaul
  drawer (snap points 0.6 and 1, full height on desktop as a right-side sheet). On success it closes
  and navigates to the new task as today. `/tasks/new` renders Chat with the sheet open; closing it
  goes to `/`.

### 7.3 Short titles

`sb/core/models.py` gains `short_title(title: str) -> str`, pure and deterministic, no LLM:

1. Drop a leading label ending in `": "` when the rest is non-empty (`"Docs PR: fix docs drift …"`
   → `"fix docs drift …"`).
2. Cut at the first `" ("`, `" — "`, `" - "`, `". "` or newline when something is left before it.
3. Capitalize the first letter; collapse whitespace.
4. If longer than 28 characters, cut at the last word boundary at or before 27 and add `"…"`; a
   single word longer than 28 is hard-cut at 27 plus `"…"`.
5. If the result is empty, fall back to step 4 applied to the whole title.

`TaskOut`, the overview run and queue items, and `ActiveRun` gain `short_title`. Cards, the agents
panel, Agents rows and Telegram heads show it; the task and run detail pages keep the full title.

### 7.4 Status and copy

- `web/lib/status.ts` and `sb/status.py` (§2) are adopted by: Agents rows, the chat agents panel,
  the run detail header, the task detail header, `TaskHealthCard`.
- Copy pass, rows that need no new data: role names ("Builder", "Planner", "Reviewer") in primary
  text with the account in Details; relative times ("4 min ago", absolute on hover/long-press);
  "Ready to review", "Stuck", "Internet access" (for egress), "72% of weekly limit used · resets
  Mon", "Healthy" / "Can't reach account — Check now"; New task mode descriptions as outcomes
  ("Makes the change in its own copy of the repo and commits it", "Investigates and proposes,
  changes nothing", "Reads a PR and comments"); the description placeholder "Describe what you want
  done — the more context, the better"; Steer's "Interrupt and send" → "Send now (interrupts current
  step)".

## 8. Phase 1: the activity translator and run detail

### 8.1 Backend translator (R3)

New module `sb/steps.py`:

```python
@dataclass(frozen=True)
class Step:
    kind: Literal["narration", "tool", "pill", "error", "question", "plan", "hidden"]
    icon: str        # a fixed icon name from a closed set, e.g. "read", "edit", "run", "pause"
    text: str        # one plain sentence, ≤ 120 chars, secret-free
    group: str | None  # tool family for grouping ("read", "edit", "run", "search", "web"); None = never grouped
    resets_at: int | None = None  # epoch seconds, rate-limit pills only; the client renders the local time

def step_for(event: Event) -> Step
```

Rules:

- **Pure:** no I/O, no clock, no config. Role names are not known here; pills say "its account", and the client may prefix the run's role.
- **Inputs it may read:** `event.kind` and the fields `sb/activity.py` already made safe
  (`tool`, `summary`, `status`, `text` of `run.message`, rate-limit `resets_at`, account ids).
  Paths are reduced to their basename. The cleaning of `plainActivity.ts` (`clean()`: first
  non-empty line, controls and bidi stripped, ≤ 120 chars) moves here.
- **Never raises.** An unknown event kind or a missing field yields
  `Step("hidden", "dot", "", None)` for system kinds and `Step("tool", "tool", "Used a tool", "tool")`
  for `run.tool` with an unknown tool. The raw log still has everything.

Mapping (the full table lives in the module; these are the contract):

| Event | Step |
|---|---|
| `run.message` | narration, the agent's own first line |
| `run.tool` Read | tool/read, "Read {file}"; with a line range in the summary, "Read lines {a}–{b} of {file}" |
| `run.tool` Edit, MultiEdit | tool/edit, "Edited {file}" |
| `run.tool` Write | tool/edit, "Created {file}" |
| `run.tool` Grep, Glob | tool/search, "Searched the code" |
| `run.tool` Bash | tool/run: a known command family names itself ("Ran the tests" for pytest/vitest/jest/`pnpm test`/`uv run pytest`, "Ran the linter" for ruff/eslint, "Checked git" for read-only git, "Read lines {a}–{b} of {file}" for `sed -n a,bp file`, "Listed files" for ls/find); anything else "Ran a command" |
| `run.tool` WebFetch, WebSearch | tool/web, "Read a web page" / "Searched the web" |
| `run.tool` Task, Agent | standalone tool (group None), "Handed part of the work to a helper" |
| `run.tool` TodoWrite | hidden; the `run.plan` event recorded with it is the plan step (8.2) |
| `run.tool` AskUserQuestion, `question.raised` | question, "Asked you a question" |
| `run.status` | pill: starting "Started", waiting "Waiting for you", idle "Finished its turn", failed → error "Stopped after an error", done "Finished", stopped "Stopped"; running → hidden |
| `run.runtime.rate_limit` | `rejected`: pill, "Paused — its account hit its usage limit", `resets_at` set (the client appends "Resuming at {local time}"); `allowed_warning`: pill, "Getting close to its usage limit"; `allowed`, `unknown`: hidden |
| `run.account_switched` | pill, "Moved to another account" |
| `run.stalled` | error, "Went quiet and was checked on" |
| `run.interrupted` | pill, "You interrupted it" |
| `permission.auto_allowed` | hidden |
| `question.answered` | pill, "You answered" |
| other `run.runtime.*`, `run.session*`, `run.usage_*`, `run.checkpoint_*` | hidden |

API: `EventOut` gains `step: StepOut | None` (`None` for non-run subjects). It is filled in
`event_out()` for `GET /runs/{id}/activity` and for run events on `/events/stream`, so live and paged
events carry the same step. `pnpm gen:api` regenerates `schema.d.ts`.

`sb/activity.py` keeps writing the raw `summary` (the raw log and Telegram still use it).
`web/lib/plainActivity.ts` becomes a thin reader of `event.step.text` with today's sentences as the
fallback for events without a step; it is deleted in Phase 3 once the crew row reads steps.

### 8.2 Plan data

The plan checklist needs data that does not exist yet:

- In `sb/core/service.py`'s tool recording, a `TodoWrite` call also writes a `run.plan` event with
  `items: [{text, state}]`: at most 20 items, each text through the same `clean()` as narration,
  `state` one of `pending`, `active`, `done`. A later `run.plan` replaces the earlier one.
- `RunDetailOut` gains `plan: list[PlanItemOut] | None`, the latest `run.plan`'s items.
- `step_for(run.plan)` → plan kind, "Updated its plan ({done} of {total} done)".

No other runtime changes: a Codex run (no TodoWrite) simply has no plan, and the page shows elapsed
time instead (§8.3).

### 8.3 Run detail page

`web/pages/RunDetail.tsx` is restructured on Task → Plan → Work → Result:

1. **Status header.** One sentence from the status and the latest non-hidden step: "{Role} is
   {step, lower-cased}. Started {n} min ago." / "{Role} needs you: {question}." / "{Role} finished
   {n} min ago." Below it the full task title, the status ring and label, and the controls: Pause
   and Stop (today's interrupt and stop, unchanged behaviour). Repo, branch, account, run id and
   heartbeat line go into a "Details" disclosure.
2. **Plan checklist** when `plan` is present: ✓ done, ● active, ○ pending, and "Step {k} of {n}".
   No percentage, no time estimate. Without a plan: elapsed time only.
3. **Activity timeline**, `web/components/Timeline.tsx`:
   - narration steps are bold first-class entries;
   - consecutive `tool` steps with a non-null `group` between two non-tool entries collapse into one
     row: "Read 6 files · ran 3 commands · edited 2 files" (counts per group, fixed order: read,
     search, edit, run, web), collapsed by default, expanding to one row per step;
   - always standalone: errors, questions, plan updates, helper hand-offs, pills, and the last step
     while the run is `working` (shown with a spinner);
   - hidden steps are not shown; the timeline's footer counts them ("12 routine events hidden");
   - a "Show raw log" toggle swaps the timeline for today's exact log (monospace, copyable); the
     choice persists per device in `localStorage`, wrapped in try/catch.
   Paging ("Load older") and live updates work as today; grouping is recomputed on the merged list.
4. **Result: files changed.** A summary line first: "{total} files changed", and, when one
   top-level folder holds more than half of them, "— mostly {folder} ({n})". Then the top-level
   folders with file counts and +/− totals, each expanding to today's file list. Basenames in
   primary text, full path on tap.
5. **Composer.** The Steer box becomes a pill composer docked at the bottom: placeholder
   "Message {Role}…", hint "{Role} will read this after its current step." Send = today's steer
   send; the overflow holds "Send now (interrupts current step)" = today's interrupt-and-send.
6. **Setup.** Today's `EffectiveSetup` card moves into a "How this agent is set up" disclosure under
   Details (a sheet comes with Phase 3).

### 8.4 Error handling

- A step that fails to translate falls back as in 8.1; the page never shows an event kind.
- `GET /runs/{id}/files` errors keep today's message, worded per the copy guide.
- The plan event is best effort: a malformed TodoWrite input writes no `run.plan` and logs a
  warning; the run is unaffected.

## 9. What stays the same in Phases 0–1

Telegram (except `short_title` in heads and `status_label()` words), every API path, the chat's
message model and cards, question and approval behaviour, auth, the PWA service worker check.

## 10. Testing (Phases 0–1)

Per `AGENTS.md`: E2E first, deterministic artifacts.

- **Python E2E** (`switchboard/tests/e2e/`), a new world `rp_harness.py` on the M4 pattern:
  - `test_rp_steps.py`: drives a fake runtime through a scripted run (narration, Read×3, a `sed -n`
    Bash, pytest, Edit×2, TodoWrite twice, a rate limit, an auto-allowed permission, a question,
    failure) and writes `artifacts/rp_steps.e2e.json`: every event's kind and its `step` as served by
    `/runs/{id}/activity`, plus `RunDetailOut.plan`.
  - `test_rp_short_titles.py`: `short_title` over a fixed list of real titles from the repo's own
    tasks and edge cases (empty, one long word, only a label, unicode) →
    `artifacts/rp_short_titles.e2e.json`.
  - `test_rp_status.py`: `status_label()` for every status → `artifacts/rp_status.e2e.json`; the
    Playwright scenario reads the same artifact and checks `statusLabel()` renders identical words.
- **Playwright** (`web-ui/`), config `playwright.rp.config.ts`, script `e2e:rp`, against the
  M4-style server with the world above:
  - shell at 390×844 and 1280×800: Chat, Inbox, Agents, Settings, the New task sheet; redirects
    (`/chat`, `/questions`, `/personas`); every visible interactive element ≥ 44×44;
    no horizontal scroll at 390px;
  - run detail: status sentence, plan checklist, a grouped row that expands, raw-log toggle,
    "mostly …" files summary, composer send;
  - like the M4 flows, the browser posts its transcript to the test server's `/_test/finish`,
    which writes `tests/e2e/artifacts/rp_browser.e2e.json` (routes, tap-target failures, rendered
    strings; compared, rewritten with `SWITCHBOARD_UPDATE_ARTIFACTS=1`); screenshots go to
    `test-results/rp/` (git-ignored, kept for the operator's before/after review, never compared).
- Existing Vitest suites are updated for new routes and words; `themeContrast.test.ts` is rewritten
  (§3). Existing Python and Playwright E2E suites keep passing.

## 11. Done means (Phases 0–1)

- Four tabs on a phone, a rail on desktop; old routes redirect.
- Dark-only tokens, AA everywhere, 44px targets, safe areas.
- Same status words on every surface, from one table per side, cross-checked by an artifact.
- A run detail page that reads as a story: status sentence, plan, grouped timeline, files summary,
  composer; the raw log one tap away.
- Artifacts committed; `uv run pytest -q`, `uv run ruff check .`, `pnpm check` and `pnpm e2e:rp`
  green.

---

# Part III — Phases 2–5

Built on Part II's interfaces: `statusOf`, `statusOfTask`, `statusLabel`, `ringFor`, `StatusRing`
and `roleName` (`web/lib/status.ts`, `web/components/StatusRing.tsx`); `status_label` (`sb/status.py`);
`short_title`; `AppShell`, `useIsDesktop` (`web/components/AppShell.tsx`); `useNewTask`
(`web/components/NewTaskSheet.tsx`); `Step`, `step_for`, `step_dict` (`sb/steps.py`); `groupSteps`
(`web/lib/steps.ts`); and the E2E world `RPWorld` (`tests/e2e/rp_harness.py`).

## 12. Phase 2: one Inbox

### 12.1 What it merges

Today the operator's attention is split three ways: the Questions page (`web/pages/Questions.tsx`,
every pending question), the `Inbox` component (`web/components/Inbox.tsx`: needs you, ready to
inspect, failures, delivered, stack reviews, Linear) and the Agents page's queue. Phase 2 makes one
list at `/inbox`, sorted by urgency then age, in three sections:

| Section | Item kinds (in this order inside the section) |
|---|---|
| **Needs you** | `approval` (a pending `permission` question), `question` (any other pending question except failures), `stuck` (a failure question, or a failed run with none); Linear issues waiting on the operator stay as today's `LinearIssues filter="needs_you"` block under this section |
| **Ready to review** | `delivery` (a delivered workflow with its PR), `stack_review` (a completed stack review), `finished` (a run `idle` with no pending question) |
| **Heads up** | `paused` (a run whose latest rate-limit event is `rejected` with `resets_at` still in the future) |

Done items leave the list; a "Cleared" filter shows the operator's cleared items of the last 7 days.

### 12.2 Server: `sb/inbox.py` (R7)

```python
@dataclass(frozen=True)
class InboxItem:
    key: str             # stable: "<kind>:<subject id>", e.g. "question:q_1", "stuck:r_1"
    kind: str            # approval | question | stuck | delivery | stack_review | finished | paused
    section: str         # needs_you | ready | heads_up
    title: str           # one plain sentence: what is needed ("Builder has a question")
    detail: str          # the task's short title (empty when the title already names it)
    at: str              # ISO time of the item's latest activity (sorting, "4 min ago")
    role: str | None     # the run's role (avatar), None for workflow items
    href: str            # /questions/<id>, /runs/<id>, /tasks/<id> or /stack-reviews/<id>
    primary: str | None  # the one-tap action's label ("Answer", "Review"), else None
    run_id: str | None
    question_id: str | None
    task_id: str | None

def inbox_items(core: Core, *, now: datetime, cleared: bool = False) -> list[InboxItem]
```

- Pure over Core reads plus `now`; one row that fails to build is logged and skipped, never raised.
- Titles use `status_label`, `role_name` (the Python twin of `roleName`, added to `sb/status.py`)
  and `short_title`; never a question body, a command or a path. Approval titles: "{Role} wants to
  run a command" / "{Role} wants to edit files" / "{Role} wants to use a tool", by the question's
  request kind.
- Order: section, then kind in the table's order, then `at` newest first.
- Snooze and clear (R6): `POST /api/inbox/items/{key}/snooze {until}`, `POST /api/inbox/items/{key}/clear`
  and `POST /api/inbox/items/{key}/restore` write `inbox.snoozed`, `inbox.cleared` and
  `inbox.restored` events. An item is hidden while a snooze is in force; a snooze ends at `until` or
  when the item's `at` is newer than the snooze event (new activity). Cleared items are hidden unless
  `cleared=true`. An `approval`, `question` or `stuck` item cannot be cleared (409 "Answer it first"),
  only snoozed. Keys are validated against `^[a-z_]+:[A-Za-z0-9_]+$` (422 otherwise).
- `GET /api/inbox/items?cleared=false` → `InboxItemsOut {items: list[InboxItemOut], needs_you: int}`.
- `OverviewOut.needs_you: int` (Needs you items not snoozed) becomes the tab badge's source;
  `pending_questions` stays for older clients.

### 12.3 Inbox page

`web/pages/Inbox.tsx` replaces Phase 0's `/inbox → Questions` mapping. The `Inbox` component is
removed once nothing renders it.

- Row: a `StatusRing` avatar (role initial; ring from the kind: approval/question → `needs_you`,
  stuck → `stuck`, delivery/stack_review/finished → `ready`, paused → `quiet`), the bold `title`, a
  second line `{detail} · {relative time}`, and the primary button when `primary` is set. The
  primary button opens `href`; nothing is answered from the list (today's Inbox promise).
- Gestures (R17): swipe right opens; swipe left shows the snooze choices (1 hour, this evening 20:00,
  tomorrow 08:00, local time). Pointer events and CSS transforms, no library; a swipe needs 80px of
  horizontal travel and is cancelled by vertical movement over 10px first. Each row has a ⋯ menu with
  the same actions plus Clear when allowed.
- Desktop keys: J/K select, Enter open, E clear, H snooze 1 hour, U undo the last snooze or clear.
  The selection is the item key, never the index.
- Toasts (`sonner`): "Snoozed until 8:00 PM · Undo", "Cleared · Undo". Never for errors: an error
  shows inline in its row.
- Zero state: "You're all caught up." and, while runs work, "{n} agents are working. They'll show
  up here if they need you."
- `/questions/:questionId` keeps today's question page. The tab badge and the document title
  ("(3) Switchboard") show `needs_you` (R5).

### 12.4 Agents › Up next and Done today

- Queue reorder on phones: a 44px drag handle, long-press 300 ms to drag; a ⋯ menu per row with
  "Move to top", "Move to bottom" and "Start now" (the existing `POST /api/queue/reorder` and
  `POST /api/tasks/{id}/queue`). Desktop keeps today's controls and adds ⌥↑/⌥↓ on the selected row.
- "Done today": runs that ended (`done`, `stopped`) since local midnight, from `/api/inbox`'s
  `runs`; collapsed by default.

### 12.5 Failure modes

1. The same question shows twice (as `question` and `approval`), or with different words in the
   Inbox and on Agents.
2. A snoozed item never comes back after new activity, or comes back before its time.
3. Clearing an unanswered question hides work the operator still owes.
4. A swipe while scrolling the list snoozes a row.
5. E or H acts on the wrong row after the list changes under the selection.

## 13. Phase 3: the crew and the cards

### 13.1 Crew row

`web/components/CrewRow.tsx` replaces the phone drawer and the agents column of
`web/pages/ChatPage.tsx` (`ChatAgents`, `AgentsDrawer`):

- Phones: a horizontally scrolling row under the chat header. Desktop (≥ 1024px): a right-hand crew
  panel, one card per agent, collapsible to avatars (state kept per device in `localStorage`,
  guarded with try/catch).
- One item per active run and per queued task: an avatar (role initial on a role tint) with
  `StatusRing`, the `short_title`, and a note: the latest non-hidden step text
  (`ActiveRunOut.latest.step.text`) cut to 60 characters (R9), or "Up next" for a queued task.
- Order: needs you, stuck, working, quiet, waiting, up next; inside a status, newest activity first.
- Tap opens the run (or the task). The panel keeps today's j/k movement inside it.
- `ChatAgents`, `AgentsDrawer` and `AgentsPanel` are removed once nothing renders them.

### 13.2 Notices (R10)

- A migration (the next free number) adds `messages.kind TEXT` (null = chat).
  `Core.record_message(..., kind: str | None = None)` stores it; `MessageOut.kind: str | None`.
- `app.py` gets `send_notice(text)` beside `send_to_user`: the same delivery (Telegram when it is
  on, else a `web` row) recorded with `kind="notice"`. The health monitor's `notify` and the
  orchestrator's `warn_user` use it; orchestrator replies keep `send_to_user`.
- `TelegramChannel.send_to_user(text, kind=None)` passes `kind` to the row it records.
- The chat draws a `notice` row as a centred pill (icon plus text), never as an orchestrator bubble.

### 13.3 Action cards

`web/components/ActionCard.tsx` is the one card frame the chat and the Inbox share:

```ts
type ActionCardProps = {
  kind: "question" | "approval" | "delivery" | "task_draft";
  avatar: { role: string | null; status: Status };
  title: string;
  body?: ReactNode;
  choices: { label: string; onChoose: () => void; tone?: "primary" | "danger" }[]; // at most 3
  more?: { label: string; href?: string; onChoose?: () => void }[];
  resolved?: { text: string; at: string };
};
```

- `ApprovalCard` and the chat variant of `QuestionCard` render through `ActionCard`; their answers,
  409 handling and Telegram parity do not change. A question with more than three choices shows the
  first two plus "More…", which opens the question page. Given more than three choices, `ActionCard`
  renders the first three and logs an error in development.
- Delivery cards (new): one per `/api/inbox` `delivered` item, placed at `delivered_at`: "PR ready:
  {short title}" with Review (`/tasks/<id>`), Open PR (the PR URL, new tab) and Ask for changes
  (focuses the composer with "About {short title}: "). Keyed by task id, so a refetch never adds a
  second card.
- Answered cards collapse to one line: "You allowed this · 2:14 PM", "Answered on Telegram ·
  2:14 PM" (from `answered_via`).

### 13.4 Working indicator and TL;DR (R12)

- After the operator sends, a three-dot typing bubble shows within 300 ms until the first
  `orchestrator.tool` event or reply. While the orchestrator works it reads "Working… {n} steps"
  (the `orchestrator.tool` events since the send), expanding to their plain lines; when the reply
  lands it reads "Worked for {s}s", collapsed. With no event or reply after 60 s it reads "No reply
  yet" and stops animating.
- `sb/orchestrator/prompt.py` gains the rule: a reply longer than three sentences opens with a one-
  or two-sentence summary, then the details under short headings.

### 13.5 Failure modes

1. A crew note shows agent markup or a path (it must come from step text only).
2. A notice renders as a bubble, or a reply renders as a notice.
3. An approval card shows four buttons, or loses its exact command.
4. The typing bubble never goes away when the orchestrator is off.
5. Delivery cards duplicate on every refetch.

## 14. Phase 4: Settings split (R16)

`web/pages/Settings.tsx` becomes a layout with six pages. Today's cards move, unchanged inside:

| Page | Holds (existing components) | New |
|---|---|---|
| General | the Access identity, the App card | "You're signed in as {email} via Tailscale." |
| Connections | `GithubLogin`, `LinearCard` | status cards: "Connected as @{login}" / "Not connected", the CLI command under "Set up manually" |
| Repositories | the repo list, `RepoDelivery`, `AddRepo` | per repo: checks by friendly name, raw commands under "Advanced" |
| Agents & personas | `Personas` (Phase 0), the Accounts card | account cards: health dot ("Healthy" / "Can't reach account — Check now"), "{n} of {cap} running", usage meter "72% of weekly limit used · resets Mon" |
| Permissions | `PermissionGrants` | presets (R13), grant chips with a countdown ("48 min left") |
| Advanced | `ExecutorSettings` | "You probably don't need this." |

- Phones: `/settings` is a grouped list (icon, label, right-aligned status, chevron); each page has a
  back link to it. Desktop: a left sub-nav beside the page; `/settings` shows General.
- Presets (R13) per repo: a radio group with three choices and a duration select. Choosing one
  revokes this repo's stored grants that differ, then creates the preset's grant through the existing
  grants API (`POST /api/grants`, `DELETE /api/grants/{id}`). The result is a set of grants listed
  below under "Customize by role" (today's form, with rows "Planner, Builder, Reviewer, Stack
  reviewer, Manual" and columns "Read files · Edit files · Run read-only commands · Run any command ·
  Other tools").
- A preset shows as selected only when the stored grants for the repo match it exactly; otherwise
  "Custom". A `yolo: true` repo shows "Auto (set in repos.yaml)" with the picker disabled.

Failure modes: a preset change leaves an old grant in force; the picker claims "Ask me first" on a
yolo repo; a countdown keeps running after expiry; a moved card loses its query invalidation;
`/settings/permissions` opened cold on a phone has no way back.

## 15. Phase 5: power polish

### 15.1 Command palette (R14)

`cmdk`, opened by ⌘K / Ctrl+K and by a search button in the header on phones. Groups: Go to (Chat,
Inbox, Agents and the six Settings pages), Agents (each active run and queued task by short title),
Inbox (each Needs you item), Actions (New task…, Keyboard shortcuts). Enter navigates or opens the
sheet. Nothing in the palette stops, pauses or grants.

### 15.2 Keyboard map

"?" outside text fields opens a sheet listing every shortcut: global (⌘K, ?, g c / g i / g a / g s),
Inbox (J/K/Enter/E/H/U), Agents queue (⌥↑/⌥↓) and the chat composer's. `web/lib/hotkeys.ts` gains a
registry (`registerHotkey({keys, label, scope})`), so the sheet lists what is actually bound.

### 15.3 Task-draft cards (R11)

When the orchestrator creates a draft (its `create_task` tool), the chat shows a task-draft card at
the task's `created_at`: the short title, the repo and the role, with Start (`POST /api/tasks/{id}/queue`),
Edit (opens the New task sheet prefilled; saving updates the draft) and Later (collapses the card,
the draft stays). Shown for drafts with `TaskOut.origin == "orchestrator"`.

### 15.4 Templates (R15)

Three chips in the New task sheet while the title and description are both empty: "Bug fix" (title
prefix "Fix: ", body "What happens:\nWhat should happen:\nHow to reproduce:"), "Docs sync" ("Docs: ",
"Which docs:\nWhat changed in the code:") and "Dependency bump" ("Bump ", "Package:\nFrom → to:\nWhy:").

Failure modes: ⌘K steals a browser shortcut it should not (only ⌘K/Ctrl+K, never a bare letter);
the palette lists a run that ended; Start on a task-draft card double-queues (the API's 409 shows
inline); a template overwrites typed text; "?" fires while typing a question mark.

## 16. Testing (Phases 2–5)

- **Python E2E** on `RPWorld`:
  - `test_rp_inbox.py`: a pending approval, a question, a failed run, a delivered workflow, a
    finished run and a rejected rate limit → `GET /api/inbox/items` sections, kinds, titles and
    order; snooze hides, new activity brings back, expiry on the scripted clock brings back, clear of
    a delivery, 409 on clearing a question, restore → `artifacts/rp_inbox.e2e.json`.
  - `test_rp_notices.py`: a health notice and an orchestrator warning with Telegram off and on →
    `kind` on the recorded rows and on `GET /api/conversation`; replies stay null →
    `artifacts/rp_notices.e2e.json`.
  - `test_rp_origin.py`: tasks created by the dashboard form, the orchestrator tool and Linear intake
    carry their `origin` on `TaskOut` and on the overview → `artifacts/rp_origin.e2e.json`.
- **Playwright**: `rp.spec.ts` gains a "phases 2–5" test per project: Inbox sections, a swipe and a
  keyboard snooze with Undo; the crew row at 390px (scrolls, notes ≤ 60 characters, no canary
  elements); a delivery card and a task-draft card in the chat; Settings at 390px as a list and at
  1280px with a sub-nav, and a preset change shown as grant chips; ⌘K to a run; "?" opens the map.
  Facts go to `rp_browser.e2e.json` under new step names; screenshots to `test-results/rp/`.
- Vitest is written before the code it tests.

## 17. Done means (Phases 2–5)

- One Inbox with snooze, clear and undo, by touch and by keyboard; the tab badge counts Needs you.
- A crew row on phones and a crew panel on desktop; notices as pills; one card frame for questions,
  approvals, deliveries and task drafts, collapsing when resolved.
- Settings in six pages, with presets over grants.
- ⌘K, the keyboard map, task-draft cards and templates.
- `uv run pytest -q`, `uv run ruff check .`, `pnpm check` and every `pnpm e2e:*` green; artifacts
  committed.

## As built

What differs from the design above. The code wins. Paths are under `switchboard/`; `web/` in the design
is `web-ui/src/`. Execution records: [Phases 0–1](../plans/2026-10-08-switchboard-repolish-p01-execution.md),
[Phases 2–5](../plans/2026-10-08-switchboard-repolish-p25-execution.md). The spec's decision numbers
(R1–R17) are separate from the controller rulings (C1–C33) in those records.

### Phases 0–1

- **Tokens (§3).** `web-ui/src/styles.css` holds the one dark fence. `--text-3` is `#8c8c98` (the design's
  lighter grey failed AA as small text). Added: `--scrim`, `--control-border`, `--input-border`. Old token
  names remain as aliases in the fence. `index.html` has one `theme-color`. `themeContrast.test.ts` also
  fails on any colour literal outside the fence.
- **Status (§2).** `quiet` is `running` with `heartbeat.minutes_since_output >= 10`
  (`QUIET_AFTER_MINUTES` in `web/lib/status.ts`); `RunHeartbeatOut` has no freshness field. Task status
  `active` reads as working and `proposed` as waiting. The icon component is `NamedIcon` (`components/icons.tsx`).
  `sb/status.py` also carries `role_name`.
- **Shell (§7.1–7.2).** `components/AppShell.tsx`: tabs are `Link`s with explicit `aria-current`, the rail is a
  `div`, the tab bar a `footer`. Redirects: `/chat`, `/questions`, `/personas`, keeping search and hash.
  `/agents` is `pages/Agents.tsx`; `/inbox` is the Phase 2 Inbox. The New task sheet (`NewTaskSheet.tsx`) opens
  **full height on phones** (no snap points, ruling C18); the composer "+" lives in
  `components/chat/Composer.tsx`; the sheet closes when its form navigates (C28).
- **Short titles (§7.3).** `short_title()` in `sb/core/models.py`; `TaskOut.short_title`, `ActiveRunOut.short_title`
  and (later) `DeliveredOut.short_title` are computed fields.
- **Copy (§7.4, §4).** `web-ui/src/COPY.md` is the guide. No raw ids in primary text (C29); Telegram question heads
  read role plus short title (C30). The New task field keeps its label "What should the agent do?" and the new
  copy is the placeholder (C31). Runs under a minute read "Started just now." (C22).
- **Steps (§8.1).** The API model is `EventStepOut` (not `StepOut`, which names workflow steps). Unknown tools
  group as `tool`. `question.raised` is on the question subject, so the run page shows "Waiting for you"
  instead. Live frames carry `step`. Code: `sb/steps.py`, `web/lib/steps.ts`, `components/Timeline.tsx`
  (raw switch stored as `sb.rawLog`).
- **Plan (§8.2).** `plan_items` in `sb/steps.py`, `Core.record_run_plan` and `latest_run_plan`,
  `RunDetailOut.plan` (null when the run has none).
- **Run page (§8.3).** `pages/RunDetail.tsx` (`statusSentence`), `PlanChecklist.tsx`, `FilesSummary.tsx`. The
  header status needs the Inbox's pending question because `RunDetailOut` has no `pending_question_id`. Send always
  queues; "Send now" is in the overflow. `ActivityFeed.tsx` is unused.

### Phases 2–5

- **Inbox server (§12).** `sb/inbox.py` and `sb/web/inbox_api.py`: `GET /api/inbox/items?cleared=` and `POST
  /api/inbox/items/{key}/snooze|clear|restore`; `OverviewOut.needs_you` drives the badge while
  `pending_questions` stays for older clients. Routine orchestrator questions are not listed until escalated.
  A failed run with a failure question (pending or answered) is not a separate stuck row. A snooze ends at its
  time or at newer activity (the later of a question's creation and its run's last activity). Snooze is capped at 7
  days. Clearing is only for deliveries, stack reviews, finished and paused items; a clear ends on newer activity.
  Events: `inbox.snoozed|cleared|restored`.
- **Inbox page (§12.3).** `pages/Inbox.tsx`; sections Needs you, Ready to review, Heads up; `sonner` 2.0.8 for
  toasts; `lib/useSwipe.ts`. PR links moved to the task page. `components/Inbox.tsx` is gone.
- **Agents (§12.4).** Up next reorder by handle or long-press; "Done today"; `ActiveRunOut.minutes_since_output`
  is new (C14). The queue menu has no "Start now" (C16).
- **Crew (§13).** `components/CrewRow.tsx`; the old `ChatAgents` files are deleted.
- **Notices (§13.2).** Migration 12 adds `messages.kind`; `MessageOut.kind`; `send_notice` in `app.py`; `NoticePill`.
  Stall, "PR opened" and Linear core-to-user rows still have kind null.
- **Cards (§13.3).** `ActionCard.tsx`, `ChatQuestionCard` in `QuestionCard.tsx`; `ActionCardProps` has an extra
  `shortcut`; delivery cards read `DeliveredOut.task_status`; a done task keeps its delivery card live.
- **Working indicator (§13.4).** `WorkingIndicator.tsx`, anchored on server event ids and timestamps (not the
  browser clock); orchestrator tool lines use a fixed plain-sentence map (C19); the TL;DR rule has no headings (C20).
- **Settings (§14, R16).** Six pages: General, Connections, Repositories, Agents & personas, Permissions, Advanced
  (`pages/settings/`, `SETTINGS_PAGES` in `SettingsLayout.tsx`).
- **Presets (§14.3, R13).** `lib/presets.ts`, `PresetPicker.tsx`, `GrantChips.tsx`. yolo is read from an active
  grant with `source: "config"`, not a `RepoOut` field. "Edit freely" grants `read` and `edit_in_worktree` only (C23).
  Presets never revoke an all-repo or config grant.
- **Origin and templates (§15).** `TaskOut.origin` is one of `dashboard`, `orchestrator`, `workflow`, `linear`;
  `telegram` is reserved and unused (C25). `lib/templates.ts`; `TaskDraftCard.tsx`; Edit makes a new task and cancels
  the old draft if it is still a draft (C26).
- **Palette (§15.1, R14).** `CommandPalette.tsx` on `cmdk` 1.1.1 and `KeyboardMap.tsx`, both fed by the registry in
  `lib/hotkeys.ts`. The palette never stops, pauses or grants.
- **Phone chat fit.** `.chat-page` is a flex column on phones (C21), so the crew row and the connection banner
  never make the document scroll.
- **Polish round (C33).** Tap targets of at least 44px everywhere, no empty notifications column, regular-size
  checkboxes and radios, the phone Settings list, the crew note following status, wrapped Inbox titles, and
  regenerated `m4b`, `m5` and `rp` artifacts. Screenshots go to `web-ui/screenshots/rp` (ignored by version control).
- **Testing (§10, §16).** The Python scenarios are `test_rp_status`, `test_rp_short_titles`, `test_rp_steps`,
  `test_rp_inbox`, `test_rp_notices`, `test_rp_origin` and `test_repolish_presets`, all with committed artifacts.
  `e2e/rp.spec.ts` and `e2e/rp_server.py` are the browser flow (`pnpm e2e:rp`).
