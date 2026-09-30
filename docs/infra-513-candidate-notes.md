# INFRA-513: instance profile rollout operations (Candidate A of the split)

INFRA-513 asked for six INFRA-282/INFRA-281 operations plus the
`/console/profiles` controls. The Builder accepted a three-way split
(2026-09-23); this candidate is **Candidate A** and covers INFRA-282
operations 1-4 with the console enabled for those scopes. INFRA-281's
operations 5 and 6 remain `unavailable: needs ...` on the page and are
filed as their own children (B and C, below) before this merges.

## Why the split

- Only the launch package resolution (`SeatPackageBinder._resolve_snapshot`)
  is a single resolver today. Merge dispatch (`merge_flow`, `runtime`,
  `cli` `merger_binding` lambdas), reviewer identity proof
  (`ProjectTeamService._reviewer_identity`, `codex_merger`) and orchestrator
  adoption (`runtime.resolve_orchestrator_package`) read
  `Settings.roles` loaded at startup. A running-profile change to a merger
  or orchestrator, or to any runtime/provider, would split the launched
  package from those readers. Candidate A is therefore **implementer model
  only**; everything else is refused with a typed code.
- Orchestrator replacement (`OrchestratorWorkspaceLifecycle.adopt_binding`)
  cannot run from a console confirm: the manual command refuses while the
  daemon holds `daemon.lock`. (INFRA-516 resolved this without an outside
  supervisor: the daemon, which holds that fence, adopts in process on its
  maintenance tick, then exits 75 for launchd to relaunch it.)
- Selected-worker replacement reuses `request-rotation --kind session`
  (`request_checkpoint`) -> handoff -> `rotate-lead`, and
  `ProjectTeamService.replace_reviewer_member` for reviewers: its own
  review-contract surface on rotation/handoff state.

## Delivered

| # | Operation (owner) | Where |
| --- | --- | --- |
| 1 | Versioned instance profile with a desired revision id (INFRA-282) | `instance_profiles.py`; migration `0134_instance_profiles.sql`: content-addressed `profile_revisions`, append-only `profile_rollouts` (a scope's current rollout = its highest `rollout_id`; its revision is the desired revision), `profile_duo_pins` |
| 2 | Effective revision recorded on each launched worker (INFRA-282) | `SeatPackageBinder` resolves a NEW generation through `instance_profiles.select_profile` and writes `binding.profile_revision` into the launched package (so it is part of the content hash); `role_reconcile` reads it from the exact package (`ObservedRole.profile_revision`) |
| 3 | Validate with typed errors, zero writes (INFRA-282) | `instance_profiles.validate_profile` (pure) / `InstanceProfiles.validate` |
| 4 | Scoped apply (`future_workers`, `new_duo_pairs`), idempotent, durable pending/failed record, retry, revert (INFRA-282) | `InstanceProfiles.apply/retry/revert` |
| UI | `/console/profiles` validate + apply for the two scopes, rollout list with status, retry and revert | `remote/profile_rollout.py`, `templates/profile_rollout.html`, `console.py` actions `profile-apply/retry/revert` through the existing prepare/confirm routes; `GET /api/profile-rollout/validate` |

Precedence lives in the one resolver: `RoleBindingsConfig.resolve(project,
role, profile=ProfileOverlay)` = legacy defaults -> loaded configuration
(`roles.yaml` templates and assignments) -> the revision's role-wide
override -> the revision's explicit per-project override. `profile=None` is
exactly the pre-profile resolution.

### Scope semantics

- `future_workers`: every implementer/merger generation launched after the
  apply resolves through the revision. Running generations keep their
  recorded revision; nothing is restarted.
- `new_duo_pairs`: a launch for a project with no live duo (or only a
  reserved team with no member bound) pins the scope's current rollout for
  that project in the same transaction as the package binding; the second
  member and later replacements of either resolve the pinned revision.
  Existing duos are untouched.
- If both apply, the higher-ranked rollout wins. An apply ranks at its
  own `rollout_id`; a revert ranks at the rollout it restores (the
  scope's rollout just before the reverted one), so reverting a later
  `future_workers` rollout gives a duo pinned in between its precedence
  back. A scope at base (reverted to base, or a duo pinned while
  `new_duo_pairs` was base) sets nothing and never overrides the other
  scope.
- Reverting a `new_duo_pairs` rollout moves every duo pin naming it onto
  the revert row (same transaction): the duo's later replacements resolve
  what a duo commissioned now would -- the revision `new_duo_pairs` had
  before the reverted rollout, else `future_workers`, else base.
- A rollout recorded `failed` never resolves at launch (base is bound);
  it is recovered only by retry, revert or a newer rollout.
- A scope returned to base (revert of its first rollout) adds no key to
  packages, so hashes are byte-identical to the pre-profile ones.
- A running generation's continuation (`adopt_at_continuation`,
  `adoption_state`) keeps the revision it launched with; the start-up
  back-fill (`adopt_active_seats`) never claims a revision.

### Desired vs effective

Desired (page, `roles status`, dashboard batch bindings) resolves through
one helper, `instance_profiles.resolve_desired`, which is the launch
path's own selection (`select_profile`). Effective is only the observed
launch package's model and `profile_revision`. Adoption is one predicate,
`instance_profiles.adoption_mismatches` (model AND revision), used by
`role_reconcile._compare_identity` and the page's `_adoption`, so a
desired update never labels an old worker as running it, a reverted
desired never labels a profile-launched worker as adopted, and a worker
on the desired model under a different revision is `drift` in `roles
status` and `not_adopted` on the page.

## Review contract (docs/review-contract.md)

**validate** -- entry: `GET /console/profiles?scope=&implementer_model=`,
`GET /api/profile-rollout/validate`. State change: none (the page read and
`InstanceProfiles.validate`; tested by `total_changes`/event counts).
Refusal: typed issues `unknown_scope`, `scope_needs_owner`,
`unsupported_role` (merger/orchestrator), `unsupported_runtime_change`,
`unsupported_provider_change`, `unsupported_field`, `empty_profile`,
`empty_override`, `invalid_model`, `unknown_model` (not in
`config/model-tiers.yaml`), `unknown_project`, `binding_invalid`;
`invalid_document` for an unparseable document.

**apply** -- entry: console `profile-apply` prepare/confirm -> Hermes
command `profile_apply` -> `InstanceProfiles.apply`. One `BEGIN IMMEDIATE`
transaction: idempotency-key lookup, validation, compare-and-set of the
scope's current revision against `expected_revision` (`base` = none),
revision row (if new), rollout row (`pending`), `profile_rollout.applied`
event. Identity: `idempotency_key`, `revision_id` (content digest),
the scope's current `rollout_id`/`revision_id`. Replay: same key and
request -> `replayed`, zero writes; same key other request ->
`idempotency_key_conflict`, zero writes; new key for the revision in effect
-> `unchanged`, writing only that key's `profile_noop_applies` row (see
correction 3e61578c packet 4), whose replay is `unchanged` with zero
writes. Stale: `stale_revision`, zero writes.
Competing: two connections, first commit wins, the loser refuses
`stale_revision` (the CAS is inside the transaction). External effect:
none -- adoption happens at the next launch, so there is no crash window
between the rollout and a side effect. Console confirm replays return the
stored result (existing `ConfirmationService`).

