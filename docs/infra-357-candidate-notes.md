# INFRA-357 candidate notes: connect and commission the live dashboard

Issue: INFRA-357 (milestone "Live software factory dashboard", final item).
Base: `origin/main` at `1cd72c30` (INFRA-355 merged, so the profile rollout
view is included). One candidate; merging it closes the issue's code scope.

**The milestone does not exit on this candidate.** The issue requires a
deployed browser acceptance: an actual cmux-browser cold start on the live
runtime with the deployed SHA recorded (section 7). That run cannot be done
from a worktree and has not been done. Everything below is proven through
the production handlers in a headless browser, not on the deployed runtime.

## 1. Inventory (before this candidate)

### Routes served by `serve-console` (`remote/api.py` + `remote/console.py` + `remote/task_page.py` + `remote/project_console.py`)

| Route | Source before | Kind |
| --- | --- | --- |
| `GET /` | redirect to `/console` (local or cookie) / `/login` | live |
| `GET /login`, `POST /login`, `POST /logout` | session service; success -> `/console` | live |
| `GET /console` | `StatusViewService` (sanitized status, action list) | live |
| `GET /projects/{key}` | same status summary, one project | live |
| `GET /console/actions/{slug}`, `POST .../prepare`, `POST .../confirm` | `ConfirmationService` | live write path |
| `GET /console/profiles` | INFRA-355 `ProfileRolloutService` (read-only) | live |
| `GET/POST /console/projects...` (list, new, detail, start, pause, resume, archive, restore, operations, resume-operation) | INFRA-353 `ProjectRegistry` | live write paths |
| `GET /dashboard` (default, `?fixture=<name>`) | **`DASHBOARD_FIXTURES` sample data**, banner "FIXTURE DATA", default fixture `branching` | **fixture** |
| `GET /dashboard?source=live` | INFRA-352 live projection + editor, evidence/history arrays hard-coded `evidence_available=False` | live, opt-in only |
| `GET /dashboard/snapshot.json`, `GET /dashboard/api/csrf`, `POST /dashboard/api/tasks{,/edit,/dependency,/linear-link,/linear-unlink,/linear-create,/linear-sync}` | INFRA-352 `TaskEditService` / `TaskLinearSync` | live write paths |
| `GET /dashboard/tasks/{project}/{issue}` | INFRA-354 evidence read model + actions | live |
| `GET /api/status`, `/api/projection/{snapshot,changes}`, `/api/tasks/{p}/{i}/evidence`, `/api/profile-rollout`, `POST /api/commands/{prepare,confirm}` | JSON twins | live |
| `GET /healthz`, `GET /static/**` | health, packaged assets | - |

### Fake save / action paths and sample data

| Path | What it was |
| --- | --- |
| `.dag-node__note` "Notes" input in `console.html` and `console.js` (`buildTaskNodeElement`) | a text field in fixture mode that saved nothing anywhere (local DOM only) |
| `DASHBOARD_FIXTURES` + `_fx_*` builders (~600 lines in `remote/console.py`) | eight code-generated sample snapshots, the product route's default |
| "FIXTURE DATA ... Live binding ships in INFRA-357" banner, `.dashboard-fixture-banner` CSS | fixture labelling |
| Delivery link on fixture tasks | pointed at fixture issue ids (`/dashboard/tasks/<project>/<fixture id>`) |
| `live_dashboard_snapshot` | live tasks always rendered "Evidence unavailable / History unavailable" |

No fake **server** action path existed: every POST route already reached a
real owner. The only fake save was the client-side Notes field.

### Replaced console rendering/assets and the obsolete terminal status display

- The fixture-default `/dashboard` rendering and the Notes field (above).
- The plain-text terminal frame: `src/hermes_orchestrator/dashboard_render.py`
  (`render_frame`, 2482 lines), used only by `hermes-orchestrator dashboard`
  without `--json`. INFRA-341 had already removed it from the Coordinator pane;
  it survived as the human output of the one-shot `dashboard` command.
  `dashboard_sources.py` is NOT obsolete: it backs `dashboard --json`, the
  Photon status page and `roles status`.

