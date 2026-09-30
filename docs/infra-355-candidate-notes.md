# INFRA-355: instance development profiles and worker model rollout (browser/API)

INFRA-355 owns only the browser/API integration. INFRA-282 owns profile
versioning, validation, resolution and rollout; INFRA-281 owns
existing-worker and orchestrator replacement. This candidate adds no
resolver and no rollout mechanism of its own.

## Step 1 inventory (base `91f3c8ad`, 2026-09-23)

### Dashboard location

- The browser console is `src/hermes_orchestrator/remote/`: `api.py`
  (`create_operations_app`, JSON routes), `console.py` (server-rendered
  HTML routes, Jinja templates in `remote/templates/`), `serve.py`
  (`build_console_dependencies`, the production wiring that `cli.py
  serve-console` composes with the loaded `Settings`).
- `/dashboard` is the INFRA-351 fixture-only task shell; `/console` and
  `/projects/{key}` render the INFRA-174/284 sanitized status views;
  `/api/projection/*` is the INFRA-350 read model.

### INFRA-282 operations (profile versioning, validation, rollout)

| Operation | Exists? | What exists today |
| --- | --- | --- |
| Read instance development profile | Partly | `Settings.topology` (`role_topology.DesiredTopology`, from `config/roles.yaml`) and `Settings.roles` (`role_bindings.RoleBindingsConfig.resolve(project, role)`, the one resolver). `config/model-tiers.yaml` carries each tier's default effort. No named/versioned *profile* object. |
| Desired profile revision | No | Nothing versions the topology; no revision id exists. |
| Effective revision on a launched worker | No | Launches record a content-addressed role package (`seat_package_bindings` -> `role_package_snapshots.canonical_json.binding.{runtime,model}`), not a profile revision. |
| Validate a proposed profile | Offline only | `role_topology.load_topology` / `roles validate --file` validate a file; there is no validate-a-proposal operation a service can call. |
| Apply with scope: future workers | No | Editing `config/roles.yaml` + INFRA-276 `config-adopt` (whole-config, daemon-restart adoption) is the only path; no scoped apply. |
| Apply with scope: new duo pairs | No | `ProjectTeamService` commissions teams from current config; no "commission with revision R" operation. |
| Apply with scope: selected existing workers | No | Needs INFRA-281. |
| Apply with scope: orchestrator replacement | No | Needs INFRA-281 (outside-supervisor restart on a new model). |
| Rollout status (pending / failed adoption) | No | No rollout record. |
| Retry / revert rollout | No | No rollout record. INFRA-276 `config-adopt` has its own journaled rollback, but it is whole-config adoption, not a profile rollout. |

### INFRA-281 operations (worker continuity)

- `lead_rotation` / `lead_restart` / `failed_launch_reseat` /
  `ProjectTeamService.replace_reviewer_member` replace attachments for
  context overload, failed launch or reviewer rotation. None accepts a
  profile revision as the replacement cause, and there is no orchestrator
  model-replacement operation. Profile-driven selected-worker replacement
  and orchestrator replacement do not exist.

### What this candidate can honestly show

- **Desired** configuration: topology templates (role kind, runtime
  "harness", model, model tier, provider, tier default effort) and, per
  worker/duo member, `Settings.roles.resolve(project, role)` -- the same
  resolver launches use.
- **Effective** per worker: `role_reconcile.observe_roles`, the evidence
  chain `roles status` and `dashboard_sources` already use -- active cell
  -> active `worker_bindings` generation -> active lead surface -> that
  generation's package; ready reviewer channel -> its generation's
  package; active orchestrator surface -> its generation's package. This
  candidate adds no second chain walk. Effective is never derived from
  desired.
- **Not available** (rendered as `unavailable: needs <operation>`):
  desired revision, effective revision, validation, all four apply
  scopes, rollout status, retry and revert.

## Delivered (this candidate)

- `remote/profile_rollout.py`: read-only `ProfileRolloutService`. The
  desired side is `Settings.roles.resolve`; the effective side is
  `role_reconcile.observe_roles` (reused, not reimplemented); this module
  adds only the comparison, the adoption labels, the non-active cell
  rows, the back-fill check and the "unavailable: needs <op>" text.
- `GET /api/profile-rollout` (JSON, session cookie, STATUS policy).
- `GET /console/profiles` (HTML, same auth as the rest of the console),
  linked from `/console`. The edit/apply form renders its explicit scope
  choices, disabled, each labelled with the missing owner operation.
