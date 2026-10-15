# Switchboard Phase 2e (UI overhaul) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the dashboard about **tasks**, readable by anyone on a phone. The home screen answers four questions:
1. What needs me?
2. What's moving?
3. What's ready?
4. Is anything stuck or out of quota?

Every task shows its pipeline (Plan → Build → Check → Review → PR) and one next action. Everything shares one look in light and dark.

**Architecture:**
- Web UI first: React + React Query, plain CSS, one shared component baseline. The backend changes are two small read endpoints (task stage, and a home summary) built from data that already exists, with **no migration**.
- New navigation: **Home · Tasks · Chat · Settings**, plus a "+ New" button that starts a Deliver task.
- Runs, plans and PR watches become drill-downs inside a task.

**Tech Stack:** React 18, Vite, React Query, sonner, vitest, Playwright 1.63 with `@axe-core/playwright` (a new dev dependency at an exact version; Phase 5a also needs it, so whichever lands first adds it), FastAPI.

**Spec:**
- The operator's request (2026-10-14): "our UI sucks", take the good UI things from T3 Code.
- The review [`../research/reports/2026-10-14-ui-review.md`](../research/reports/2026-10-14-ui-review.md): diagnosis §1, patterns U1–U15 §2, target layout and wireframes §3, tokens and components §4, what NOT to take §5. This plan treats that review as the design.
- The binding D3 decision in the [chat UI design](../specs/2026-10-07-switchboard-dashboard-chat-ui-design.md): follow the system light or dark setting.

Paths: `web/` = `switchboard/web-ui/src/`, `sb/` = `switchboard/src/switchboard/`, `tests/` = `switchboard/tests/`.

## Global Constraints

- **Patterns, not code:** never copy T3 Code source. The stacks differ (Tailwind, Base UI, Effect vs plain CSS, React Query). Every component is written fresh in Switchboard's style.
- **Testing:** vitest for components (failing tests first), and Playwright for each changed page at phone (390×844) and desktop (1280×800). Each page must have:
  - no horizontal scroll;
  - **axe with no serious or critical violations**, in light and dark;
  - screenshots saved under `web-ui/e2e/screens/p2e-*.png`.

  All existing Playwright specs (`e2e:m2b, m4, m4l, m4b, m4r, m5, rp, p1, p2`) must stay green. A task that moves a selector updates those specs in the same commit, and prefers stable `data-testid`s over text.
- **Commands (from `switchboard/web-ui`):** `pnpm test`, `pnpm build`, `pnpm e2e:p2e`, plus every existing `e2e:*` the task touches. Backend (from `switchboard/`): `uv run pytest -q -p no:cacheprovider <files>`, `uv run ruff check .`. The controller runs the full suites.
- **Tokens only:**
  - five font sizes (`--fs-xs 12`, `--fs-sm 14`, `--fs-md 16`, `--fs-lg 20`, `--fs-xl 28`);
  - three radii (`--r-sm 8`, `--r-md 14`, `--r-pill 999`);
  - the spacing scale `--s1`..`--s6`;
  - two breakpoints (640 px and 1024 px).

  A stylelint-style vitest check (Task 1) fails on any raw `px` or `rem` font size, radius or media query outside `styles.css`'s token block.
- **Wording:** plain words. No internal names on screen (no "phase", "cycle", "executor", "run_id", "sha256" outside the Details panel). Status words come only from `web/lib/status.ts`. Times show in local time.
- **Phone:** 44 px hit areas on coarse pointers, a sticky action bar for decisions, and sheets instead of popovers.
- **Shared files:** the other phases' UI tasks (2b Task 10, 2c Task 7, 5a Task 8) start **after this phase's Tasks 1–5 merge** and use its components (`PageHeader`, `StatusPill`, `StageStepper`, `Notice`, `EmptyState`, `DetailsPanel`, `PrRow`, `CapacityBar`). Fence edits with `# P2e Task <n>` in Python and `// P2e Task <n>` in TS.
- **Commit trailer:** the implementing model's own line.

## Review Focus