### How harness opens "the console beside the coordinator" today

- `serve-console` is a launchd job (`deploy/launchd.py`, `deploy/lifecycle.py`,
  port 8787, `/healthz` gate), activation-bound (`RuntimeActivator.confirm_startup`,
  service `console`).
- The daemon's `OrchestratorWorkspaceOwner` (`runtime.py`) and the
  `orchestrator-workspace ensure` CLI (`cli.py`) build an
  `OrchestratorWorkspaceLifecycle` with `console_url=default_console_url()` =
  `http://127.0.0.1:8787/` (`orchestrator_workspace.py`). `cmux.py`
  `create_console_workspace` / the add-pane path create a cmux **browser**
  surface at that URL on the left, Hermes on the right. The surface is
  proven by URL **origin** only (`_url_origin`), never by path.
- So the pane shows whatever `GET /` redirects to. Before: `/console`.

## 2. What changed

- `/dashboard` is always the live projection (`remote/console.py`). If the
  projection is not wired or its read fails, the shell still renders with no
  projects and `Unavailable: projection_unavailable|projection_failed`, so the
  navigation stays usable and nothing is invented. `?source=live` still
  works (same page); a leftover `?fixture=` is ignored.
- **Launch:** `GET /`, a completed `POST /login`, and `GET /login` with a
  valid cookie now redirect to `DASHBOARD_PATH = "/dashboard"`. Because the
  cmux pane is origin-bound, harness now opens the live dashboard beside the
  coordinator with no change to `orchestrator_workspace`, `cmux`, launchd, the
  surface bindings or the remote access policy (local no-login and relayed
  cookie sessions are unchanged; no new auth/service/analytics).
- **Evidence binding:** `live_dashboard_snapshot(view, evidence)` fills each
  issue-bound task's `evidence`/`history` arrays from
  `DatabaseTaskEvidenceProvider.graph_summary` (new; `remote/task_page.py`),
  which reads the same `task_evidence.read_task_evidence` model and the same
  vocabulary screen as the task page, flattened by `graph_entries`: admission,
  the latest attempt's worker (role/runtime/model), claim and branch, the latest
  candidate's delivery/PR/review/integration/CI/merge/activation records, the
  final outcome, and the last `GRAPH_HISTORY_LIMIT = 8` journal events.
  Entries carry `{kind, ref, label, status, at, link}`; the page renders the
  status and an "open" link (PR/review URLs). Every non-read case is named:
  `evidence reader not wired`, `project not in configured repositories`,
  `read failed (<Error>)`, `not loaded inline (graph bound); open Evidence and
  actions`; a task with no issue has confirmed-empty evidence and history
  "unavailable: no issue bound; planning history not projected".
- **Bound + cache:** at most `LIVE_EVIDENCE_TASKS_MAX = 24` tasks per
  snapshot are read inline, ranked running, blocked, planned, then the rest,
  most recently updated first within a rank (`work_nodes.updated_at` over the
  task's aliases, one read per snapshot via
  `DatabaseTaskEvidenceProvider.last_updated`; the projection itself is in
  creation order, which had put pr2's running tasks behind ~130 older planned
  ones). On the live-db copy every running issue task now gets inline
  evidence; `CachedTaskGraphEvidence` keeps each read for 15 s so the 2.5 s poll
  does not re-join every owner. Measured on a read-only copy of the live
  state db (928 tasks, 794 issue-bound): projection 0.07 s; 24 evidence reads
  0.24 s uncached; all 794 would be 3.1 s and a 3 MB snapshot. The task page
  itself always reads fresh. Search for an existing analogous cache
  (`ttl|lru_cache|class .*Cache` under `src/`): none; the only TTLs are
  durable claim leases (`worktree_relocation`), which are not read caches.
- The dashboard's evidence link uses the projection's real `issue_id`
  (`/dashboard/tasks/<project>/<issue>`), proven in the journey.
- **Navigation binds the delivered surfaces:** a "Console" nav on the
  dashboard (Operations status and actions `/console`; Projects
  `/console/projects` when the INFRA-353 router is mounted; Development
  profile `/console/profiles` when INFRA-355 is wired), a per-project
  "Manage project" link to `/console/projects/<key>`; the status, projects,
  profile, project-detail and task pages link back to `/dashboard`.
