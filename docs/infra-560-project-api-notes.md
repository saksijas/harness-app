# INFRA-560 slice B: project write JSON API — review-contract notes

Scope: `src/hermes_orchestrator/remote/project_console.py` only. The five
new JSON routes are thin twins of the existing `/console/projects/*` HTML
forms — each calls the exact same `ProjectRegistry` method (`register`
via `_register_call`, `request_start` via `_start_call`, `archive`,
`restore`, and the existing `_drive`/`registry.operation()` pair for
resume) that the HTML routes already call, in the same closure
(`build_project_router`), so this is a new entry point over unchanged
state-change logic, not a new mechanism.

## CSRF: one token source

The JSON API verifies `x-csrf-token` like the task API, with the token
from `GET /dashboard/api/csrf`. A `CsrfService` token's MAC is keyed on
`claims.session_id`, and `build_console_router` and `build_project_router`
used to mint separate per-process local session ids, so a console-issued
token never verified on the project router for a local request.
`create_operations_app` now mints one id (`console.new_local_session_id`)
and passes it to both routers; each still defaults to minting its own when
built standalone. CSRF stays required for local requests (INFRA-356), and
the domain separator is the task API's (`_PROJECT_API_CSRF_PATH =
_TASK_API_CSRF_PATH`). A remote cookie session was never affected.

## Per-operation statement (contract section 1)

All five share: **refusal behavior** — every refusal (auth, CSRF,
malformed/extra-key body, or a typed `ProjectRegistryRefused`) answers
`{refused: code, message, detail}` with a non-2xx status
(`_JSON_REFUSAL_STATUS`) and zero durable writes; a `ProjectRegistryRefused`
guarantees this itself (its callers never write outside its own
transaction), and every non-registry refusal returns before the registry
is called at all.

- **`POST /dashboard/api/projects`** (register/connect)
  - Entry point: `api_register`, sharing `_register_call` with the HTML
    `register_submit` route.
  - State change: `project_registrations` INSERT (`revision=1`), an
    `events` row, and a `project_operations` row, one transaction
    (`ProjectRegistry.register`); a reserved project key or an
    already-configured project with different repo/branch is a
    `config_mismatch`/`reserved_project_key` refusal before any write.
  - Identity: `idempotency_key` (16–128 char token) is the replay key;
    `project_key` is the row identity checked against an existing
    registration for `duplicate_project`.
  - Retry/recovery: replaying the same `idempotency_key` (and the same
    request digest) returns the prior operation, no new row
    (`register_replay`/`_replay`). A different key for an
    already-registered project is `duplicate_project`.
  - Refusal: `duplicate_project`, `config_mismatch`,
    `reserved_project_key`, `invalid_idempotency_key`, `invalid_request`
    (shape), `csrf_rejected`, `forbidden_intent`.

- **`POST /dashboard/api/projects/{key}/start`**
  - Entry point: `api_start`, sharing `_start_call` with the HTML
    `project_start` route.
  - State change: `ProjectRegistry.request_start` commits an `accepted`
    `project_operations` row synchronously; `_start_call` then drives the
    effect (`starter.start`) as a background asyncio task, which later
    calls `record_start_result` (`observed`/`failed`) on its own
    transaction — a genuine two-phase commit, not something this slice
    changes.
  - Identity: `idempotency_key` is the replay key; `project_key` +
    `issue_id` form the request digest.
  - Retry/recovery: replaying the same key while `accepted` returns the
    same (still in-flight) operation; a start already `accepted` for the
    project refuses `start_in_flight` naming the in-flight
    `operation_id`, unless resumed. With no starter wired
    (`_UnavailableStarter`), the effect always resolves `failed` /
    `start_unavailable`, never a simulated success.
  - Refusal: `archived`, `not_in_desired_configuration`,
    `start_in_flight`, `invalid_issue`, `invalid_idempotency_key`,
    `invalid_request`, `csrf_rejected`, `forbidden_intent`.

- **`POST /dashboard/api/projects/{key}/archive`**
  - Entry point: `api_archive`, calling `registry.archive` directly (no
    shared helper needed — already a single call on both the HTML and
    JSON side).
  - State change: UPDATE (or, for a configured-but-unconnected project,
    INSERT) `project_registrations` guarded by
    `WHERE revision = expected_revision`, `revision += 1`,
    `state='archived'`; an `events` row and a `project_operations` row on
    the same transaction.
  - Identity: `expected_revision` (CAS) and `preview_digest` (proves the
    preview the operator confirmed still matches what the archive would
    record) are both checked before the write.
  - Retry/recovery: `idempotency_key` replay returns the same operation.
    A stale `expected_revision` refuses `stale_revision` with zero
    writes; a stale `preview_digest` refuses `preview_stale`.
  - Refusal: `stale_revision`, `preview_stale`, `archived` (already),
    `invalid_idempotency_key`, `invalid_request`, `csrf_rejected`,
    `forbidden_intent`.

- **`POST /dashboard/api/projects/{key}/restore`**
  - Entry point: `api_restore`, calling `registry.restore` directly.
  - State change: UPDATE `project_registrations` guarded by
    `WHERE revision = expected_revision AND state = 'archived'`,
    `revision += 1`, `state='active'`; an `events` row and a
    `project_operations` row. Restore never starts a worker
    (`workers_started: False` in the operation result) — this is proven
    by `test_archive_then_restore_does_not_start_workers` asserting
    `harness.starter.calls == []` after the restore.
  - Identity: `expected_revision` (CAS) against the archived row.
  - Retry/recovery: `idempotency_key` replay returns the same operation.
    Stale `expected_revision` refuses `stale_revision`, zero writes.
  - Refusal: `stale_revision`, `not_archived`, `unknown_project`,
    `invalid_idempotency_key`, `invalid_request`, `csrf_rejected`,
    `forbidden_intent`.

- **`POST /dashboard/api/projects/operations/{id}/resume`**
  - Entry point: `api_operation_resume`, reusing the existing
    `registry.operation` read and `_drive` function the HTML resume route
    already uses (no new driving logic).
  - State change: none of its own; if the named operation is a
    `start_workers` operation still `accepted`, it re-drives the same
    effect (`_drive`), which is idempotent per operation
    (`in_flight` set) and adopts a live start-lane child rather than
    duplicating one.
  - Identity: `operation_id` path segment; `unknown_operation` (404) if
    it does not exist.
  - Retry/recovery: this route **is** the interrupted-external-action
    recovery path — an operation accepted but never driven (console
    restart, or a caller that wrote `request_start` directly) is exactly
    what resume converges, without a duplicate start. Proven by
    `test_operation_resume_json_redrives_an_interrupted_start`.
  - Refusal: `unknown_operation`, `start_in_flight` (a detached driver
    from an earlier process is still alive), `csrf_rejected`,
    `forbidden_intent`.

## Applicable cases (contract section 2)

| Case | Covered by |
| --- | --- |
| Normal success | `test_register_success_returns_operation_revision_and_project` |
| Duplicate or replay | `test_duplicate_register_is_refused_with_zero_writes`, `test_replay_of_the_same_idempotency_key_returns_the_same_operation` |
| Stale input | `test_stale_expected_revision_on_archive_is_refused_with_zero_writes` |
| Interrupted external action | `test_operation_resume_json_redrives_an_interrupted_start` (an accepted-but-undriven start, resumed with no duplicate effect); `test_start_with_no_starter_wired_reports_start_unavailable` (the effect itself reports honestly rather than guessing) |
| Competing mutation | **Skipped** — see below |
| Follow-on lifecycle transition | `test_archive_then_restore_does_not_start_workers` (restore finds the archived state and recovers to active without starting a worker); `test_operation_resume_json_redrives_an_interrupted_start` |

**Competing mutation skipped**: the CAS itself
(`WHERE revision = expected_revision`, and the `idempotency_key` unique
replay row) lives entirely in `ProjectRegistry.archive`/`.restore`/
`.register`/`.request_start`, unchanged by this slice. The two-connection
race is already proven at that layer by
`tests/test_project_registry.py::test_competing_archives_on_two_connections_have_exactly_one_winner`
(two `Database.open` connections, one archive wins, the other refuses
`archived` with zero writes). This slice adds a JSON HTTP entry point in
front of the same call; re-running the same race through `httpx` would
exercise the identical SQL guard a second time through a different
transport, not new behavior, so it is not repeated here.

Also covered, beyond the plan's minimum list, because it is the same
security property the HTML routes already guarantee and this slice must
not weaken: `test_missing_or_invalid_csrf_token_is_refused_with_zero_writes`,
`test_remote_session_cannot_write_via_json_api` (INFRA-356: a
validly-authenticated, validly-CSRF-tokened *remote* session still
cannot write — registration and start touch host git paths and spawn
host processes), and `test_malformed_json_body_is_refused_invalid_request`
(an unknown JSON key is refused before the registry is ever called).

## Final route list (slice D)

This is every dashboard route the INFRA-560 rebuild ships. "Local-only"
means `request_is_local` (INFRA-356) must also hold: a request carrying a
valid remote session cookie is refused 403 `forbidden_intent`. The design
mockup route `/dashboard/mockup` and its `?fixture=` sample data are gone.
The sample graphs survive only as test fixtures
(`tests/remote/dashboard_fixtures.py`), which the browser tests serve by
intercepting `/dashboard/snapshot.json`.

| Method and path | Owner | Auth | Local-only |
| --- | --- | --- | --- |
| `GET /` | console.py | none (redirect only) | no |
| `GET /login`, `POST /login` | console.py | none / login form | no |
| `GET /dashboard` | console.py | local or cookie, STATUS | no |
| `GET /dashboard/snapshot.json` | console.py | local or cookie, STATUS | no |
| `GET /dashboard/api/board?project=` | console.py | local or cookie, STATUS | yes |
| `GET /dashboard/api/explain/{issue_id}` | console.py | local or cookie, STATUS | yes |
| `GET /dashboard/api/projects` | console.py | local or cookie, STATUS | yes |
| `GET /dashboard/api/projects/{key}/archive-preview` | console.py | local or cookie, STATUS | yes |
| `GET /dashboard/api/jobs` | console.py | local or cookie, STATUS | yes |
| `GET /dashboard/api/status` | console.py | local or cookie, STATUS | yes |
| `GET /dashboard/api/tasks/{project}/{issue}/evidence` | console.py | local or cookie, STATUS | yes |
| `GET /dashboard/api/profile-rollout` | console.py | local or cookie, STATUS | yes |
| `GET /dashboard/api/csrf` | console.py | local or cookie | no |
| `POST /dashboard/api/tasks` and `/tasks/edit`, `/dependency`, `/linear-link`, `/linear-unlink`, `/linear-create` | console.py | local or cookie, EDIT_TASK, CSRF | no (INFRA-352) |
| `POST /dashboard/api/tasks/linear-sync` | console.py | local or cookie, EDIT_TASK, CSRF | no (INFRA-352) |
| `GET /dashboard/tasks/{project}/{issue}` | console.py | local or cookie, STATUS | no |
| `POST /dashboard/api/projects` | project_console.py | local session, CSRF | yes (section 1 above) |
| `POST /dashboard/api/projects/{key}/start`, `/archive`, `/restore` | project_console.py | local session, CSRF | yes (section 1 above) |
| `POST /dashboard/api/projects/operations/{id}/resume` | project_console.py | local session, CSRF | yes (section 1 above) |
| `GET /api/status` | api.py | cookie only (`_authenticate`), STATUS | no |
| `GET /api/tasks/{project}/{issue}/evidence` | api.py | cookie only (`_authenticate`), STATUS | no |
| `GET /api/profile-rollout` | api.py | cookie only (`_authenticate`), STATUS | no |
| `/console`, `/console/projects...`, `/console/profiles` | unchanged | unchanged | unchanged |

Board, explain, projects, archive-preview, jobs, status, task evidence and
profile-rollout are local-only (the last three under
`/dashboard/api/status`, `/dashboard/api/tasks/{project}/{issue}/evidence`
and `/dashboard/api/profile-rollout`) because their bodies carry account
and session ids, operator free text, host paths and (for jobs) log paths.
The tailnet console never screens those fields, so a remote session does
not get them at all. `tests/remote/test_board_api.py` parametrizes a
remote cookie (403 `forbidden_intent`) and a local request (200) over the
five board/explain/projects/archive-preview/jobs routes;
`tests/remote/test_dashboard_local_reads.py` does the same for the three
`/dashboard/api` status/evidence/profile-rollout twins.

**`/api/*` keeps the INFRA-356 policy unchanged.** `GET /api/status`,
`/api/tasks/{project}/{issue}/evidence` and `/api/profile-rollout`
(`remote/api.py`) authenticate through the plain `_authenticate` — a
cookie-less local request is refused 401 `unauthorized` there exactly as
on `origin/main`, never admitted the way the console's local-only routes
are. This was reverted back into place (reverting `0ab794c9` and
`cbe88322`, which had let a cookie-less local request read these three
`/api/*` routes) precisely because `/api/*` is not the browser console:
it is read by `curl -i http://127.0.0.1:8787/api/status` in
`docs/operations/remote-access.md` step 4, which asserts a 401 there as
proof "the authentication boundary is intact" — a fact that must not
depend on whether the operator happens to run `curl` from the same host
the daemon runs on. **The runbook (`docs/operations/remote-access.md`)
needs no change**: its step 4 `curl -i .../api/status` -> 401 assertion
is exactly what `/api/status` still does. The dashboard page itself now
reads its three panels from the `/dashboard/api` twins above instead.

## Per-operation statements for the read and task routes (contract section 1)

The five project write routes are covered in section 1 above. The rest
follow.

**Common to every read below:**
- **State change:** none. No journal, event or registry write, and no
  external call.
- **Replay:** a pure read, so repeating it is harmless and returns the
  current state.
- **Refusal:** each refusal is a static code in `{"code": ...}`, never
  echoing input.

**`GET /dashboard`**
- **Entry point:** `console.dashboard`.
- **Identity:** `_authenticate` (local or cookie), then the STATUS intent.
- **What it renders:** only the page config (`editable`, `linear_sync`,
  `csrf`, `projects`, `projects_console`, `profiles_console`, `jobs`) and
  no projection data. The script then reads every fact from the routes below.
- **Refusal:** 401 `unauthorized`, 403 `forbidden_intent`.

**`GET /dashboard/snapshot.json`**
- **Entry point:** `console.dashboard_snapshot` →
  `DatabaseProjectionSource`, one `read_snapshot()` cut.
- **Identity:** as `/dashboard`.
- **Evidence bound:** `evidence_tasks_max` limits how many tasks get graph
  evidence. At 0 the recency read and the sort are skipped entirely.
- **Refusal:** 401, 403 `forbidden_intent`, 503 `projection_unavailable`,
  503 `projection_failed`.

**`GET /dashboard/api/board?project=`**
- **Entry point:** `_board_read` → `BoardApi.board` →
  `explain.build_board`, the same projection the `harness board` CLI
  renders, over one `read_snapshot()`.
- **Identity:** local or cookie, STATUS, then local-only. The project must
  be in the console's `project_keys`.
- **Refusal:** 401, 403 `forbidden_intent`, 503 `board_unavailable`,
  404 `unknown_project`, 503 `board_failed`.

**`GET /dashboard/api/explain/{issue_id}`**
- **Entry point:** `BoardApi.explain_issue` → `explain.issue_project`,
  then `explain.explain_issue`, in the same snapshot.
- **Identity:** as board. An issue whose project is outside `project_keys`
  is treated as unknown: 404 `unknown_issue`, decided from the same
  snapshot without a second lookup.
- **Refusal:** 401, 403, 503 `board_unavailable`, 404 `unknown_issue`,
  503 `board_failed`.

**`GET /dashboard/api/projects`**
- **Entry point:** `BoardApi.projects` → `ProjectRegistry.list_projects`
  and `operations_for(limit=20)`. This is the same registry the write
  routes use.
- **Identity:** as board.
- **Operation ordering and filtering:** operations are listed newest
  first, and each carries an `observed` flag. Of `result`, only
  `issue`/`code`/`effect` are returned (`_OPERATION_RESULT_KEYS`); a
  start's `detail` never leaves the registry.
- **Refusal:** 401, 403, 503 `board_unavailable`, 503
  `projects_unavailable`, 503 `projects_failed`.

**`GET /dashboard/api/projects/{key}/archive-preview`**
- **Entry point:** `ProjectRegistry.archive_preview`, the digest the
  archive write must echo.
- **Identity:** as board.
- **Refusal:** 401, 403, 503 `board_unavailable`, 503
  `projects_unavailable`, 404 `unknown_project`, 503 `projects_failed`.

**`GET /dashboard/api/jobs`**
- **Entry point:** `BoardApi.jobs` → `background_jobs.read_job_rows` (one
  `read_snapshot()`) and `configured_job_names(config_dir)`, the same read
  the `board` CLI renders.
- **Identity:** as board.
- **Configured marking:** a row that `config/jobs.yaml` no longer names is
  returned with `configured: false`. The Workers view shows it as "No
  longer configured".
- **`jobs_error`:** carries a jobs.yaml load error, or the board's own
  "absent; rows below are not configured" note.
- **Refusal:** 401, 403, 503 `board_unavailable`, 503 `jobs_failed`.

**`GET /dashboard/api/status`**
- **Entry point:** `_local_status_read` (the same locality gate `_board_read`
  builds on) then `status.summary().model_dump(mode="json")` — the exact
  call `GET /api/status` makes, never a second copy of it.
- **Identity:** local or cookie, STATUS, then local-only (a remote cookie
  session is refused here too, same as board).
- **Refusal:** 401, 403 `forbidden_intent`.

**`GET /dashboard/api/tasks/{project}/{issue}/evidence`**
- **Entry point:** `_local_status_read` then
  `task_evidence.read(project_key, issue_id)` → `screen_page` →
  `page.as_dict(contextual_actions(page, confirmations.available))` — the
  exact call chain `GET /api/tasks/{project}/{issue}/evidence` makes.
- **Identity:** as status above.
- **Refusal:** 401, 403 `forbidden_intent`, 503
  `task_evidence_unavailable` (no provider wired), 404 `unknown_task`
  (unknown project or malformed id, never echoed).

**`GET /dashboard/api/profile-rollout`**
- **Entry point:** `_local_status_read` then
  `profile_rollout.snapshot().model_dump(mode="json")` — the exact call
  `GET /api/profile-rollout` makes.
- **Identity:** as status above.
- **Refusal:** 401, 403 `forbidden_intent`, 503
  `profile_rollout_unavailable` (no provider wired), 503
  `profile_rollout_failed` (the provider raised).

**`GET /dashboard/api/csrf`**
- **Entry point:** `console.dashboard_csrf`.
- **State change:** issuing an HMAC token stores nothing.
- **Identity:** `_authenticate`. The token is bound to the session id and
  the `/dashboard/api/tasks` domain path.
- **Refusal:** 401 `unauthorized`.
- **Shared holder:** `console.js` holds the single token and refreshes it
  on a `csrf_rejected`. `task_editor.js` borrows that holder
  (`Editor.init({csrf: {token, refresh}})`) instead of keeping its own.

**Task writes (`POST /dashboard/api/tasks...`, INFRA-352, unchanged by INFRA-560)**
- **Entry point:** `_task_call` → `TaskEditService` (`create_task`,
  `edit_task`, `set_dependency`, `link_linear`, `unlink_linear`,
  `create_linear_issue`).
- **State change:** one `BEGIN IMMEDIATE` transaction per request. It holds
  the work-graph node/edge write, its events, any pending Linear
  `external_effects` row, and the `task.edited` receipt.
- **Identity:** `_authenticate`, EDIT_TASK, and the `x-csrf-token` header.
  Edits name the exact `roadmap:` node id and carry `plan_revision`, which
  the `UPDATE` itself compares.
- **Replay:** `request_id` is the idempotency key (`task-edit:<request_id>`
  receipt). A replay returns the stored result; the same id with a
  different request refuses `request_id_reused`.
- **Refusal:** 401, 403 `forbidden_intent`/`csrf_rejected`, 503
  `task_edits_unavailable`, 400 `invalid_request` (malformed body, unknown
  or missing keys, wrong types), and a `TaskEditRefused` status and code
  raised before commit. Every refusal writes nothing.

**`POST /dashboard/api/tasks/linear-sync`**
- **Entry point:** `TaskLinearSync.run(node_id, limit=5)`.
- **State change:** it drains the node's already-durable pending Linear
  effects. The local edit was committed earlier, and a retry reuses the
  same effect id.
- **Identity:** as the task writes. `node_id` must be a `roadmap:` id.
- **Refusal:** 401, 403, 503 `linear_sync_unavailable`, 400
  `invalid_request`, 503 `linear_sync_failed`. On a failed drain, every
  effect is left exactly as it was found.

**Refusal registry:** `invalid_request` is now a registered refusal in
`refusals.py`, with a "retry after correcting the body" clear, rather than
a pending one. `test_pending_clear_only_shrinks` forbids adding pending
codes.

**Operations in the Projects view:**
- The status line reads the newest operation (the first in the list).
- Resume is offered only for the newest *accepted* `start_workers`
  operation. A newer archive or restore never hides it, and an older
  start is never resumed in its place.
- This is proven in the browser by
  `test_console_browser.py::test_project_operations_read_newest_first_and_resume_only_a_start`.

## Deferred: Import (operator decision to accept)

The walkthrough in `implementation-scope.md` includes "inspect/import its
task graph". The **inspect** half ships: the Graph and List views render
the project's work graph from `snapshot.json`. The **import** half has no
dashboard route, button or dialog. The page cannot bring a project's
existing plan (a roadmap document, or its linked Linear project's issues)
into the work graph. What exists today is the CLI importer,
`hermes-orchestrator work-graph import --project KEY --file ROADMAP.json`
(`work_graph_cli.import_roadmap`). It validates node and edge ids, is
idempotent by comparison, and never regresses a `done` node unless
`--force` is given. Nothing imports from a Linear project.

**Decision for the operator to accept:** INFRA-560 ships without Import in
the browser. A project's graph is seeded with the CLI importer, or built
task by task in the dashboard editor. The browser walkthrough
(`tests/remote/test_dashboard_walkthrough_browser.py`) covers every other
step and does not claim Import.

**Proposed follow-up issue:** "Dashboard: import a project's task graph
(roadmap document or linked Linear project)". Scope:

- A `POST /dashboard/api/projects/{key}/import` write, with the same
  local-session, CSRF, idempotency-key and zero-write-refusal contract as
  the other project writes. It calls `import_roadmap` for an uploaded
  roadmap document.
- A preview-then-confirm dialog in the Projects row menu. It shows the
  nodes and edges that would be added or changed and any refusals (an
  unresolved edge endpoint, or a `done` regression) before anything is
  written, with a preview digest checked at confirm, as Archive does.
- Optionally, a Linear-project source. It reads the linked project's issues
  through the `TaskLinearSync` transport seam and maps them to `roadmap:`
  nodes linked by `issue_id`. This is gated on an owner for the Linear
  project mapping, which is itself unavailable today.
- Browser and API tests: import, replay, the preview shown, and a refusal
  that writes nothing.