1. **A non-engineer on a phone, in daylight, on first open:** Home must say what needs them in words, with one button each, readable in light mode. Pinned in Task 5 (`p2e.spec.ts` "home answers the four questions").
2. **A task in every state:**
   - draft;
   - waiting at the plan gate;
   - building in round 2 of 3;
   - checks failed;
   - review asked for changes;
   - PR open with failing checks;
   - merged;
   - cancelled;
   - stuck;
   - capacity-blocked.

   Each must show the right pill, stepper, status sentence and one action. Pinned in Task 3 (resolver table) and Task 4 (a page per state).
3. **Old links and muscle memory:** `/inbox`, `/agents`, `/runs/:id`, `/tasks/:id/plan` and Telegram deep links still land in the right place. Pinned in Task 5 (`redirects`).
4. **Slow or failing API on a phone:** skeletons, previous data kept while refreshing, and an error notice with a retry, never a blank page. Pinned in Task 2 (`Notice`/`Skeleton` tests) and Task 5 (a Home spec with an API failure).
5. **Accessibility across both themes:** headings in order (one `<h1>` per page), real menus instead of `<details>`, no `window.confirm`, and axe clean. Pinned in Tasks 1, 2 and 10.

---

## File map

| Area | Files | Task |
| --- | --- | --- |
| Tokens, light mode, CSS cleanup | `web/styles.css`, `web/main.tsx` or `App.tsx` (theme attribute), `index.html` (theme-color), `web/lib/tokens.test.ts` (new) | 1 |
| Feedback components | `web/components/{Notice,EmptyState,Skeleton,ConfirmDialog}.tsx` (new), `web/lib/undo.ts` (new); replace usages across pages | 2 |
| Status | `web/lib/status.ts`, `web/components/{StatusPill,StageStepper}.tsx` (new); `sb/web/models.py` + `sb/web/api.py` (`TaskOut.stage`, `TaskOut.next_action`) | 3 |
| Task page | `web/pages/TaskDetail.tsx` (rewrite), `web/components/{PageHeader,DetailsPanel,Sheet,StickyActionBar,PrRow,StageCard}.tsx` (new) | 4 |
| Home and Tasks | `web/components/AppShell.tsx`, `web/App.tsx` (routes, redirects), `web/pages/{Home,Tasks}.tsx` (new), `web/pages/NewTask.tsx` (Deliver first), `sb/web/home_api.py` (new, `GET /api/home`) | 5 |
| Docked decisions | `web/pages/Chat.tsx`, `web/pages/RunDetail.tsx`, `web/components/DecisionCard.tsx` (new, merges `ActionCard`/`ApprovalCard`) | 6 |
| Capacity | `web/components/CapacityBar.tsx` (new), `web/pages/Settings.tsx`, Home strip | 7 |
| Activity and palette | `web/lib/steps.ts`, `web/components/CommandPalette.tsx` | 8 |
| Settings | `web/pages/settings/*`, `SettingsLayout.tsx`, theme choice | 9 |
| Sweep and docs | every page's axe pass, `web-ui/e2e/p2e.spec.ts`, HOW-IT-WORKS, roadmap | 10 |

## Waves

| Wave | Tasks | Depends on |
| --- | --- | --- |
| A | 1 | none |
| B | 2, 3 | 1 |
| C | 4 (2, 3), 7 (2) | — |
| D | 5 (3, 4, 7), 6 (2, 3) | — |
| E | 8, 9 | 2 |
| F | 10 | all |

Sizes: T1 M, T2 M, T3 M, T4 L, T5 L, T6 M, T7 S, T8 M, T9 M, T10 M, final review. Weight 21 + 4 = 25.

---

### Task 1: Tokens, light mode and CSS baseline (U15, review §4.1–4.3)