- JS (`static/console.js`): mode is `live` or `mockup` (no more `fixture`);
  the snapshot meta line and snapshot-level "Unavailable" notice follow every
  applied snapshot (`reconcileMeta`), so a page first rendered while the
  projection was unreadable clears once a read succeeds.
- **Design mockup kept separate:** the fixture builders moved verbatim to
  `remote/dashboard_mockup.py` and render only at `GET /dashboard/mockup`
  with a "DESIGN MOCKUP -- sample data ... not production state" banner. The
  route is mounted only when `RemoteDependencies.dashboard_mockup=True`; the
  production wiring (`serve.build_console_dependencies`) never sets it, so in
  `serve-console` the URL is a 404 (asserted). The renderer browser tests
  mount it to exercise `console.js` against every graph shape.
- **Terminal display retired:** `dashboard_render.py` deleted.
  `hermes-orchestrator dashboard --json` is byte-for-byte the same document.
  `dashboard` without `--json` keeps its read-only probe and refusals, then
  prints the snapshot time and a pointer to `http://127.0.0.1:8787/dashboard`
  and `dashboard --json`. `--detail` additionally says the capacity detail
  now lives only in `--json` (see §8).
- README console/graph lines updated.

## 3. Removed files, routes and UI paths

| Removed | Replacement |
| --- | --- |
| `src/hermes_orchestrator/dashboard_render.py` | live dashboard; `dashboard --json` |
| `tests/test_dashboard_render.py` | (tests of the deleted renderer) |
| `GET /dashboard?fixture=<name>` (sample data as the product default) | `GET /dashboard` live; mockup at `/dashboard/mockup` (not mounted in production) |
| `DASHBOARD_FIXTURES`, `_fx_*`, `_build_*_fixture` in `remote/console.py` | moved to `remote/dashboard_mockup.py` |
| Notes input (`.dag-node__note`) in template + JS, its CSS (`.dag-node__note*`) | the INFRA-352 plan editor |
| "FIXTURE DATA" banner, `.dashboard-fixture-banner`, `data-fixture` | `.dashboard-mockup-banner` on the mockup only |
| `/` and login landing on `/console` | land on `/dashboard` |
| human `render_frame` output of `dashboard` | pointer text |

Kept on purpose (useful remote/agent flows, not replaced by parity):
`/console` (the phone-first status page and the only surface for queue,
reprioritize, cleanup and approve-stall actions), `/projects/{key}` (per-project
workers/queue/reviews/stalls summary used by remote sessions; the dashboard
does not show stalls), every `/api/*` JSON route, every POST route,
`dashboard --json`, `dashboard_sources.py`.

## 4. Review contract (docs/review-contract.md)

No write path was added, removed or changed. Every POST route and its owner
is untouched (`git diff origin/main -- src/hermes_orchestrator/remote/project_console.py
src/hermes_orchestrator/task_edits.py src/hermes_orchestrator/remote/commands.py`
is empty). The only removed "save" was the client-only Notes field, which never
reached the server (no entry point, no state change, nothing to replay).

Changed operations and their cases:

| Operation | Entry point | State change | Cases tested | Skipped, why |
| --- | --- | --- | --- | --- |
| Dashboard read `GET /dashboard`, `GET /dashboard/snapshot.json` | console router (production composition in the journey) | none (reads only; the evidence cache is in-process memory) | normal success (journey), unavailable projection (`test_dashboard_default_route_renders_the_shell`), unreadable evidence cases (`test_every_unreadable_case_is_named_never_empty`), bound order, cache expiry | replay/stale/competing/interrupted: a read has no durable write |
| Landing redirects `GET /`, `POST /login` | console router | none (cookie issuance unchanged) | local and cookie sessions land on `/dashboard` (`test_console_local_access`, `test_console_login`, journey) | - |
| `dashboard` CLI without `--json` | `cli._dashboard` | none (mode=ro) | pointer output, schema-mismatch refusal unchanged (`test_dashboard_wiring`) | - |