**launch (operation 2)** -- entry: `SeatPackageBinder.bind_seat` /
`bind_seat_in` (all production launch/rotation/reseat binders).
Selection, package bind, duo pin and (when the revision no longer
resolves) the rollout's `failed` state + `profile_rollout.failed` event
commit on one transaction. A revision that cannot resolve never blocks a
launch: the base configuration is bound and the failure is recorded once.
Replay: an identical bind is the existing write-once no-op; the pin only
moves forward to a later rollout. Frozen replacement packages
(`bind_seat(content_hash=...)`) carry the revision chosen at preflight.

**retry** -- entry: console `profile-retry` -> `profile_retry`. The
scope's current rollout or a rollout a duo pin names
(`rollout_not_current`, `unknown_rollout` otherwise, zero writes). Re-validates the stored revision against the
current configuration and records `pending`/`failed` only on change
(`unchanged` otherwise); relaunches nothing.

**revert** -- entry: console `profile-revert` -> `profile_revert`. Only the
current rollout; appends a rollout returning the scope to the reverted
rollout's previous revision (base when none). Replay is decided by the
unique `reverts_rollout_id` (`replayed`, zero writes). A competing apply
that lands first makes the revert refuse `rollout_not_current`. Duo pins
naming the reverted rollout move onto the revert row in the same
transaction.

**Follow-on transitions** -- a `failed` current rollout is recovered by
retry (after fixing configuration), revert, or a newer apply; superseded
and reverted rollouts are derived from later rows and need nothing.

**Search for analogous mechanisms (section 5).** Content addressing reuses
the `role_packages` pattern (revision id = digest of canonical JSON). The
idempotency-keyed append-only journal follows `project_operations`
(INFRA-353) and `remote_command_results`. INFRA-276 `config_adoption` is
the only other configuration adoption mechanism; it is whole-file adoption
with a daemon restart and journaled rollback, which is what this scoped,
no-restart rollout deliberately is not -- it is not extended. No existing
table represented a profile revision or a per-duo revision pin.

## Remaining (not in this candidate)

