# INFRA-353 candidate notes: add, configure and archive projects from the dashboard

Base: `origin/main` at `91f3c8ad` (schema 131 on main and on the live db).

## 1. Inventory (before this candidate)

### Where the dashboard lives

- `src/hermes_orchestrator/remote/` is the served console (`serve-console`,
  loopback only). `api.py` builds the FastAPI app (`create_operations_app`)
  from `RemoteDependencies`; `console.py` is the server-rendered,
  no-JavaScript-required HTML console (Jinja templates in `remote/templates/`,
  one packaged stylesheet, CSP `default-src 'self'`); `serve.py` is the
  production wiring (`build_console_dependencies`), composed by
  `cli._serve_console`.
- `/dashboard` is the INFRA-351 fixture-backed shell (`console.html`,
  `static/console.js`), explicitly not live until INFRA-357. INFRA-352 is
  building inline task editing against that shell concurrently, so this
  candidate stays out of `console.html`, `console.js`, `console.css` and the
  `/dashboard` route.
- Authentication: INFRA-356 local-browser session (no login on loopback)
  or the INFRA-173 cookie session; every POST carries the CSRF token as a
  hidden form field.

### Project registry and lifecycle primitives already on main

| Primitive | Owner | Entry point | Notes |
| --- | --- | --- | --- |
| Desired project set | `config.py` `Settings.projects` from `config/projects.yaml` | `load_settings`; live file changed only through `config-adopt` (INFRA-276) | No durable registration row, no timestamps; the console lists `github_repos` keys as "registered, age 0". |
| Pause / resume | `project_pauses.py` (`project_pauses` table, `project.paused`/`project.resumed` events, same transaction) | CLI intents, console `pause`/`resume` actions via `ConfirmationService` | Only configured aliases are valid console targets. |
| Start workers | `cli._start_lane` (`start-lane --project K [--lane] [--issue]`) | CLI only | Idempotent: adopts a live cell (`already_running`), retires a provably dead one, seats a new cell only with `--issue`. Needs the project in `Settings.projects` and topology bindings. Success statuses: `already_running`, `seated`, `working`. |
| Team generation | `project_teams.py` (`project_teams`) | daemon reconcile, CLI | Live states `reserved..ready, uncertain`. |
| Decommission (INFRA-331) | `project_decommission.py` | `project-decommission` / `-recover` | Requires an empty project, config absence, a runtime-activation checkpoint, a cleanup receipt and a fold destination. `remaining_work_blockers` is the reusable read of "what active work does this project still own". |
| Artifact retention (INFRA-298/386) | `worktrees.py` `WorktreeCustodian`, console `request_cleanup` | existing console action | Not re-implemented here. |
| Restore | none | - | No project-level restore exists. |
| Register / archive | none on main | - | The large registry on the unmerged `origin/feature/infra-284` branch (`project_registry.py`, 4k lines writing `projects.yaml` with file-before-event obligations) was never merged; INFRA-284 is Done in Linear and the state db. It is 128 commits behind main and is not ported. |

### APIs the UI could already call

- HTML: `/console`, `/projects/{key}` (read-only summary),
  `/console/actions/{slug}` prepare/confirm for pause, resume, retry,
  reprioritize, checkpoint, cleanup, approve-stall, queue.
- JSON: `/api/status`, `/api/projection/snapshot`, `/api/projection/changes`,
  `/api/commands/prepare|confirm`.
- Idempotency exists only for the confirm step (`remote_command_results`
  keyed by `(idempotency_key, session_id)`).

### Acceptance: met vs missing before this candidate

| Acceptance item | Before |
| --- | --- |
| list/search projects | partial (flat list, no search, no registration facts) |
| add/connect a project with repo, branch, optional Linear project/profile + validation | missing |
| duplicate add refused | missing |
| registration separate from worker startup, each showing its actual result | missing (start-lane is CLI only) |
| pause/resume | met (configured projects only) |
| archive with active work, wind-down effect shown first | missing |
| restore without starting workers | missing |
| history/sources retained, no repo/Linear deletion | n/a (nothing deletes) |
| state + durable operation/event committed together | met for pause only |
| accepted vs observed distinguished in UI | missing |
| reload resumes the same operation | missing |

