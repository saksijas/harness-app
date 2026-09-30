# INFRA-352 candidate notes: inline task and dependency edits with visible Linear sync

Issue: INFRA-352 (milestone "Live software factory dashboard", plan item 3).
Owner of task identity, mutation rules and Linear field ownership: INFRA-349
(done). This candidate adds the missing INFRA-349 operations it needs through
the existing owner modules and adds the browser/API adapters.

## 1. Inventory (before this candidate)

### Where the dashboard lives

| Piece | Location | State before |
|---|---|---|
| Served console app | `remote/api.py` `create_operations_app`, console routes in `remote/console.py` `build_console_router`, production wiring `remote/serve.py` `build_console_dependencies` (used by `serve-console`) | live |
| Jo dashboard shell | `GET /dashboard` (`console.py`), `templates/console.html`, `static/console.js`, `static/console.css`, `static/theme.{js,css}`, vendored `static/vendor/**` | INFRA-351: fixture-backed only (`DASHBOARD_FIXTURES`), keyed reconciliation seam `window.hermesDashboard.applySnapshot`, a local-only "Notes" input |
| Live projection | `remote/views.py` `ProjectionViewService` + `DatabaseProjectionSource`, routes `GET /api/projection/{snapshot,changes}` (cookie auth) | INFRA-350: tasks/edges/workers with alias collapse, parentage separate from prerequisites, `milestones_available=False`, no editable fields, no revision per task |
| Old terminal dashboard | `dashboard_render.py`, `dashboard_sources.py` | unrelated (cmux text panes) |
| Local access | `console.py` `request_is_local` (INFRA-356) | local browser needs no login; CSRF bound to a per-process local session id |
| Frontend tests | `tests/remote/test_console_browser.py` (Playwright/Chromium under the production CSP) | no JS unit-test runner in the repo |

### INFRA-349 task operations that existed