- **B (INFRA-281 child, op 5):** profile-driven replacement of selected
  existing workers -- request the rotation through `request_checkpoint`
  (`request-rotation --kind session`) -> handoff -> `rotate-lead` for
  Builders, `replace_reviewer_member` for reviewers; the rollout record
  tracks pending until the replacement's `profile_revision` is observed.
  Also: move the merger readers (`merger_binding` lambdas, reviewer
  identity) onto `resolve_desired` so merger model/runtime changes can be
  enabled.
- **C (INFRA-281 / supervisor child, op 6):** orchestrator replacement on
  a new model -- durable intent; the daemon's maintenance tick runs
  `adopt_binding(expected_generation=N)` in process, exits 75 so launchd
  relaunches it, and the new daemon verifies the new generation's
  `profile_revision` (as shipped by INFRA-516). Orchestrator overrides are refused
  (`unsupported_role`) until then.
- Also open: a CLI surface for the same operations. The `profile_apply`/
  `profile_retry`/`profile_revert` Hermes intents are wired only in
  `remote/serve.py` (the operations app's `HermesCommandService`, which the
  console confirm executes); `cli._hermes_handlers` does not register
  them, so `hermes-command` from the CLI answers `intent_unavailable`.
  `work_context` still reports the loaded
  configuration's bindings to the running worker (its own launch is what
  it runs, and max_slices is not profile-changeable).

## Evidence

- `tests/test_instance_profiles.py` (35 collected): typed validation with zero
  writes (12 cases), apply rows/event, replay/unchanged/key conflict,
  stale CAS, two-connection competing apply, restart, two isolated
  instances, revert (not-current refusal, replay, back to base), retry
  (unchanged, failed on tier drift, recovered), byte-identical hashes with
  no profile, future-worker revision recorded on new launches only (old
  generation and continuation unchanged, preview == bound), new-duo pin for
  both members with the existing duo untouched, unreadable revision ->
  base launch + one failure, back-fill claims no revision, `roles status`
  and dashboard desired follow the revision and revert.
- `tests/remote/test_profile_rollout_apply.py` (2): validate zero writes
  and typed refusals through the page and API; the INFRA-355 acceptance
  journey through the console prepare/confirm routes on the INFRA-355
  fixture instance -- change the Builder model, confirm replay, old worker
  not relabelled, pending survives a database reopen, relaunch adopts with
  effective == launched package revision, new duo commissioned on its own
  revision with the existing duo untouched, stale apply rejected with no
  rollout written, revert and retry, no secrets/sessions/keys rendered.
- Updated: `tests/remote/test_profile_rollout.py` (scopes/operations now
  available for the INFRA-282 half, INFRA-281 scopes still name their
  owner), `tests/remote/test_policy.py` (13 allowlisted intents),
  `tests/remote/test_console.py` (profile action links), `tests/test_db.py`
  (schema 134).

## Pre-submit critique fixes

**launch selection with a scope at base** -- entry: `SeatPackageBinder.
bind_seat`/`bind_seat_in` -> `select_profile`. State change: unchanged
(package bind + `record_selection_in` on one transaction); a new duo's
pin is now recorded whichever scope wins. Identity: a scope's current
rollout (or the duo pin) is a candidate only when its `revision_id` is
not base, so a reverted `new_duo_pairs` no longer hides a
`future_workers` revision for new duos, and a reverted `future_workers`
no longer hides a duo's pinned revision on replacement. Recovery/refusal:
unchanged. Tests: `test_new_duo_reverted_to_base_does_not_override_
future_workers`, `test_future_workers_reverted_to_base_keeps_the_duo_pin`.

**re-bind of an already-bound generation** -- entry: the same binder
calls from `codex_merger.configure_adopted_thread` (recover-uncertain
retry) and `_finish_configuration` (crash recovery), or any caller
re-binding `(seat, generation)`. State change: none (identical
write-once no-op). Identity: when `seat_package_bindings` already holds
the generation, the package is re-resolved through the revision that
generation's own launch package names (`_launch_selection`), not the
current selection, and nothing is recorded. An apply between launch and
retry therefore no longer raises `RolePackageConflict`; a real
configuration change still does. The merger stays in `PROFILE_ROLES`:
removing it would stop a merger-first new duo from recording its pin.
Test: `test_rebinding_a_bound_generation_after_an_apply_keeps_its_package`.

**frozen replacement bind** -- entry: `bind_seat(content_hash=...)`
(`cells` staged takeover recovery) and `bind_seat_in(content_hash=...)`
(visible takeover commit, `reviewer_channel_store` managed merger).
State change: the frozen binding plus, on the same transaction, the
selection's failure (`failed` + one `profile_rollout.failed`) or new duo
pin. Identity: the selection is re-read at bind time and recorded only
when its revision equals the frozen package's `profile_revision` (both
none for a base package); a rollout that landed after preflight is not
claimed. Replay: failure update is guarded by `state = 'pending'`, the
pin only moves forward. Refusal: `FrozenPackageNotStored` unchanged.
Tests: `test_frozen_replacement_records_the_preflight_failure[scoped]`,
`test_frozen_new_duo_launch_records_its_pin`.

