# Switchboard repolish: phone-first, chat-first dashboard (design)

Status: design (2026-10-08) on branch `switchboard-repolish-spec` off `main` (`309364c`).
Docs only: this spec changes no product code.

Inputs:
- the operator's research and redesign plan, kept unedited in
  [`research/reports/2026-10-08-switchboard-repolish.md`](../research/reports/2026-10-08-switchboard-repolish.md)
  ("the research" below; section names refer to it);
- the code on `main` at `309364c`;
- the operator's decisions R1–R4 below (brainstorming session, 2026-10-08).

Paths: `web/` = `switchboard/web-ui/src/`, `sb/` = `switchboard/src/switchboard/`. If a later merge
moves a name, the code wins and the plan keeps the intent.

This spec has two layers:

- **Part I, umbrella:** the rules that apply to every phase (IA, status vocabulary, tokens, copy,
  libraries, phase order). Later phases are specced against it.
- **Part II, Phases 0 and 1:** the full design for the first build. Phases 2–5 each get their own
  spec when they start.

## Operator decisions (binding)

| # | decision |
|---|---|
| R1 | **Umbrella spec plus Phases 0–1 first.** Phases 2–5 get their own spec → plan → build cycle later. |
| R2 | **Dark only, near-black.** The research's token block replaces the warm light theme and the deep-space dark palette (PR #46/#47). No light mode, no `prefers-color-scheme` branch. |
| R3 | **The event→step translation lives on the backend; the browser only groups and renders.** One source of truth for every surface (dashboard, Telegram, crew notes). |
| R4 | **Old routes redirect, never 404.** Telegram links and bookmarks keep working. |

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

# Part I — Umbrella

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
The research's "Phased Implementation" lists each phase's contents; Phases 2–5 are specced later
against Part I.

---

# Part II — Phases 0 and 1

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

## 9. What stays the same

Telegram (except `short_title` in heads and `status_label()` words), every API path, the chat's
message model and cards, question and approval behaviour, auth, the PWA service worker check.

## 10. Testing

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

## 11. Done means

- Four tabs on a phone, a rail on desktop; old routes redirect.
- Dark-only tokens, AA everywhere, 44px targets, safe areas.
- Same status words on every surface, from one table per side, cross-checked by an artifact.
- A run detail page that reads as a story: status sentence, plan, grouped timeline, files summary,
  composer; the raw log one tap away.
- Artifacts committed; `uv run pytest -q`, `uv run ruff check .`, `pnpm check` and `pnpm e2e:rp`
  green.

## As built

(Filled in when Phases 0–1 merge.)