**Interfaces:**
- **Colours:** the token table in review §4.1. Dark keeps today's values; light is new; add `--info`, and `--T-surface`/`--T-edge` per tone. Light applies under `@media (prefers-color-scheme: light) { :root:not([data-theme="dark"]) }` and `:root[data-theme="light"]`.
- **Theme choice:** `localStorage` key `sb.theme` = `system|light|dark`, applied as `data-theme` on `<html>` before first paint, through an inline script in `index.html`. sonner gets the resolved theme.
- **Scale and layout:** the type scale, radius, layout tokens (`--content-max 46rem`, `--page-max 72rem`, `--panel-w 20rem`, `--rail-w 88px`, `--tabbar-h 56px`), z-index tokens and the two breakpoints, all from review §4.2–4.3.
- **Remove:** the global `section, .card` card rule (only `.card` draws a box). Rename the nav rail class to `.nav-rail`, which fixes the `.rail` collision with `WorkflowTimeline`. Replace `button { min-height: 44px }` with a coarse-pointer hit-area rule.
- **Alias tokens:** keep them, but point each at the new names, and mark them deprecated in a comment. Later tasks delete them as they touch components.
- `web/lib/tokens.test.ts`: fails on raw font sizes, radii or media queries outside the token block (an allowlist for today's offenders, which shrinks in later tasks).

- [ ] **Step 1:** failing tests first:
  - `themeContrast.test.ts` extended to the light pairs (AA 4.5:1 text, 3:1 controls);
  - the token lint;
  - a Playwright check that the delivery timeline is wider than 88 px at desktop width (the `.rail` regression).
- [ ] **Step 2:** implement. Run `pnpm test && pnpm build`, plus every existing `e2e:*` spec. Expected: green. Update only screenshots and selectors that the class rename touches.
- [ ] **Step 3:** commit `feat(web): light and dark tokens, one type/radius/breakpoint scale, .rail fix (P2e Task 1)`.

### Task 2: Notice, EmptyState, Skeleton, ConfirmDialog and undo (U3, U6, U7, U8)

**Interfaces:**
- `<Notice tone="info|success|warning|error" title? children action? onRetry? dismissKey?>`: text clamped to 3 lines with "more"; the dismissal is remembered per `dismissKey` for the session.
- `<EmptyState size="compact|page" title body action?>`.
- `<Skeleton>`, `<ListSkeleton rows>`, `<CardSkeleton>`.
- `<ConfirmDialog>` (for irreversible actions only) names the consequence and has a verb button.
- `undo.ts`: `withUndo(label, apply, revert)` shows a 5 s sonner toast with an Undo button and ⌘Z.
- **Sweep:**
  - the 16 `Loading…` become skeletons (React Query `placeholderData: keepPreviousData` on refetching lists, with `aria-busy`);
  - the 52 bare `error.message` paragraphs become `<Notice tone="error" onRetry>` with plain text; an admission refusal keeps its reason-plus-fix shape inside the Notice;
  - the 7 `window.confirm` calls become `ConfirmDialog` for Stop run, Cancel delivery and Re-review stack;
  - task "Done" and PR-watch "Stop" become `withUndo`.

- [ ] Vitest tests per component first (tone roles, clamp, dismiss memory, the undo timer, the dialog focus trap and Escape). Then the sweep. Grep checks in a test: no `window.confirm`, no `>Loading…<` and no bare `error.message` render in `web/pages`. Run all `e2e:*`. Commit.

### Task 3: One status resolver, `StatusPill` and `StageStepper` (U1)

**Interfaces:**
- **Backend:** `TaskOut` gains:
  - `stage: {current: "plan"|"build"|"check"|"review"|"pr"|null, states: {plan, build, check, review, pr: "done"|"current"|"waiting"|"failed"|"skipped"}, round: int|None, round_cap: int|None}`, computed from the workflow steps that already exist (`sb/workflow/*`, M4 recipe);
  - `next_action: {kind: "approve_plan"|"answer"|"open_run"|"open_pr"|"retry"|"none", label: str, href: str}`.

  A manual task gets `stage.current = null`, with `states` only for its one stage. A stack review uses its own stages via `stage.kind = "stack"`.
- `web/lib/status.ts`:
  - `statusOfTask(task) -> {word, tone, icon, pulse}`, in strict priority: needs you (plan gate or question) > stuck > failed > working > waiting (capacity or queue) > ready (PR open) > done > cancelled;
  - `rollUp(statuses[])` picks the worst status;
  - `sentenceOfTask(task) -> string`, for example "Waiting for you to approve the plan." or "Builder is fixing review notes (round 2 of 3).", one sentence per state in Review Focus 2.
- `<StatusPill status size>` (ring + icon + word) replaces every `badge status-*`. Delete the old `.status-running`/`.status-failed` colours.
- `<StageStepper stage compact?>` shows dots in compact form and labels in full form.

- [ ] Failing tests first:
  - a pytest table for `stage` and `next_action` over a world per state in Review Focus 2 (`tests/e2e/test_p2e_stage.py`, artifact `p2e_stage.e2e.json`);
  - a vitest table for `statusOfTask` and `sentenceOfTask` over the same states.

  Implement, then replace the usages in `Agents`, `CrewRow`, `WorkflowTimeline` (raw `delivery.status`) and `TaskDetail`. Commit.

### Task 4: The task page (U4, U10, U11; review §3.6–3.7)

**Interfaces:**
- **`PageHeader`:** back link, a single `<h1>`, the `StatusPill`, the **status sentence**, and the primary action from `next_action`.
- **Body:** a full `StageStepper`, then **stage cards**. The current stage is open; the others are one line each:
  - **Plan:** the summary list, "Read full plan ›", and the gate buttons when pending;
  - **Build:** the run, the round, and review notes to fix;
  - **Check:** Core's validation results;
  - **Review:** findings;
  - **PR:** a `PrRow`.

  Then **Activity**, grouped (Task 8 refines it).
- **`DetailsPanel`:** at ≥1024 px it is a right column (`--panel-w`); below that it is a bottom `Sheet` opened from an ⓘ header button. It holds repo, branch (copy button), ids, accounts, executor and graph (folded), health (from `TaskHealthCard`), Linear, work report, raw event log (folded), and Done/Cancel.
- **`StickyActionBar`** on phones for the plan gate, the same as PlanPage's.
- **`PrRow`:**
  - a state glyph and a word: Open, Draft, Merged, Closed, Watching paused;
  - `#n`, the title;
  - checks ("3 of 3 passed" or "1 failing");
  - open comments;
  - actions Re-watch/Stop (undo)/Open on GitHub.

  It replaces the `watchSummary` string and the task-page PR line.
- The page absorbs `WorkflowTimeline`, `SavedPlan`, `StackSteps` and `NewestActivity`. Engineer data moves into Details.

- [ ] Playwright: one page per Review Focus 2 state at phone and desktop, with axe, a screenshot, and a check that the first viewport on a phone contains the sentence and the primary action. Update the `e2e:m4`/`m4r`/`m4b`/`rp` selectors the rewrite touches. Commit.

### Task 5: Home, Tasks, navigation and redirects (U2; review §3.2–3.5)

**Interfaces:**
- `GET /api/home` returns:
  - `needs_you`: inbox items, same source as `sb/inbox.py`, with snooze and clear kept;
  - `moving`: open tasks with their stage, top 5, plus a count;
  - `ready`: delivered tasks whose PR watch is open, plus their `PrRow` data;
  - `capacity`: a per-account summary;
  - `counts`.

  It is one query batch and is cached 5 s.
- **Nav:** Home `/`, Tasks `/tasks`, Chat `/chat`, Settings `/settings/*`.
  - Phone: a bottom tab bar with a Needs-you badge on Home, plus a FAB "+ New".
  - Desktop: the rail, with the crew panel in the right column of Home (Chat keeps a collapsed crew).
- **Redirects:** `/inbox` → `/`, `/agents` → `/tasks?view=moving`, `/tasks/new` opens the New sheet; `/runs/:id`, `/tasks/:id`, `/tasks/:id/plan` and `/questions/:id` are kept. Telegram deep links resolve unchanged.
- **Tasks:** sections **Needs you · Moving (folded on the phone) · Snoozed · Done**. Swipe on the phone: right is the primary action, left is snooze. Filters are repo, "Watching PRs" and search. Pin and "move to top" are in the row menu. **Auto-settle** to Done only on a merged or closed PR, or a manual Done. Never with an open decision.
- **New task:** **Deliver** is first and preselected. The modes are a segmented choice with plain labels: "Plan, build and open a PR", "Just make the change", "Investigate", "Review a PR", "Review a stack".

- [ ] **Step 1:** failing tests first:
  - pytest `tests/e2e/test_p2e_home.py` (artifact `p2e_home.e2e.json`), with a world holding one task in each section;
  - vitest for Home and Tasks;
  - `p2e.spec.ts`: "home answers the four questions" (phone, light mode), "empty home" ("Nothing needs you…" with New task), "home with the API failing" (a Notice with retry, the previous data kept), redirects, and swipe snooze with undo.
- [ ] **Step 2:** implement. Run every `e2e:*` and update the specs whose start page moved, with `data-testid`s.
- [ ] **Step 3:** commit.

### Task 6: The decision docks above the input (U5)

**Interfaces:**
- `DecisionCard` merges `ActionCard`, `ApprovalCard` and the Inbox row. It covers the kinds plan gate, question and grant, with one primary button and at most two secondary ones. Once answered it collapses ("You approved · 9:41 · on Telegram").
- In `Chat.tsx` and `RunDetail.tsx`, the **oldest open decision** docks above the composer or steer box, with a "1 of N" counter. The full card stays in the timeline as history. If the run is gone, the dock says so instead of showing dead buttons.

- [ ] Vitest for docking order and the counter, and Playwright with two pending decisions (answer one → the counter becomes 1 of 1). Commit.

### Task 7: Capacity bars (U9)

**Interfaces:**
- `<CapacityBar account>`: the fill is % left, a hairline marks how much of the window has passed, and a pace word says "Ahead of pace / On pace / Under pace". The reset shows in **local time**. Stale data is dimmed with "updated 7 h ago".
- It replaces both `AccountsCapacity` and the `UsageMeter` cards in Settings › Accounts, and a one-line strip goes on Home. No cost and no prices.

- [ ] Vitest (pace maths, local time, the stale state) and a Playwright screenshot. Commit.

### Task 8: Activity groups and a palette that finds work (U12, U13)

**Interfaces:**
- `steps.ts`: a group summary names at most two categories, edit and run first, plus "+N more", and a danger-tone "1 failed" tail. Failures never count as successes.
- `CommandPalette`: indexes task titles, PR numbers and run titles (from the home and tasks queries), and adds verbs: "New delivery", "Approve plan of…", "Stop watching #n". `<Kbd>` hints appear inside menu items and toasts.

- [ ] Vitest tables first. Commit.

### Task 9: Settings regrouped, with the theme choice (U14)

**Interfaces:**
- **Groups:**
  - **General:** signed in as, Appearance (System/Light/Dark), notifications and Telegram.
  - **Repositories:** checks, permission preset per repo, "Same as all repositories" notes.
  - **Agents:** personas.
  - **Accounts:** capacity bars, health, Check now.
  - **Connections:** GitHub, Linear.
  - **Advanced:** executor, graph, raw config; folded, "You probably don't need this".
- The landing page is General. The phone shows a grouped list; desktop shows a side nav.

- [ ] Vitest and Playwright (the theme switch persists and applies before paint, with no flash). Commit.

### Task 10: Sweep, accessibility pass, docs

- [ ] **Step 1:** `p2e.spec.ts` visits every route in light and dark at both sizes. Assertions: axe has no serious or critical violations; one `<h1>`; no horizontal scroll; no raw internal words from the Global Constraints list on the first screen. Fix what fails.
- [ ] **Step 2:** delete the deprecated alias tokens and empty the token-lint allowlist.
- [ ] **Step 3:** docs:
  - HOW-IT-WORKS gets a "The dashboard" section with the new layout and screenshots;
  - the roadmap gets a Done line, Phase 0 item **L-P2e** (open it on the phone in daylight, do one delivery start to finish from Home), and placeholder **025 — Phase 2e leftovers**.
- [ ] **Step 4:** commit.

---

## Self-review

- **Review coverage:**
  - U1: Task 3;
  - U2: Task 5;
  - U3: Task 2;
  - U4: Task 4;
  - U5: Task 6;
  - U6–U8: Task 2;
  - U9: Task 7;
  - U10–U11: Task 4;
  - U12–U13: Task 8;
  - U14: Task 9;
  - U15: Task 1;
  - IA §3: Tasks 4 and 5;
  - tokens §4: Task 1;
  - "what not to take" §5: Global Constraints.
- **No migration.** Backend additions are read-only (`TaskOut.stage`, `next_action`, `/api/home`).
- **Coordination:** the UI tasks of 2b, 2c and 5a wait for this phase's Tasks 1–5.