**apply idempotency key namespace** -- entry: `profile_apply`
(`InstanceProfiles.apply`). Refusal: a caller key starting with the
internal revert prefix `revert:` refuses `idempotency_key_reserved`
before any read or write (zero writes), so a later revert of that
rollout can never hit the unique key as `sqlite3.IntegrityError`.
Console-minted keys (`console-...`) are unaffected. Test:
`test_apply_refuses_a_reserved_idempotency_key`.

## Reviewer correction 3e61578c

**Packet 0 -- one definition of "a revision resolves".** Decision:
`instance_profiles.RevisionCheck` (roles, known projects,
`config/model-tiers.yaml`) is the only check; retry, revert, apply and a
launch's `select_profile` all ask it (the binder builds it with
`RevisionCheck.from_settings`). A rollout recorded `failed` never
resolves at launch, so fixing the configuration without a retry keeps
launching base until retry records `pending`. Entry: `bind_seat`/
`bind_seat_in`. State change: unchanged (base bound, the rollout's
`failed` + one `profile_rollout.failed` on the bind transaction when the
check fails). Identity: the winning rollout id. Replay: the failure
update is guarded by `state = 'pending'`. Refusal: none (a launch is
never blocked). Tests: `test_retry_and_launch_agree_on_whether_a_revision_
resolves`, plus the unchanged `test_retry_re_evaluates_without_relaunching`.

**Packet 1 -- revert precedence.** Decision: a revert ranks at the
rollout it restores (`instance_profiles._rank`), and a `new_duo_pairs`
revert re-pins its duos onto the revert row (rules in Scope semantics).
Entry: `profile_revert` (console `profile-revert`) for the re-pin;
`bind_seat` for the ranking. State change: revert row + pin update +
event on one `BEGIN IMMEDIATE`. Identity: pins `WHERE rollout_id =`
the reverted id. Replay: `reverts_rollout_id` is unique (`replayed`, zero
writes). Refusal: `rollout_not_current`, `revision_unreadable`,
`invalid_profile`, unchanged. Tests: `test_revert_ranks_at_the_rollout_it_
restores` (R1 fw sonnet, R2 ndp haiku pinned by zeta, R3 fw fable, revert
R3 -> zeta's replacement launches haiku), `test_reverting_a_new_duo_
rollout_re_pins_its_duos` (console revert; zeta's replacement resolves
`future_workers`).

**Packet 2 -- failed pinned revision.** Decision: retry accepts a rollout
a duo pin names even when it is no longer current; the page shows such a
rollout `failed` with its reason, `N duo(s) pinned` and a Retry control
(Revert stays current-only). Entry: console `profile-retry` ->
`profile_retry`. State change: `state`/`failure_reason` only on change,
plus `profile_rollout.retried`. Identity: `rollout_id` in
`profile_duo_pins`. Replay: `unchanged`, zero writes. Refusal:
`unknown_rollout`, `rollout_not_current` (neither current nor pinned).
Test: `test_a_failed_pinned_revision_is_shown_and_retried_from_the_page`.

**Packet 3 -- page reads.** Entry: `GET /console/profiles`,
`GET /api/profile-rollout`. State change: none. The page reads each
scope in `PROFILE_SCOPES` through `current_rollout` and each pinned
rollout by id; the 20-row limit bounds the history list only. Test:
`test_current_rollouts_render_beyond_the_history_window` (23 rollouts).

**Packet 4 -- durable `unchanged`.** Decision: an apply of the revision
already in effect journals its key in `profile_noop_applies` (migration
0134, extended in place: the migration is unreleased). Entry:
`profile_apply`. State change: that one row. Identity: the key, with its
scope and revision. Replay: the same key and request -> `unchanged` with
zero writes, even after a competing apply moved the scope; the key with
any other request -> `idempotency_key_conflict`. Test:
`test_unchanged_apply_replays_unchanged_after_a_competing_apply`.

**Packet 5 -- one desired helper, one adoption predicate.**
`resolve_desired` and `adoption_mismatches` (see Desired vs effective).
The try/except in `seat_packages._record_frozen_selection_in` and
`_profile_template`'s guards are deleted; the `role_reconcile` test
doubles now carry the role inputs `to_role_bindings` reads and valid
providers. Test: `test_roles_status_and_the_page_agree_on_a_revision_
only_change`.

Caveat: `role_reconcile` and the dashboard have no configuration root, so
their `RevisionCheck` skips the project and model-tier membership checks;
a revision that fails only those shows as desired there until a launch
or retry records the failure (then every reader shows base).