- Observation per worker (closed vocabulary): `launched_package` (live
  chain with a package for its EXACT live generation),
  `no_package_for_generation`, `backfilled_package` (package bound more
  than 60 s after its generation began -- written by
  `seat_packages.adopt_active_seats` from current config, so it proves
  nothing about launch), `not_running` (chain missing/stale, e.g. an
  orchestrator with no active surface or an `uncertain` reviewer
  channel), `cell_not_walked` (`starting`/`handoff_required`/`paused`
  cells, listed with their state), `team_reviewer_mismatch` (the duo's
  `sol_thread_id`/`sol_generation` is not the live channel's pair).
- Adoption: `adopted`, `not_adopted` (page: "not adopted — still running
  X; desired Y is not running on this worker"), `unobserved`,
  `not_running`, `desired_unknown`. Only `launched_package` yields an
  effective model, so a stale or back-filled row can never read adopted.
- Duo reviewer = the team's own `(sol_thread_id, sol_generation)`, so a
  project that switched reviewer kinds (seat -> Codex thread) shows the
  current reviewer, not the old seat's package.
- No secrets: credential profile aliases, session ids, config dirs,
  prompt text, goals and `profile_constraint` are never read into a view;
  model and runtime values outside a closed identifier grammar render as
  `unrecognized`.

### Known limitations

- `reviewer_channels` keeps no per-generation start time, so a reviewer
  package is never judged back-filled; lanes use
  `worker_bindings.bound_at`, the orchestrator its surface `created_at`.
- "Effective" is the launched package; a model switched by hand inside a
  running pane is not observed. Effort is desired-only (launches neither
  apply nor record it).
- Non-active cells are not walked by `role_reconcile`, so they show
  their state and `unobserved` rather than a model.

## Review contract (docs/review-contract.md)

- Entry points: `GET /api/profile-rollout` and `GET /console/profiles`,
  wired by `build_console_dependencies` (the same wiring `serve-console`
  uses).
- State change: none. Reads run inside one `Database.read_snapshot`; no
  event, no redaction journal write.
- Mutating paths: none are added. Every mutating rollout path is blocked
  on the operations below, so the duplicate/stale/interrupted/competing
  cases are not reachable in this candidate.

## Follow-ups (operator approved shipping this read-only slice; these are required for the interactive acceptance)

1. INFRA-282: versioned instance profile store with a desired revision id.
2. INFRA-282: record the effective profile revision on every launched
   worker/attempt (seat binding) so effective revision can be shown.
3. INFRA-282: validate-proposal operation returning typed errors with no
   mutation.
4. INFRA-282: apply operation with scope `future_workers` and
   `new_duo_pairs`, idempotent on repeat, with a durable rollout record
   (pending/failed, survives restart) and retry/revert.
5. INFRA-281: profile-driven replacement of selected existing workers.
6. INFRA-281: orchestrator replacement on a new model through the outside
   supervisor.

When those land, the console form enables per scope by wiring the owner
operation into `ProfileRolloutService` (`needs` becomes `None`) and
routing the submit through the existing `ConfirmationService`
prepare/confirm path.

## Evidence

- `tests/remote/test_profile_rollout.py` (13 tests) drives both routes
  through `create_operations_app(build_console_dependencies(...))` with a
  real `Settings` over a fixture db seeded along the whole
  `role_reconcile` chain: desired `fable-next` ahead of the live
  generation-4 `opus` -> `not_adopted`; live generation without a package
  row (previous generation has one) -> `unobserved`; back-filled package
  equal to desired -> `unobserved`; orchestrator whose surface goes
  `lost` -> `not_running`; reviewer switched from seat to Codex thread ->
  the team's thread/generation; uncertain channel -> `not_running`; team
  naming a replaced thread -> `team_reviewer_mismatch`; paused cell listed
  with its state; tier/effort; no secrets; zero writes and identical
  output after a database reopen; static refusal codes.
- Focused run: `test_profile_rollout.py test_console.py test_views.py
  test_task_page.py test_project_console.py` -> 307 passed.
  `test_api.py test_serve.py` -> 73 passed, 2 failed; both failures
  (`..._omits_settings_keeps_the_default_worker_limit`,
  `..._with_settings_narrows_worker_limit`) fail identically on clean
  `origin/main` (real-keychain INFRA-433 guard).
- Read against a backup copy of the live state db with the live config
  root (no live write): both ready duos and the orchestrator read
  `adopted` from their live generations; the three `sol_bound` duos'
  `uncertain` Codex channels read `not_running` (the first cut wrongly
  showed them `not_adopted` from a stale package row).