Editing writes exercised end to end in the journey through the unchanged
routes: create task / subtask (replay-safe create id), dependency add
(prerequisite edge), title/acceptance/milestone edits, a stale-revision
conflict resolved with "Keep mine", an offline edit retried on reconnect,
and a save after a process restart (fresh CSRF for the new local session).

## 5. Rollback / activation

Unchanged and still supported. `serve-console` still confirms startup
against the activation ledger (`RuntimeActivator.confirm_startup`, service
`console`). No migration, no schema change, no binding change: the cmux
console surface is origin-bound, so activating the previous SHA restores the
old console whose `/` lands on `/console` again, and re-activating this SHA
lands on `/dashboard`, both in the same pane with no workspace rebuild.

## 6. Verification (this worktree, headless Chromium, production CSP)

- `tests/remote/test_dashboard_journey_browser.py` (new, 1 journey test, run
  three times consecutively green): production `build_console_dependencies`
  over a real sqlite file and real `Settings`, a fixed loopback port so the
  restart keeps the origin. Covers origin -> `/dashboard`, link the configured
  project, start workers (scripted starter), task + subtask + dependency,
  readiness (dependent `task--blocked`, connector drawn, reason in the
  aria-label), edit, worker/PR/review/CI/merge/activation evidence arriving via
  the live poll and on the task page (real issue id link), profile view,
  pause/archive/restore with the operation history listed and tasks retained,
  reload, a restart (new app, same db, same port), offline/online (field
  "Not saved" + "Offline" banner, then Saved and banner cleared), an unsaved
  edit meeting a competing edit, keyboard (Enter/Space on a node, typing in
  the filter), 390 px (no horizontal overflow, screenshot), light/dark and
  system light/dark, `prefers-reduced-motion` (zero animations), zero CSP
  violations and zero page errors, and `/dashboard/mockup` = 404 in production.
- `tests/remote/test_dashboard_live.py` (new, 6 tests): evidence binding,
  named unavailable reasons, the bound's state rank and recency tie-break
  (more planned tasks than the cap ahead of a running task: the running one
  is read), node recency read, cache expiry.
