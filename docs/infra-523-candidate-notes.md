# INFRA-523 candidate notes: INFRA-400 slice 2, rollout state B

Parent: INFRA-514 (state A, merged and live-activated as `a931a986`).
Design: `docs/infra-400-diagnosis.md` section 4.

## What changes

One table. `manifests.MINTED_WAKE_STATUSES` now maps every canonical wake
status to itself (`CANDIDATE_READY`, `REWORK_READY`, `CANDIDATE_BLOCKED`,
`CANDIDATE_COMPLETE`) instead of to the `FABLE_*` spelling. Every reader
already accepts both spellings (state A), so no reader, query, index or
migration changes. No row, event payload or sealed manifest is rewritten.

`git diff a931a986 -- src/` is that table plus its comment.

## Write sites (grep evidence)

Every status written into a new manifest or wake row reaches the table:

- `emission.py:634` `status = minted_wake_status(status)` (the
  `candidate submit` / `candidate-ready` path, all four statuses).
- `reviewer_fix.py:566` `status=minted_wake_status(REWORK_READY)`.
- Every other `WakeEvent(...)` / `CandidateManifest(...)` construction in
  `src/` copies a stored value (`row["status"]`, `manifest.status`,
  `value["status"]`): `completed_turn_stall.py:833`,
  `claude_merger_delivery.py:857`, `merger_turns.py:2795,4554,6323`,
  `pending_wake_admission.py:464`, `codex_merger.py:6158,6220,6346`,
  `manifests.py:432,567`. Event payloads copy `event.status`.
- The only remaining raw `FABLE_*` literal used as a value is
  `reviewer_fix.py:734`, which re-derives the sealed identity of a
  schema-36 row that predates intent binding. It must reproduce the
  manifest the old runtime sealed, so it keeps the legacy spelling (as in
  state A). Other hits are comments, a CLI help string, the migration
  gate's prose ("the older FABLE_BLOCKED spelling is still accepted") and
  migration 0010's comment.
- SQL: no `status = 'FABLE_...'` literal exists in `src/`. Queries that
  look up one candidate's wake use `wake_status_spellings()`
  (`codex_merger.register_wake` owner read, `merge_flow.waiting_event_id`).
  The remaining `AND status = ?` CAS clauses (`completed_turn_stall.py:1222`,
  `codex_merger.py:5199,5802`) bind the status of the row or manifest they
  already read for the same wake, which always share one spelling (the
  adoption UPDATEs set `status` with the rest of the fresh event).
- No templates, dashboards or prompt assets contain the literal (repo-wide
  grep outside `src/`, `tests/`, `docs/` is empty).

## Changed operations (review contract section 1)

### 1. Candidate submission (`candidate submit` / `candidate-ready`)

- **Entry point.** CLI -> `CandidateEmitter.emit` ->
  `CodexMerger.register_wake`.
- **State change.** New sealed manifest, new `wake_deliveries` row and
  its events carry the role-named status. Unchanged otherwise.
- **Identity checks.** Unchanged from state A: replay against a sealed
  manifest compares `canonical_wake_status` of both sides and keeps the
  stored spelling; registration reads the candidate's owner on every
  spelling (`wake_status_spellings`) in the same `BEGIN IMMEDIATE`
  transaction before the INSERT, because `wake_deliveries_candidate_unique`
  is keyed on `(project_key, status, candidate_sha)`.