## 2. What this candidate adds

One owner module, `project_registry.py`, over one migration
(`0132_project_registry.sql`: `project_registrations`, `project_operations`),
and one console router, `remote/project_console.py`, under `/console/projects`.

- **Registration** (see 2a.2: an audit/request record; projects.yaml remains
  the registry) is a durable row plus an operation row plus a
  `project.registered` event in one `BEGIN IMMEDIATE`. Validation before any
  write: key shape; repository path absolute, existing, a git work-tree root;
  integration branch a valid ref name that exists locally or on `origin`;
  optional Linear project id shape; optional profile in the known set.
  A key already registered (active or archived) is refused `duplicate_project`.
  A key already in `projects.yaml` may be *connected* only with the same
  repository and branch (`config_mismatch` otherwise). No Linear call is made;
  the Linear project reads "recorded, not verified".
- **Worker startup** is a separate, explicit operation. The request commits an
  `accepted` operation and `project.start_requested`; the effect runs the
  existing `start-lane` CLI (same collaborators as the operator path) in a
  subprocess; its parsed result commits `observed` or `failed` with
  `project.start_observed`/`project.start_failed`. A project absent from the
  loaded configuration is refused `not_in_desired_configuration` with zero
  writes: registration alone never makes workers startable.
- **Pause/resume** reuse `ProjectPauses.pause_in/resume_in` in the same
  transaction as the operation row.
- **Archive** first renders a preview (live team, live cells, and INFRA-331's
  `remaining_work_blockers`) with a digest; the archive POST carries that
  digest and the registration revision, and refuses `preview_stale` /
  `stale_revision` with zero writes if either moved. Its effect is the existing
  project wind-down: pause (existing primitive) plus `state='archived'`, in one
  transaction. Live workers are not killed; decommission remains the separate
  INFRA-331 operator command, shown as the next step with its blockers.
- **Restore** flips `archived -> active` at an expected revision and leaves the
  pause in place: it never starts or resumes anything.
- **Idempotency**: every mutation form carries a key minted at render. Same
  key + same request returns the stored operation with no writes; same key +
  different request is `idempotency_key_conflict`. Every successful POST
  redirects to `/console/projects/operations/{id}`, so a reload re-reads the
  same operation. An `accepted` start with no live driver in this process
  shows "interrupted" with a resume button that re-drives the same operation
  (`start-lane` is idempotent, so a re-drive adopts rather than duplicates).
- Mutations require a locally-proven request (INFRA-356); relayed sessions
  can read but get `forbidden_intent` on writes, because registration probes
  host paths.


## 2a. Pre-submit critique fixes

1. **Archive is honoured by every surface.** The pause owner itself,
   `ProjectPauses.resume_in`, refuses an archived project with the typed
   `ProjectArchived` (`project_archived`) before any write, so the console's
   `/console/actions/resume`, the CLI `resume` intent and the dashboard all
   inherit it (the dashboard's own duplicate check was removed).
   `start-lane` refuses `project_archived` before touching anything.
   `project_registry.project_is_archived` is the one read.
2. **projects.yaml stays the only registry the runtime reads.** Option taken:
   the database row is the operator's request/audit record, not a second
   registry. `config-adopt` (INFRA-276) copies allowlisted files from the
   *active immutable runtime artifact's* committed `config/` and restarts the
   supervised fleet; a console form cannot produce a reviewed, merged,
   activated commit, so it cannot drive adoption safely. Instead the pages
   always show the configuration's repository and branch for a configured
   project, flag `drift` when the dashboard record disagrees (e.g. after an
   adoption changed the branch), and label a dashboard-only project "not in
   desired configuration" with the exact adoption step (merge the
   projects.yaml/roles.yaml entries, then `harness config-adopt --runtime-sha
   <active sha> --path config/projects.yaml --path config/roles.yaml --apply`).
   The requested Linear project and profile are shown as requested only:
   neither has a desired-configuration field today (profiles come from the
   pool).
