# INFRA-560 slice C: `/dashboard` against the north-star mockup

Design source (read-only): `recovery-notes/dashboard-north-star-2026-09-15/`
(`mockup/index.html`, `theme.css`, `theme.js`, `implementation-scope.md`).
No screenshots are attached, and none are kept in the repo (it tracks no
images). The reproducible evidence is the browser walkthrough in
`tests/remote/test_dashboard_walkthrough_browser.py`: it drives every view
and dialog below against the real app (`build_console_dependencies` over a
migrated, seeded sqlite file) in headless Chromium at 1280 x 900.
`tests/remote/test_dashboard_journey_browser.py` covers the 390 x 844
layout, the themes and reduced motion.

## What matches

| Area | Mockup | Rebuilt page |
| --- | --- | --- |
| Shell | 208 px sidebar (brand, project list, add-project `+`, Projects/Settings, theme), topbar with crumb + search | Same markup and CSS (`theme.css` is the mockup port) |
| Pulse | building / reviewing / waiting / done / workers counts, "needs attention" link, next action | Same; counts come from `snapshot.json`, the next action from `/dashboard/api/board`; worker count is titled "Observed occupancy / configured capacity" |
| Graph | Layered DAG, 180 px nodes, state colours, curved connectors, zoom/Fit/Key controls | Same; an expanded node grows in place and pushes the nodes below it down, animated with the vendored anime.js (none under reduced motion) |
| Inspector | Next action, prerequisites, then collapsible Scope & acceptance / Delivery & evidence / Worker & attempt / History | Same sections; the Scope section holds the live `task_editor.js` editor |
| List lens | Outline table with inline row details | Same |
| Projects / Delivery / Workers / Settings views | Mockup rows, `···` row menus, collapsible Capacity and Rollout sections | Same row, menu and section styling only, fed by the `/dashboard/api` reads. What each view shows differs from the mockup; see "Deliberate differences" |
| Phone (390 px) | Single column, sidebar as a top bar | Same; no horizontal scroll (a `minmax(0,1fr)` shell column was added so a long line cannot widen the page) |
| Theme | System / Light / Dark, persisted | Same (`theme.js`), applied before first paint |

## Deliberate differences

- **No sample data and no demo controls.** The mockup's "simulate" buttons,
  canned workers and sample delivery rows are removed. When a read fails, the
  page shows `Unavailable (reason)`, for example `Unavailable (board_unavailable)`
  when no board provider is wired.
- **Layered layout instead of the mockup's hand-placed coordinates.** Node
  positions are computed from the dependency layers, because live graphs have
  no fixed coordinates.
- **Actions with no owning operation show "unavailable" with a reason:**
  worker Replace and changing a project's Linear mapping after registration.
  The Jobs block in Workers is live
  (`GET /dashboard/api/jobs`, slice D) and marks rows `jobs.yaml` no longer
  names as "No longer configured".
- **Editor fields are textareas and selects** (the `task_editor.js`
  contract), not the mockup's contenteditable lines. The tinted, borderless
  look is kept.
- **The theme uses the localStorage key `jo-dashboard-theme`.** A preference
  saved under the mockup's key is not carried over.
- **No page headings.** No view renders an in-page title; the view name
  appears only in the topbar crumb (`Projects`, `Workers`, `Delivery`,
  `Settings`). The mockup's view code passes a title to `head()` (and a
  title and description for its Overview), but its own `head()` renders
  only the actions. The rebuilt `head()` takes only the actions. The
  mockup's Overview view ("Your factory, in motion") is not ported.
- **Settings is read-only.** The mockup's Settings is a form (Builder and
  Merger model selects, an "Apply to" scope, Save, and "Apply demo
  rollout"). The rebuilt Settings only shows facts from
  `GET /dashboard/api/profile-rollout`: the role templates, the rollout
  summary ("Configured REVISION · Latest rollout STATUS"), and one line
  per worker ("seat · role · desired MODEL · running MODEL"). Changes are
  made on `/console/profiles`, which the page links to as "Change the
  development profile". The Linear project mapping line reads
  "Unavailable (no operation owns it yet)".
- **Project Pause/Resume is missing.** The mockup's project row menu has
  Settings, Pause/Resume and Archive/Restore. The rebuilt menu has
  Settings, "Start workers", Archive/Restore, and "Resume start workers".
  That last item appears only for an interrupted (accepted)
  `start_workers` operation; it is not a project Resume. Pausing and
  resuming a project is available only in the HTML project console
  (`/console/projects/{key}`, "Pause project"). The pulse shows "Paused"
  when the board reports a `project_pause` fence.
- **Workers rows differ.** The mockup has three fixed rows (Coordinator,
  Builder, Merger), each with a model, a state and a Checkpoint/Replace
  menu, and a Capacity & queue section with slot counts. The rebuilt
  view has one row per seat the board reports: the role as the heading,
  "cell id · account", and "state · busy". Its menu has only Replace,
  which opens "Worker replacement Unavailable (no operation owns worker
  replacement yet)". There is no Checkpoint. Capacity & queue shows
  "Observed occupancy / configured capacity" and the status queue. The
  view adds a System list (system phase, host resources, and one line per
  worker: "worker · project · state · age · context") and the Jobs block,
  neither of which the mockup has.
- **Delivery rows differ.** The mockup lists the project's tasks that have
  a commit, each with a state pill. The rebuilt view lists the rows of
  `GET /dashboard/api/board` grouped by stage (Ready, Waiting, Building,
  In review, Merged, Blocked). Each row has the stage pill and "issue ·
  reason · next command", and a "Needs attention" block for decisions and
  fences sits above them.
- **Evidence link.** An issue task's "Delivery & evidence" section shows
  its facts inline. They come from the local-only
  `GET /dashboard/api/explain/{issue}` and
  `GET /dashboard/api/tasks/{project}/{issue}/evidence` reads (candidate,
  review, integration, CI, activation, and the latest candidate's evidence
  rows). The section also links to the `/dashboard/tasks/{project}/{issue}`
  page ("Evidence and actions"). That page carries the full evidence
  record plus the contextual actions the dashboard does not have, and it
  can be read wherever the dashboard can. The earlier reason given here
  (that the cookie-only `/api/tasks/.../evidence` read returns 401 to a
  local browser) no longer applies: the dashboard does not use that read.