- **Recovery.** A candidate queued by state A (legacy row) and resubmitted
  under B replays the same wake via `waiting_event_id`
  (`status IN (spellings)`): same event id, same manifest, one row. A
  deferred legacy wake adopts the fresh event (row status becomes the
  fresh manifest's spelling); a completed one is never reopened.
- **Refusal.** Unknown spelling: `EmissionBlocked("unknown wake status")`,
  zero writes (unchanged).

### 2. Reviewer fix rework (`ACCEPT_WITH_REVIEWER_FIX`)

- **Entry point.** `ReviewerFixHelper.apply` / `reconcile` ->
  `ReviewerFixHelper._manifest`.
- **State change.** The intent-bound manifest of a NEW fix is sealed with
  `REWORK_READY`.
- **Identity / recovery.** An intent bound by state A stores its manifest
  JSON at intent time; resuming it under B reuses that exact document
  (legacy spelling kept, same digest). Schema-36 re-derivation keeps
  `FABLE_REWORK_READY` on purpose (above).
- **Refusal.** Unchanged.

## Rollback B -> A

**Rollback floor (unenforced).** After B writes one role-named row, only
A (`a931a986`) or later may open the state dir: a pre-slice-2 binary
(e.g. `24f041f8`, still installed under `runtimes/`) raises in `WakeEvent`
/ `_validate` on `CANDIDATE_READY` and would wedge delivery for every
project. Its migration max equals A's and B's (0133), so the activation
gate does not refuse it. The launcher's fallback checkout
`/Users/josystem/Work/hermes-start-lane-recovery` (at `5f19c7d1`, pre-A)
is the other route: it runs if `runtimes/ACTIVE` is missing. Operator
precondition before activating B: never activate a runtime older than A,
and bring the fallback checkout to A or later. A general activation floor
for all INFRA-400 state-B flips is a follow-up, not part of this slice.

The `git show`-based rollback test below skips when the checkout is not a
git repository (e.g. the Reviewer's `candidate-review` package); run it
from a git checkout.

State A reads both spellings everywhere B writes (`WakeEvent.__post_init__`
and `manifests._validate` check the eight-value `WAKE_STATUSES`; every
matcher canonicalizes). Proven two ways:

- `test_manifests.py::test_state_a_reader_accepts_what_state_b_writes`
  loads the state-A `manifests.py` itself from `a931a986` (stdlib-only
  module) and runs its `read_manifest`, `manifest_digest_for`,
  `wake_event_for`, `WakeEvent`, `canonical_wake_status` and
  `wake_status_spellings` on a manifest this runtime sealed, for all four
  statuses. It skips only if that commit is absent from the clone.
- `test_candidate_queue_slot.py` `[rollback]` cases run the real flow on a
  migrated database: state B (the shipped table object) submits, then the
  state-A writer (the legacy table, the only A/B difference) resubmits,
  replaying / adopting / refusing exactly as in the upgrade direction.

## Cases tested (review contract section 2)

| Case | Test |
| --- | --- |
| Normal success, role-named rows/manifests/events, real projection on a migrated db | `test_candidate_queue_slot.py::test_state_b_writes_role_named_wakes_manifests_and_events` (unpatched) |
| Event payload snapshot of a fresh wake (`review.hold.reassessed`, real service) | `test_review_holds.py::test_reassessed_hold_releases_only_on_the_successors_own_settlement` (now `CANDIDATE_READY`) |
| Wake envelope rendered to the Reviewer | `tests/integration/test_fable_ready_acceptance.py` (`CANDIDATE_READY issue=ENG-9 ...`) and the queue-slot state-B test |
| CLI `candidate-ready --status` either spelling, one candidate | `test_cli.py::test_candidate_ready_status_accepts_either_spelling_as_one_candidate` (both orders, role-named manifest) |
| Either requested spelling -> role-named write | `test_emission.py::test_either_status_spelling_is_accepted_and_state_b_writes_role_names` (8 cases) |
| Reviewer fix seals `REWORK_READY` | `test_reviewer_fix.py::...::test_the_happy_path_orders_gate_intent_push_finalize` |
| Replay of a legacy sealed manifest (emitter) | `test_emission.py::test_state_b_replay_of_a_legacy_sealed_manifest_keeps_its_spelling` |
| Resubmit onto a legacy waiting wake reuses it | `test_candidate_queue_slot.py::test_a_resubmit_across_the_status_rename_replays_the_same_wake[upgrade]` (after-side now unpatched state B) |
| Fresh event onto a legacy deferred / completed wake | `...::test_a_fresh_event_adopts_an_other_spelling_deferred_wake[upgrade]`, `...::test_a_fresh_event_never_reopens_an_other_spelling_completed_wake[upgrade]` |
| Resuming a state-A reviewer-fix intent | `test_reviewer_fix.py::...::test_a_crash_between_manifest_write_and_receipt_resumes_idempotently` (legacy spelling kept) |
| B -> A rollback | see above |
| Refusal | `test_emission.py::test_an_unknown_status_spelling_is_refused_before_any_write` (unchanged) |

Skipped: competing mutation and interrupted external action. The flip
changes no transaction, fence or external effect; the owner read and the
INSERT still share one `BEGIN IMMEDIATE` transaction (state A).

## Event payloads

No event payload is built from a status literal. Payloads that name a
wake status snapshot the wake row or manifest (`review.hold.*`,
`wake.completed_turn_stalled`, `operator.queue.promoted`,
`operator.project_reboot.intake_order_recovered`,
`reviewer.operator_custody_rebound`; found read-only on the live db with
a case-sensitive `GLOB '*FABLE_*'`). Their readers compare the snapshot
against the same wake's row or manifest exactly, which share one
spelling.

## Pre-existing failures (also fail on a931a986)

`tests/integration/test_fable_ready_acceptance.py::test_next_wake_reconciles_prior_ci_once_and_failure_blocks_intake`,
`tests/integration/test_codex_merge_acceptance.py::test_prior_ci_failure_blocks_intake_with_critical_packet`,
`test_same_sha_retry.py::test_attested_administrative_condition_recovers_the_exact_legacy_shape`,
`test_intent_continuity.py` (6), `test_handoff_permits.py::test_launcher_option_vocabulary_matches_the_real_parser`,
`test_stacked_candidates.py` (16 preview-provider cases),
`test_graph_lifecycle.py::test_reseed_dedupe_authority_is_an_indexed_primary_key_lookup`,
`test_codex_merger.py::test_ponytail_guard_binds_nowhere_but_the_managed_sol_boundary`,
`test_merger_turns.py::test_issue_scoped_retry_loads_a_not_loaded_thread_before_proving_idle`,
`test_cli.py::test_orchestrator_workspace_ensure_reconciles_a_title_only_suffix_change`,
`test_cli.py::test_candidate_ready_still_refuses_a_genuine_mismatch_after_partial_settlement`.
`test_codex_queue.py::test_wake_events_accept_only_real_fable_statuses`
also failed on a931a986 (it pinned the old four-value `WAKE_STATUSES`);
fixed here because it is the reader vocabulary this slice owns.

## Mechanism search (section 5)

No new mechanism: this flips the existing single minting table state A
introduced for exactly this purpose.