3. **start-lane children cannot be doubled.** Each child runs with
   `start_new_session=True`; `CliLaneStarter.shutdown` (wired to the app's
   shutdown event) and the timeout terminate the whole process group. The
   child's pid is recorded on the operation (`project_operations.driver_pid`)
   and `require_drivable` refuses `start_in_flight` while it is alive; the
   operation page shows such a detached start as running (auto-refresh, no
   resume button). Once it exits, Resume re-drives and start-lane adopts.
4. The lower-number probe migrations in `tests/test_db.py` moved out of the
   real range (9133 below 9150, beside the lock-timeout fixture's 9132).
5. Registration's git probes run in the threadpool
   (`validate_registration`); the replay read and the writes stay on the
   event loop that owns the sqlite connection.
6. The console reads the current `projects.yaml` per request through
   `load_settings` (the loader start-lane uses), so an adopted project is
   shown and startable without a console restart; an unreadable live config
   falls back, logged, to the configuration the console started with.

## 3. Review contract per changed operation (docs/review-contract.md)

Entry point for every operation: the `/console/projects` routes in
`remote/project_console.py`, mounted by `create_operations_app` from the
production `build_console_dependencies` (`serve-console` passes `Settings` and
the `start-lane` starter). Each route calls one `ProjectRegistry` method.

| Operation | State change (one `BEGIN IMMEDIATE`) | Identity checks | Replay / recovery | Refusal (zero writes) |
| --- | --- | --- | --- | --- |
| register | `project_registrations` insert (rev 1) + `project_operations` (`observed`) + `project.registered` | key shape; repo is a git work-tree root; branch exists; profile in known set; key absent from registry (checked inside the transaction); configured key must match configured repo+branch | same key + same digest returns the stored op; same key + different request `idempotency_key_conflict` | `invalid_*`, `unknown_profile`, `duplicate_project`, `config_mismatch`, `reserved_project_key` |
| pause / resume | `ProjectPauses.pause_in/resume_in` rows+events + op row | project known (registry or config); the pause owner refuses resume of an archived project on every surface | key replay | `already_paused`, `not_paused`, `archived`, `unknown_project` |
| archive | registration `active -> archived` CAS on `revision` (or a `source='config'` row for an unconnected configured project) + existing pause + op + `project.archived` | expected revision and the preview digest (revision, pause, live team, live cells, INFRA-331 blockers) re-derived inside the transaction | key replay; competing archive on a second connection loses with `archived`/`stale_revision` | `stale_revision`, `preview_stale`, `archived` |
| restore | `archived -> active` CAS on `revision` + op + `project.restored`; pause kept | expected revision | key replay | `not_archived`, `stale_revision`, `unknown_project` |
| start workers | commit 1: op `accepted` + `project.start_requested`; effect: `start-lane` subprocess; commit 2: `accepted -> observed/failed` CAS + `project.start_observed/failed` | project configured and not archived; one accepted start per project | same key returns the same op; an accepted op nobody drives renders "interrupted" and the resume button re-drives it (start-lane adopts a live cell), refused `start_in_flight` while its recorded start-lane pid is alive; a late second result writes nothing; timeout kills the process group and leaves it accepted | `not_in_desired_configuration`, `archived`, `start_in_flight` (points at the live op), `invalid_issue` |

Cases skipped and why: stale input for register (no revision exists before a
registration; the duplicate check covers it); competing mutation for
start (the second request is refused `start_in_flight`, and start-lane's own
`(project_key, lane_role)` uniqueness guards the effect); follow-on transition
into decommission (not invoked; decommission's own preconditions are
unchanged and archived projects stay decommissionable by the CLI).

## 4. Known pre-existing failures (not candidate regressions)

Reproduced on an untouched copy of `origin/main`:
`tests/remote/test_api.py::test_caller_that_legitimately_omits_settings_keeps_the_default_worker_limit`,
`::test_production_wiring_with_settings_narrows_worker_limit` (real `security`
spawn guard) and `tests/remote/test_photon_status.py::test_detail_work_graph_*`
(two tests, `slots=` text).