- Updated: `tests/remote/test_console.py` (mockup route, live default,
  mockup not mounted in production, dashboard link), `test_console_browser.py`
  (renderer tests on `/dashboard/mockup`; the draft-preservation property now
  uses a test-only field in the Notes field's old place), `test_console_login.py`,
  `test_console_local_access.py`, `test_task_edits.py`,
  `test_dashboard_wiring.py`, `test_cli.py` (paused-project test: the human
  render assertions replaced by the pointer; the JSON pause facts remain).
- Focused run (20 files: console, login, local access, task edits, task
  page/evidence, dashboard wiring, serve, serve-console, workspace console,
  profiles, project console, policy, views, the four existing browser files
  and the two new ones): 608 passed, 1 failed:
  `test_console_browser.py::test_waapi_fallback_zero_progress_reversal_retires_stale_entry`,
  a Web-Animations timing test on the mockup route that passed 3/3 alone and
  in a full-file rerun (38/38); treated as a load-timing flake, not a
  regression. `tests/test_cli.py -k "dashboard or paused_project or
  serve_console or orchestrator_workspace"`: 26 passed, 1 pre-existing failure.
- Pre-existing failures, identical on an `origin/main` export (not
  regressions): `tests/remote/test_api.py::{test_caller_that_legitimately_omits_settings_keeps_the_default_worker_limit,test_production_wiring_with_settings_narrows_worker_limit}`,
  `tests/test_dashboard_sources.py::test_work_graph_fact_edges_mark_prerequisite_release`,
  `tests/test_cli.py::test_orchestrator_workspace_ensure_reconciles_a_title_only_suffix_change`.

## 7. Operator checklist: deployed cmux-browser acceptance (required for milestone exit)

Run after this candidate is merged and activated. Do it on the live
runtime, not a worktree. Record every item in the issue.

1. **Record identity.** `git -C <live runtime checkout> rev-parse HEAD` and the
   active activation row (`hermes-orchestrator roles status` or the activation
   ledger's active SHA). Both must equal the merged SHA. Record the SHA and the
   UTC time.
2. **Cold start.** Close the Coordinator workspace's console browser pane (or
   quit cmux), then run `hermes-orchestrator orchestrator-workspace ensure`
   (or let the daemon's maintenance slot restore it). Record: the pane opened
   with no operator action, its URL (`http://127.0.0.1:8787/` redirected to
   `/dashboard`), and a screenshot. It must show the live projects (not "DESIGN
   MOCKUP", not "Unavailable: projection_...").
3. **Health.** `curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8787/healthz`
   = 200; `http://127.0.0.1:8787/dashboard/mockup` = 404.
4. **Journey on a fixture project** (a scratch project in `projects.yaml`,
   never a real one): Manage project -> Connect -> Start workers (record the
   observed start code); Add task, Add subtask, add a prerequisite; confirm the
   dependent task reads blocked with its reason; edit a title (Saved). Record
   the operation ids from `/console/projects/<key>`.
5. **Evidence.** Open a task of an already-delivered issue (any merged issue on
   the live db): expand it, confirm worker/PR/review/CI/merge/activation lines
   and that "Evidence and actions" opens `/dashboard/tasks/<project>/<issue>`
   with the same records. Record the issue id and a screenshot.
6. **Profile view.** Console nav -> Development profile and models renders.
7. **Pause / archive / restore** the fixture project; record that the history
   list on `/console/projects/<key>` shows each operation and the dashboard
   still lists its tasks.
8. **Reload** the pane (Cmd-R): edits persist.
9. **Daemon/console restart.** `launchctl kickstart -k` the console job (the
   operator's supported restart, not an agent action). Record: the open pane
   shows "Live refresh unavailable" / "Offline" during the gap and clears on
   its own; an edit made afterwards saves.
10. **Disconnect/reconnect** (Wi-Fi off/on for a relayed phone session, or
    stop the console briefly): no field reads "Saved" while disconnected; the
    retry lands on reconnect.
11. **Unsaved edit conflict:** type in a title without saving, change the same
    title from a second browser, press Enter in the first: "Changed elsewhere"
    with Keep mine / Use theirs.
12. **Keyboard:** Tab to a task, Enter/Space expands, Escape reverts a draft.
13. **Narrow layout:** a 390 px wide window (or a phone over the existing
    relayed access): no horizontal scroll.
14. **Themes:** System, Light, Dark in the Theme select; macOS appearance
    switch while on System.
15. **Reduced motion:** macOS Accessibility > Display > Reduce motion on;
    expanding a task does not animate.
16. **Rollback proof (optional but recommended):** activate the previous SHA,
    confirm the same pane lands on `/console`, re-activate this SHA.

Evidence to record: merged SHA + active activation SHA, UTC timestamps, the
pane URL, screenshots for steps 2, 5, 9 and 13, the fixture project's
operation ids, the delivered issue id used in step 5, and any deviation.

## 8. Caveats and follow-ups

- Inline evidence is bounded (24 tasks: running, blocked, planned, newest first) and cached 15 s;
  other tasks say so and link to their always-fresh task page.
- Roadmap-only tasks show no inline history (planning-node events are not in
  this read); linked issue tasks show the issue's history.
- The live page renders every projected task (928 on the live db today,
  about 1.4 MB of snapshot JSON with this bound); pre-existing INFRA-352
  behaviour, not changed here.
- `/console` and `/projects/{key}` stay (section 3).
- **Parity gap: capacity.** The retired frame's Capacity/Detail section
  (per-profile usage windows, lease capacity, Codex capacity) was the only
  human view of that data, and no browser page shows it yet. The data is
  unchanged in `dashboard --json` (`snapshot.usage`, `snapshot.leases`,
  `snapshot.capacity`, `snapshot.codex`), and `dashboard --detail` says so.
  A compact capacity panel on the live dashboard is a follow-up.
- The "candidate submitted" graph entry carries no status (the submission
  has no lifecycle state of its own; its review/merge entries carry theirs).