| Operation | Owner | Revision check | Event | Linear |
|---|---|---|---|---|
| Roadmap task upsert (title, deliverable=scope, claims, state, `issue_id` link) | `project_work_graph.WorkGraphStore.upsert_node(_in)` | none | `work_graph.node_upserted` | none |
| Prerequisite / parent edge upsert/remove | `WorkGraphStore.upsert_edge_in` / `remove_edge_in` (kind in identity, single-parent index, cross-project owner proof) | none | `work_graph.edge_upserted/removed` | none |
| Manual state | `WorkGraphStore.set_state` | issue-binding authority | `work_graph.node_state` | none |
| Binding + scope fence | `graph_lifecycle.bind_node(_in)`, `scope_hash` (stale binding => "scope changed; explicit binding renewal required") | binding `revision` | yes | none |
| Linear workflow projection | `linear.ExternalEffectStore` (`external_effects`, `begin_in` on the caller's transaction, per-issue `claim`) + `LinearClient.project` (status/assignee only) | Linear `updatedAt` | n/a | status + assignee only |
| CLI | `work-graph show/inspect/import/upsert-node/upsert-edge/remove-edge/set-state/bind/...` | none | as above | none |

Missing for this issue: acceptance, planning priority and milestone fields; a
per-task compare-and-set revision; idempotent request receipts; cycle refusal
at write time (the graph only *reported* cycles); any planning-field Linear
write (title/description), link validation, or issue creation; browser JSON
routes; a live (non-fixture) dashboard data source.

### Acceptance items: before -> after

| Acceptance item | Before | After (this candidate) |
|---|---|---|
| Inline editable text in viewing geometry, subtle editable background | no (fixture notes input) | yes: borderless fields in the expanded task, tinted with the task's own ink (`color-mix(currentColor 7%)`), same font/line height |
| Save after 3 s idle / Enter / blur; Shift+Enter newline; Escape reverts | no | yes (`EditCore`, browser-tested) |
| Expected revisions | no | `work_nodes.plan_revision` CAS on every planning write |
| Draft kept on failure/conflict, in-place resolution | no | yes: "Changed elsewhere: ... [Keep mine] [Use theirs]" |
| Live refresh never overwrites active typing | n/a | yes: only fields without a draft follow committed state; focus preserved |
| No double-create; out-of-order responses cannot replace newer text | no | create node id = f(request id); saves serialized per task; drafts never overwritten by responses |
| Lost response retry idempotent | no | `request_id` -> receipt event `task-edit:<id>`; identical replay returns stored result with zero writes |
| Offline never shows Saved | n/a | "Not saved (offline)" + retry on `online`; Saved only on a 200 from Harness |
| Mutation + event + pending Linear op in one transaction | partially (activation only) | yes, one `BEGIN IMMEDIATE` per request (proved by a failure-injection test) |
| Retries reconcile external effects | status/assignee only | `TaskLinearSync` drain: dashboard auto follow-up + Retry, and `work-graph linear-sync` CLI |
| Show link validation failure / local-only / delayed and retried sync | no | `plan.linear`: `local_only`, `link_state` (linked/validating/valid/invalid/creating), sync `pending/retrying(attempts,error)/applied/failed` |
| Worker receipt when scope changes affect active work | fence existed | scope/acceptance edit of a bound task makes the binding stale; the task shows "scope changed; explicit binding renewal required" |
| Editing current scope never rewrites attempt/candidate evidence | n/a | proved: every table except `work_nodes`/`work_edges`/`events`/`external_effects`/journal watermark is byte-identical across an edit |
| Invalid cycles/references refuse with zero writes | no | `dependency_cycle` (alias-collapsed), `parent_cycle`, `unknown_reference`, `stale_revision`, invalid fields -- all zero writes |
| Reload and daemon restart retain an acknowledged edit | n/a | proved (reopen DB + new app; browser reload) |

## 2. What changed

* Migration `0133_task_plan_fields.sql` (0132 is INFRA-353's project registry): `work_nodes.plan_revision`
  (default 1, CHECK > 0), `acceptance`, `plan_priority`, `milestone`.
  Named `plan_revision` because `graph_lifecycle._rows` selects `n.*` beside
  `work_node_bindings.revision`. Additive; schema max 131 -> 133 (gap at 132 until INFRA-353 merges; the runner applies every unrecorded version).
* `project_work_graph.WorkGraphStore.update_plan_in` (new, INFRA-349 owner):
  CAS planning columns + `plan_revision + 1` in the UPDATE's own WHERE,
  `work_graph.node_plan_edited` event (names columns, not text).
  `upsert_node_in` now also bumps `plan_revision` on conflict-update.
* `graph_lifecycle.scope_hash`: `acceptance` joins the scope hash only when
  set, so every existing binding keeps its digest (tested).
* `task_edits.py` (adapter over the owner): `TaskEditService.create_task`,
  `edit_task` (title/scope/acceptance/milestone/priority/parent),
  `set_dependency`, `link_linear`, `unlink_linear`, `create_linear_issue`;
  `read_plan_in`/`read_project_plans`/`linear_state_in` read side.
* `linear.py` (INFRA-349 Linear owner): `read_linear_issue`,
  `update_linear_issue_text` (title/description only),
  `create_linear_issue` (client-chosen stable issue UUID; adopt-by-id on a
  refused retry), `LinearIssueMissing`.
* `task_linear_sync.py`: `TaskLinearSync` drain (per-task claim of the same
  CAS shape as `ExternalEffectStore.claim`), `KeychainTaskLinearSync`,
  `task_linear_sync_from_settings`.
* `external_effects` operations `task_link`/`task_sync`/`task_issue_create`
  (adapter `linear`) are excluded from `reconcile._stage_linear` (which
  parses workflow-projection requests) and from the system wind-down
  "remaining work" gate (like `project`).
* `views.py`: `TaskProjectionView.plan` (sanitized through the same
  vocabulary redaction; redacted fields listed in `redacted_fields` and shown
  read-only); `milestones`/`milestones_available` now from the plan.
* `remote/policy.py`: `RemoteIntent.EDIT_TASK` allowlisted (no confirm form;
  its console surface is the editor).
* `remote/console.py`: `GET /dashboard?source=live` (live projection, editor
  enabled; fixtures remain the default until INFRA-357), `GET
  /dashboard/snapshot.json` (2.5 s poll), `GET /dashboard/api/csrf`, `POST
  /dashboard/api/tasks{,/edit,/dependency,/linear-link,/linear-unlink,
  /linear-create,/linear-sync}`. Header CSRF scoped to `/dashboard/api/tasks`.
* `serve.py` wires `TaskEditService` and the keychain drain (only when
  `config/linear.yaml` routing exists).
* `cli.py`: `work-graph linear-sync [--node] [--limit] [--json]`.
* Frontend: `static/task_editor.js` (`EditCore` + DOM binding), hooks in
  `console.js` (config island, live polling, revision-ordered snapshots),
  template/CSS.

### Pre-submit critique corrections (F1-F6)

* **F1 link validation gates writes.** A title sync is journaled only if
  the task's latest dashboard link validation for that issue did not fail;
  the drain retires a sync whose link is `invalid` and holds (`waiting`,
  untouched, no attempt counted) one whose validation is still pending or
  retrying. A link made outside the dashboard (importer, an issue Harness
  created) has no validation row and is trusted as linked.
* **F2 description is Linear-owned for linked issues (chosen: the simpler
  option).** Per INFRA-349 field ownership, Harness projects only the
  **title** to an already-linked issue; scope/acceptance edits never write
  the Linear description, and linking never imports it. The description is
  written once, from local scope + acceptance, only when Harness itself
  creates the issue.
* **F3 UUID v4, typed rejection.** Each create request stores a fresh
  `uuid4` (`issue_uuid`) in its journaled request; every retry of that
  effect sends it. A GraphQL rejection with no issue under that id raises
  `LinearRequestRejected` and ends the effect `failed` (`linear_rejected`);
  only transport failures retry.
* **F4 edit during an in-flight create.** The create's completing
  transaction links the issue and, if `plan_revision` moved past the
  revision the drain read and the title changed, journals a title sync in
  the same transaction.
* **F5 fresh id per create request.** Effect id
  `linear-task:<node>:create:<request_id>`; at most one pending create per
  task; `link_linear` refuses `linear_create_pending` while one is in
  flight; a failed create is retried by a new request (new UUID), and a
  create after an unlink makes a new issue, never re-linking the old one.
* **F6 daemon drain.** `_run_daemon` gains `task_linear_sync_tick`, a
  maintenance step after credential renewal (suppressed like its
  neighbours), composed as `_task_linear_sync_tick(database, settings)`:
  at most `DAEMON_TICK_LIMIT` (10) effects per tick, the keychain is read
  only when something is pending, `None` without Linear routing. Pending
  task effects stay out of the wind-down gate; `system status` reports
  their count as `task_linear_pending`.
* **Bound tasks.** Autosave of scope/acceptance on a task bound to running
  work marks that binding stale without a confirmation step (it is the
  existing INFRA-349 fence; the work must renew). The editor now shows
  "Bound to running work (<execution>). Saving scope or acceptance marks
  its binding for explicit renewal." on such tasks.

### Merger correction 1dbbf5ad P1

* A title update Linear answers with a GraphQL error or `success != true`
  (token cannot write, archived issue) settles `failed`
  (`linear_rejected`) after one attempt, like a rejected create. Only
  transport failures retry.
* `LinearGraphQLTransport` now reads a 4xx response carrying a JSON
  `errors` body as a GraphQL answer (Linear reports validation,
  not-found and permission errors that way, on 200 or 400), so not-found
  and adopt-after-lost-create are never misrouted to retry by
  `raise_for_status`. `RATELIMITED` answers, 429 and 5xx stay transient
  (`LinearRateLimited` is a `ConnectionError`).
* The drain picks the least recently attempted effect first
  (`ORDER BY updated_at`; every claim, attempt and wait moves an effect to
  the back), and the daemon's unattended drain skips an effect in backoff
  (30 s doubling, capped at 30 min). A failing or waiting effect cannot
  hold the head of the queue.
* The daemon drain is bounded to 10 effects and 20 s per tick
  (`asyncio.wait_for` on the remaining budget). An effect cut off at the
  deadline has its claim released and stays pending; every effect is
  idempotent to repeat.
* A retrying effect journals one `task.linear_sync_recorded` event when it
  enters `retrying`, not one per attempt.

## 3. Review contract per changed operation

Common to all task-edit routes: **entry point** `POST /dashboard/api/tasks...`
(console router, local-or-cookie session, header CSRF, `EDIT_TASK` policy) ->
`TaskEditService`; **state change** one `BEGIN IMMEDIATE`: node/edge writes
and their `work_graph.*` events, any `external_effects` row, the `task.edited`
receipt (`event_id = task-edit:<request_id>`); **identity** exact `roadmap:`
node id + `plan_revision`; references resolved to an existing task of the
same project; **replay** identical request -> stored result, zero writes;
same id + different request -> `request_id_reused`, zero writes; **refusal**
typed code, raised before commit -> zero writes.

| Operation | Specific checks | Crash between local commit and Linear | Competing mutation | Tests |
|---|---|---|---|---|
| create (task/subtask) | node id = sha(request id); parent resolves in project; parent edge only (never a prerequisite) | local-only: no effect | node id collision impossible across request ids | create, replay, reuse, subtask, bad parent |
| edit | revision CAS; unchanged values ack without bump; a linked task's title edit journals one title-only `task_sync` (older pending syncs retired; none if the link failed validation) | pending sync stays; drain retries it | exactly one of two same-revision edits wins | edit+restart, stale, competing, replay, invalid, no-op |
| dependency add/remove | cycle check over prerequisite edges with bound aliases collapsed to their execution node; self edge; unknown reference | n/a | revision CAS | add/remove/cycle/self/unknown/stale, alias cycle |
| parent change | parent-chain cycle refusal | n/a | revision CAS | parent cycle |
| link | issue id shape; not bound to an execution (link is scope-hash input); not terminal; not already linked; issue not linked by another task of the project | pending `task_link` validation committed with the link | revision CAS | link+validate, invalid shape, not-found -> `invalid` |
| unlink | not bound / not terminal | pending link/sync retired (`completed`+`retired`), nothing written to Linear | revision CAS | unlink |
| create Linear issue | unlinked; a new effect + UUID v4 per request; at most one pending | the drain adopts the issue under the stored UUID after a lost response; a GraphQL rejection ends `failed` | a second request (or a link) while pending -> `linear_create_pending` | lost response adopts one issue; rejection; edit during create; re-create after unlink |
| drain (`TaskLinearSync.run`, dashboard, CLI, daemon tick) | per-task claim; sync applied only if still linked to the same issue AND that link validated (invalid -> retired, pending -> waiting) | transport error -> stays `pending`, `attempts`/`last_error` (shown `retrying`); not-found -> `failed`; completion + (create) link + event in one transaction | a newer sync waits while a superseded one is in flight (claim kept on retire) | drain tests incl. in-flight ordering, CLI |

## 4. Verification

* Backend: `tests/test_task_edits.py` (35 tests, including F1-F6) through the real console
  routes on `build_console_dependencies` over a real sqlite file, the real
  drain over a scripted GraphQL transport, and the real CLI.
* Browser: `tests/remote/test_task_editor_browser.py` (9 tests, headless
  Chromium, real uvicorn + sqlite): deterministic `EditCore` cases (idle save
  with rapid typing and a slow response, lost-response retry with the same
  request id, offline, conflict via refresh and via 409, Escape, create id
  stability) and the live page end to end (idle save, Shift+Enter, Enter,
  refresh mid-typing keeps the draft and focus, Escape, reload, conflict
  "Keep mine", offline blur then online retry, subtask create with a double
  Enter, link field surviving refresh, pending validation display).
* Updated: `tests/test_db.py` (schema 133; lower-number probe moved to 9133/9150), `tests/remote/test_policy.py`
  (10 allowlisted intents), `tests/remote/test_console.py` (packaged asset
  lists include `task_editor.js`).

## 5. Follow-ups (not in this candidate)

1. (Done in F6: the daemon maintenance tick drains pending effects.)
2. **Issue- and packet-backed task text.** Only roadmap tasks carry an
   editable plan. An issue task with no roadmap alias shows "Planned outside
   the dashboard"; its scope/acceptance stay Linear-owned. Pulling Linear
   edits back into a linked task's local plan (Linear -> Harness planning
   sync) is not implemented; linked-task edits push only the title Harness -> Linear; the description
   of a linked issue is Linear-owned (F2).
3. **Title editing in the collapsed node header.** Title/scope/acceptance are
   edited in the expanded task disclosure (same geometry as the detail text),
   not inside the collapsed toggle button (a button cannot contain a text
   field). A header-level inline title editor is a UI follow-up.
4. **Milestone as a label.** `milestone` is a free-text planning label on the
   task; there is no milestone entity, ordering or Linear project-milestone
   mapping.
5. **Live dashboard is opt-in** (`/dashboard?source=live`); the default
   route and fixtures stay until INFRA-357's cutover. The live page shows
   evidence/history as unavailable (INFRA-354).
6. **Redacted text is read-only in the browser** (the vocabulary redaction
   hides e.g. "token"/"environment"); such fields must be edited via Linear
   or the CLI.
7. **Importer interplay.** `work-graph import` overwrites title/scope/link of
   a roadmap node it re-imports (pre-existing semantics) and now bumps its
   revision, so an open draft turns into a conflict rather than a silent
   overwrite; importer edits journal no Linear sync.
8. **Pre-existing failures observed on origin/main (not regressions):**
   `tests/remote/test_api.py::{test_caller_that_legitimately_omits_settings_keeps_the_default_worker_limit,test_production_wiring_with_settings_narrows_worker_limit}`
   (INFRA-433 keychain spawn guard),
   `tests/test_graph_lifecycle.py::test_reseed_dedupe_authority_is_an_indexed_primary_key_lookup`
   (plans an index SEARCH after 0130),
   `tests/test_work_graph_cli.py` render/import tests (missing `slot_limit`),
   `tests/test_dashboard_wiring.py::test_dashboard_once_prints_a_full_frame_with_trailing_newline`.
   Each fails identically on an `origin/main` export.
